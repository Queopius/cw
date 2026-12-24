"""Bounded, deterministic content-tree inventory primitives.

This module describes filesystem bytes and structure only. It does not
classify dependencies, establish provenance or authenticity, or grant workflow
authority. Callers must authorize any reference inventory independently.
"""

from __future__ import annotations

import errno
import hashlib
import os
import platform
import stat
import sys
import unicodedata
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal

CONTENT_INVENTORY_SCHEMA = "cw.content-inventory.v1"
_READ_CHUNK_BYTES = 64 * 1024
_MAX_COMPONENT_BYTES = 255
_MAX_PATH_BYTES = 4096
_MAX_ENTRIES = 100_000
_MAX_DEPTH = 128
_MAX_FILE_BYTES = 1 * 1024 * 1024 * 1024
_MAX_TOTAL_BYTES = 16 * 1024 * 1024 * 1024
_MAX_PENDING_NAME_WEIGHT_BYTES = 64 * 1024 * 1024
_MAX_DIFFERENCE_SAMPLES = 100
_MAX_METADATA_FILE_BYTES = 16 * 1024 * 1024
_MAX_SYMLINK_TARGET_BYTES = _MAX_PATH_BYTES

EntryKind = Literal["file", "directory"]


@dataclass(frozen=True, slots=True)
class InventoryLimits:
    """Per-operation ceilings. Callers may lower but not raise Core ceilings."""

    max_entries: int = _MAX_ENTRIES
    max_depth: int = _MAX_DEPTH
    max_file_bytes: int = _MAX_FILE_BYTES
    max_total_bytes: int = _MAX_TOTAL_BYTES
    max_directory_entries: int = _MAX_ENTRIES
    max_pending_name_weight_bytes: int = _MAX_PENDING_NAME_WEIGHT_BYTES
    max_difference_samples: int = 64


_DEFAULT_LIMITS = InventoryLimits()


@dataclass(frozen=True, slots=True)
class InventoryReferenceEntry:
    """One expected node in canonical post-order traversal order.

    ``node_sha256`` identifies the node encoding produced here. It is not an
    authenticity or provenance claim.
    """

    path: str
    kind: EntryKind
    node_sha256: str
    mode: int
    size_bytes: int
    entry_count: int
    file_count: int
    directory_count: int


@dataclass(frozen=True, slots=True)
class _Node:
    kind: Literal["file", "directory", "symlink"]
    node_sha256: str
    mode: int
    size_bytes: int
    entry_count: int
    file_count: int
    directory_count: int


class _InventoryFailure(Exception):
    def __init__(
        self,
        code: str,
        path: str | None = None,
        *,
        limit: bool = False,
        unknown: bool = False,
    ) -> None:
        super().__init__(code)
        self.code = code
        self.path = path
        self.limit = limit
        self.unknown = unknown


class _ReferenceFailure(Exception):
    pass


def _is_namespace_race(error: OSError) -> bool:
    """Return true only for errors identifying a changed path namespace."""
    return error.errno in {errno.ENOENT, errno.ENOTDIR, errno.ELOOP}


def _frame(value: bytes) -> bytes:
    return len(value).to_bytes(8, "big") + value


def _u64(value: int) -> bytes:
    if value < 0 or value >= 1 << 64:
        raise ValueError("Inventory integer is outside its canonical range")
    return value.to_bytes(8, "big")


def _entry_key(path: str, kind: EntryKind) -> tuple[tuple[int, bytes], ...]:
    """Order descendants before parents and distinguish file/dir terminals."""
    terminal = 1 if kind == "directory" else 2
    return (*((0, part.encode("utf-8")) for part in path.split("/")), (terminal, b""))


def _validate_reference_path(path: Any) -> str:
    if not isinstance(path, str) or not path:
        raise _ReferenceFailure("reference_path_invalid")
    if len(path) > _MAX_PATH_BYTES:
        raise _ReferenceFailure("reference_path_invalid")
    if path != path.strip():
        raise _ReferenceFailure("reference_path_invalid")
    try:
        encoded = path.encode("utf-8", errors="strict")
    except UnicodeEncodeError as exc:
        raise _ReferenceFailure("reference_path_invalid") from exc
    if (
        len(encoded) > _MAX_PATH_BYTES
        or path.startswith("/")
        or "\\" in path
        or any(ord(char) < 32 or ord(char) == 127 for char in path)
        or unicodedata.normalize("NFC", path) != path
        or any(part in {"", ".", ".."} for part in path.split("/"))
        or (len(path.split("/", 1)[0]) >= 2 and path[1] == ":" and path[0].isalpha())
    ):
        raise _ReferenceFailure("reference_path_invalid")
    if any(len(part.encode("utf-8")) > _MAX_COMPONENT_BYTES for part in path.split("/")):
        raise _ReferenceFailure("reference_path_invalid")
    return path


def _validate_sha256(value: str, label: str) -> str:
    if (
        not isinstance(value, str)
        or len(value) != 64
        or any(char not in "0123456789abcdef" for char in value)
    ):
        raise ValueError(f"{label} must be a lowercase SHA-256 hex digest")
    return value


def _validate_limits(limits: InventoryLimits) -> None:
    values = asdict(limits)
    for name, value in values.items():
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ValueError(f"{name} must be a positive integer")
    ceilings = {
        "max_entries": _MAX_ENTRIES,
        "max_depth": _MAX_DEPTH,
        "max_file_bytes": _MAX_FILE_BYTES,
        "max_total_bytes": _MAX_TOTAL_BYTES,
        "max_directory_entries": _MAX_ENTRIES,
        "max_pending_name_weight_bytes": _MAX_PENDING_NAME_WEIGHT_BYTES,
        "max_difference_samples": _MAX_DIFFERENCE_SAMPLES,
    }
    for name, ceiling in ceilings.items():
        if values[name] > ceiling:
            raise ValueError(f"{name} cannot exceed the Core ceiling")
    if limits.max_directory_entries > limits.max_entries:
        raise ValueError("max_directory_entries cannot exceed max_entries")


def _canonical_reference_entry(entry: InventoryReferenceEntry) -> bytes:
    path = _validate_reference_path(entry.path).encode("utf-8")
    if entry.kind not in {"file", "directory"}:
        raise _ReferenceFailure("reference_kind_invalid")
    if (
        not isinstance(entry.node_sha256, str)
        or len(entry.node_sha256) != 64
        or any(char not in "0123456789abcdef" for char in entry.node_sha256)
    ):
        raise _ReferenceFailure("reference_digest_invalid")
    if isinstance(entry.mode, bool) or not isinstance(entry.mode, int) or not 0 <= entry.mode <= 0o7777:
        raise _ReferenceFailure("reference_mode_invalid")
    for value in (entry.size_bytes, entry.entry_count, entry.file_count, entry.directory_count):
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise _ReferenceFailure("reference_count_invalid")
    if entry.entry_count < 1:
        raise _ReferenceFailure("reference_count_invalid")
    if entry.kind == "file" and (
        entry.entry_count != 1 or entry.file_count != 1 or entry.directory_count != 0
    ):
        raise _ReferenceFailure("reference_shape_invalid")
    if entry.kind == "directory" and (
        entry.file_count + entry.directory_count != entry.entry_count
        or entry.directory_count < 1
    ):
        raise _ReferenceFailure("reference_shape_invalid")
    return b"".join(
        (
            _frame(path),
            b"F" if entry.kind == "file" else b"D",
            entry.mode.to_bytes(4, "big"),
            _u64(entry.size_bytes),
            _u64(entry.entry_count),
            _u64(entry.file_count),
            _u64(entry.directory_count),
            bytes.fromhex(entry.node_sha256),
        )
    )


def reference_manifest_sha256(
    entries: Iterable[InventoryReferenceEntry], *, root_sha256: str | None = None
) -> str:
    """Digest a reference stream in canonical node order.

    The result binds bytes only. A caller must bind it to a trusted source.
    """
    digest = hashlib.sha256(b"cw-content-reference-v1\0")
    if root_sha256 is not None:
        _validate_sha256(root_sha256, "root_sha256")
        digest.update(b"R" + bytes.fromhex(root_sha256))
    else:
        digest.update(b"r")
    previous: tuple[tuple[int, bytes], ...] | None = None
    for entry_count, entry in enumerate(entries, start=1):
        if entry_count > _MAX_ENTRIES:
            raise ValueError("Reference entry limit exceeded")
        try:
            canonical = _canonical_reference_entry(entry)
            key = _entry_key(entry.path, entry.kind)
        except (AttributeError, _ReferenceFailure, TypeError) as exc:
            raise ValueError("Reference entry is invalid") from exc
        if previous is not None and key <= previous:
            raise ValueError("Reference entries are not in unique canonical order")
        previous = key
        digest.update(_frame(canonical))
    return digest.hexdigest()


class _ReferenceCursor:
    """Validates and compares a potentially large reference stream in O(1) nodes."""

    def __init__(
        self,
        entries: Iterable[InventoryReferenceEntry],
        root_sha256: str | None,
        max_entries: int,
    ) -> None:
        try:
            self._iterator = iter(entries)
        except Exception:  # noqa: BLE001 - malformed reference sources are unknown evidence.
            self._iterator = iter(())
            self.invalid_code = "reference_read_error"
        else:
            self.invalid_code = None
        self._max_entries = max_entries
        self._entry_count = 0
        self._digest = hashlib.sha256(b"cw-content-reference-v1\0")
        self._digest.update(b"R" + bytes.fromhex(root_sha256) if root_sha256 else b"r")
        self._previous: tuple[tuple[int, bytes], ...] | None = None
        self._next: InventoryReferenceEntry | None = None
        self._finished = False

    def _load(self) -> None:
        if self._next is not None or self._finished or self.invalid_code is not None:
            return
        try:
            entry = next(self._iterator)
        except StopIteration:
            self._finished = True
            return
        except Exception:  # noqa: BLE001 - any iterator failure invalidates its evidence stream.
            self.invalid_code = "reference_read_error"
            return
        self._entry_count += 1
        if self._entry_count > self._max_entries:
            self.invalid_code = "reference_entry_limit"
            return
        try:
            canonical = _canonical_reference_entry(entry)
            key = _entry_key(entry.path, entry.kind)
            if self._previous is not None and key <= self._previous:
                raise _ReferenceFailure("reference_order_invalid")
        except (AttributeError, _ReferenceFailure, TypeError, ValueError):
            self.invalid_code = "reference_entry_invalid"
            return
        self._digest.update(_frame(canonical))
        self._previous = key
        self._next = entry

    def peek(self) -> InventoryReferenceEntry | None:
        self._load()
        return self._next

    def pop(self) -> InventoryReferenceEntry | None:
        self._load()
        entry = self._next
        self._next = None
        return entry

    def finish(self) -> str | None:
        while not self._finished and self.invalid_code is None:
            self.pop()
        return None if self.invalid_code is not None else self._digest.hexdigest()


class _InventoryRun:
    def __init__(
        self,
        limits: InventoryLimits,
        reference: _ReferenceCursor | None,
        entry_sink: Callable[[InventoryReferenceEntry], None] | None,
        file_digest_sink: Callable[[str, str], None] | None,
        fingerprint_symlinks: bool,
        fingerprint_hardlinks: bool,
    ) -> None:
        self.limits = limits
        self.reference = reference
        self.entry_sink = entry_sink
        self.file_digest_sink = file_digest_sink
        self.fingerprint_symlinks = fingerprint_symlinks
        self.fingerprint_hardlinks = fingerprint_hardlinks
        self.entry_count = 0  # Descendants of the root; the root is reported separately.
        self.file_count = 0
        self.symlink_count = 0
        self.hardlink_count = 0
        self.directory_count = 0
        self.bytes_read = 0
        self.bytes_hashed = 0
        self.pending_name_weight_bytes = 0
        self.max_pending_name_weight_bytes = 0
        self.max_directory_entries_seen = 0
        self.diff_counts = {"additional": 0, "missing": 0, "modified": 0}
        self.diff_samples: dict[str, list[dict[str, str]]] = {
            "additional": [], "missing": [], "modified": [],
        }
        self.unsupported_count = 0
        self.unsupported_samples: list[dict[str, str]] = []
        self.last_actual_key: tuple[tuple[int, bytes], ...] | None = None

    @staticmethod
    def _stat_identity(metadata: os.stat_result) -> tuple[int, ...]:
        return (
            metadata.st_dev,
            metadata.st_ino,
            metadata.st_mode,
            metadata.st_size,
            metadata.st_mtime_ns,
            metadata.st_ctime_ns,
            metadata.st_nlink,
        )

    @staticmethod
    def _validate_component(name: str, parent: str) -> None:
        if (
            not isinstance(name, str)
            or not name
            or name in {".", ".."}
            or "/" in name
            or "\\" in name
            or any(ord(char) < 32 or ord(char) == 127 for char in name)
            or unicodedata.normalize("NFC", name) != name
        ):
            raise _InventoryFailure("ambiguous_path_component", parent or ".")
        try:
            encoded = name.encode("utf-8", errors="strict")
        except UnicodeEncodeError as exc:
            raise _InventoryFailure("invalid_path_encoding", parent or ".") from exc
        if not encoded or len(encoded) > _MAX_COMPONENT_BYTES:
            raise _InventoryFailure("path_component_limit", parent or ".", limit=True)

    def _list_names(self, directory_fd: int, relative: str) -> tuple[list[str], int]:
        before = os.fstat(directory_fd)
        names: list[str] = []
        weight = 0
        with os.scandir(directory_fd) as iterator:
            for entry in iterator:
                name = entry.name
                self._validate_component(name, relative)
                names.append(name)
                # Conservative accounting for each Python string/list slot. This
                # is a bounded-name budget, not a byte-exact RSS guarantee.
                weight += len(name.encode("utf-8")) + 256
                if len(names) > self.limits.max_directory_entries:
                    raise _InventoryFailure("directory_entry_limit", relative or ".", limit=True)
                if self.entry_count + len(names) > self.limits.max_entries:
                    raise _InventoryFailure("entry_limit", relative or ".", limit=True)
                if self.pending_name_weight_bytes + weight > self.limits.max_pending_name_weight_bytes:
                    raise _InventoryFailure("pending_name_budget", relative or ".", limit=True)
        after = os.fstat(directory_fd)
        if self._stat_identity(before) != self._stat_identity(after):
            raise _InventoryFailure("directory_changed_during_listing", relative or ".")
        self.pending_name_weight_bytes += weight
        self.max_pending_name_weight_bytes = max(
            self.max_pending_name_weight_bytes, self.pending_name_weight_bytes
        )
        self.max_directory_entries_seen = max(self.max_directory_entries_seen, len(names))
        # Unicode scalar order and UTF-8 byte order are order-preserving. No
        # secondary key list is allocated during sorting.
        names.sort()
        return names, weight

    def _compare(self, path: str, actual: _Node) -> None:
        key = _entry_key(path, actual.kind)
        if self.last_actual_key is not None and key <= self.last_actual_key:
            raise _InventoryFailure("canonical_order_violation", path)
        self.last_actual_key = key
        if self.reference is None or self.reference.invalid_code is not None:
            return
        current = InventoryReferenceEntry(
            path, actual.kind, actual.node_sha256, actual.mode, actual.size_bytes,
            actual.entry_count, actual.file_count, actual.directory_count,
        )
        expected = self.reference.peek()
        while expected is not None and _entry_key(expected.path, expected.kind) < key:
            missing = self.reference.pop()
            if missing is not None:
                self._sample_diff("missing", missing.path, missing.kind, missing.node_sha256)
            expected = self.reference.peek()
        if expected is not None and _entry_key(expected.path, expected.kind) == key:
            expected = self.reference.pop() or expected
            if _canonical_reference_entry(expected) != _canonical_reference_entry(current):
                self._sample_diff("modified", path, actual.kind, actual.node_sha256)
        else:
            self._sample_diff("additional", path, actual.kind, actual.node_sha256)

    def _emit(self, path: str, node: _Node) -> None:
        self._compare(path, node)
        if self.entry_sink is not None:
            record = InventoryReferenceEntry(
                path, node.kind, node.node_sha256, node.mode, node.size_bytes,
                node.entry_count, node.file_count, node.directory_count,
            )
            try:
                self.entry_sink(record)
            except Exception as exc:
                raise _InventoryFailure("entry_sink_failed", path, unknown=True) from exc

    def _sample_diff(self, kind: str, path: str, node_kind: str, digest: str) -> None:
        self.diff_counts[kind] += 1
        if len(self.diff_samples[kind]) < self.limits.max_difference_samples:
            self.diff_samples[kind].append({"path": path, "kind": node_kind, "sha256": digest})

    def _node_hash(
        self,
        *,
        kind: Literal["file", "directory", "symlink"],
        mode: int,
        size_bytes: int,
        entry_count: int,
        file_count: int,
        directory_count: int,
        content_sha256: str | None = None,
        directory_digest: bytes | None = None,
        link_count: int | None = None,
    ) -> str:
        digest = hashlib.sha256()
        if kind in {"file", "symlink"}:
            if content_sha256 is None:
                raise _InventoryFailure("internal_file_digest_missing")
            if kind == "symlink":
                digest.update(b"cw-content-symlink-v1\0")
            elif link_count is not None:
                digest.update(b"cw-content-hardlinked-file-v1\0")
                digest.update(_u64(link_count))
            else:
                digest.update(b"cw-content-file-v1\0")
            digest.update(mode.to_bytes(4, "big"))
            digest.update(_u64(size_bytes))
            digest.update(bytes.fromhex(content_sha256))
        else:
            if directory_digest is None:
                raise _InventoryFailure("internal_directory_digest_missing")
            digest.update(b"cw-content-directory-node-v1\0")
            digest.update(directory_digest)
            digest.update(_u64(entry_count))
            digest.update(_u64(file_count))
            digest.update(_u64(directory_count))
            digest.update(_u64(size_bytes))
        return digest.hexdigest()

    def _hash_file(self, parent_fd: int, name: str, path: str, metadata: os.stat_result) -> _Node:
        if not stat.S_ISREG(metadata.st_mode):
            self._unsupported(path, "unsupported_file_type")
        if metadata.st_nlink != 1 and not self.fingerprint_hardlinks:
            self._unsupported(path, "hardlink_not_permitted")
        if metadata.st_size < 0 or metadata.st_size > self.limits.max_file_bytes:
            raise _InventoryFailure("file_size_limit", path, limit=True)
        if self.bytes_read + metadata.st_size > self.limits.max_total_bytes:
            raise _InventoryFailure("total_byte_limit", path, limit=True)
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | os.O_NOFOLLOW | os.O_NONBLOCK
        try:
            file_fd = os.open(name, flags, dir_fd=parent_fd)
        except OSError as exc:
            raise _InventoryFailure(
                "file_open_failed", path, unknown=not _is_namespace_race(exc)
            ) from exc
        try:
            before = os.fstat(file_fd)
            if (
                not stat.S_ISREG(before.st_mode)
                or before.st_nlink != metadata.st_nlink
                or (before.st_nlink != 1 and not self.fingerprint_hardlinks)
                or self._stat_identity(before) != self._stat_identity(metadata)
            ):
                raise _InventoryFailure("file_identity_changed", path)
            content_hash = hashlib.sha256()
            read_size = 0
            while True:
                remaining_file_bytes = self.limits.max_file_bytes - read_size
                remaining_total_bytes = self.limits.max_total_bytes - self.bytes_read
                read_request = min(
                    _READ_CHUNK_BYTES,
                    max(1, remaining_file_bytes + 1),
                    max(1, remaining_total_bytes + 1),
                )
                chunk = os.read(file_fd, read_request)
                if not chunk:
                    break
                read_size += len(chunk)
                self.bytes_read += len(chunk)
                if read_size > self.limits.max_file_bytes:
                    raise _InventoryFailure("file_size_limit", path, limit=True)
                if self.bytes_read > self.limits.max_total_bytes:
                    raise _InventoryFailure("total_byte_limit", path, limit=True)
                content_hash.update(chunk)
            after = os.fstat(file_fd)
            if self._stat_identity(before) != self._stat_identity(after) or read_size != after.st_size:
                raise _InventoryFailure("file_changed_during_read", path)
            content_sha256 = content_hash.hexdigest()
            if self.file_digest_sink is not None:
                try:
                    self.file_digest_sink(path, content_sha256)
                except Exception as exc:
                    raise _InventoryFailure("file_digest_sink_failed", path, unknown=True) from exc
            mode = stat.S_IMODE(after.st_mode)
            node_hash = self._node_hash(
                kind="file", mode=mode, size_bytes=read_size, entry_count=1,
                file_count=1, directory_count=0,
                content_sha256=content_sha256,
                link_count=after.st_nlink if after.st_nlink > 1 else None,
            )
            self.bytes_hashed += read_size
            self.file_count += 1
            if after.st_nlink > 1:
                self.hardlink_count += 1
            return _Node("file", node_hash, mode, read_size, 1, 1, 0)
        except OSError as exc:
            raise _InventoryFailure("file_read_failed", path, unknown=True) from exc
        finally:
            os.close(file_fd)

    def _unsupported(self, path: str, reason: str) -> None:
        self.unsupported_count += 1
        if len(self.unsupported_samples) < self.limits.max_difference_samples:
            self.unsupported_samples.append({"path": path, "reason": reason})
        raise _InventoryFailure(reason, path)

    def _fingerprint_symlink(
        self, parent_fd: int, name: str, path: str, metadata: os.stat_result,
    ) -> _Node:
        try:
            target = os.readlink(name, dir_fd=parent_fd)
            after = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        except OSError as exc:
            raise _InventoryFailure(
                "symlink_read_failed", path, unknown=not _is_namespace_race(exc),
            ) from exc
        if not stat.S_ISLNK(after.st_mode) or self._stat_identity(metadata) != self._stat_identity(after):
            raise _InventoryFailure("symlink_changed_during_read", path)
        target_bytes = os.fsencode(target)
        if len(target_bytes) > _MAX_SYMLINK_TARGET_BYTES:
            raise _InventoryFailure("symlink_target_limit", path, limit=True)
        if self.bytes_read + len(target_bytes) > self.limits.max_total_bytes:
            raise _InventoryFailure("total_byte_limit", path, limit=True)
        content_hash = hashlib.sha256(
            b"cw-content-symlink-target-v1\0" + _frame(target_bytes)
        ).hexdigest()
        self.bytes_read += len(target_bytes)
        self.bytes_hashed += len(target_bytes)
        self.file_count += 1
        self.symlink_count += 1
        mode = stat.S_IMODE(after.st_mode)
        node_hash = self._node_hash(
            kind="symlink", mode=mode, size_bytes=len(target_bytes),
            entry_count=1, file_count=1, directory_count=0,
            content_sha256=content_hash,
        )
        return _Node("symlink", node_hash, mode, len(target_bytes), 1, 1, 0)

    def _walk_directory(self, directory_fd: int, relative: str, depth: int) -> _Node:
        if depth > self.limits.max_depth:
            raise _InventoryFailure("depth_limit", relative or ".", limit=True)
        before_directory = os.fstat(directory_fd)
        if not stat.S_ISDIR(before_directory.st_mode):
            raise _InventoryFailure("directory_identity_invalid", relative or ".")
        names, reserved_weight = self._list_names(directory_fd, relative)
        mode = stat.S_IMODE(before_directory.st_mode)
        directory_digest = hashlib.sha256(b"cw-content-directory-v1\0")
        directory_digest.update(mode.to_bytes(4, "big"))
        directory_digest.update(_u64(len(names)))
        entries = files = directories = size_bytes = 0
        try:
            for name in names:
                child_path = f"{relative}/{name}" if relative else name
                if len(child_path.encode("utf-8")) > _MAX_PATH_BYTES:
                    raise _InventoryFailure("path_length_limit", child_path, limit=True)
                try:
                    _validate_reference_path(child_path)
                except _ReferenceFailure as exc:
                    raise _InventoryFailure("ambiguous_path_component", child_path) from exc
                self.entry_count += 1
                if self.entry_count > self.limits.max_entries:
                    raise _InventoryFailure("entry_limit", child_path, limit=True)
                try:
                    metadata = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                except OSError as exc:
                    raise _InventoryFailure(
                        "entry_stat_failed", child_path, unknown=not _is_namespace_race(exc)
                    ) from exc
                if metadata.st_dev != before_directory.st_dev:
                    self._unsupported(child_path, "filesystem_boundary")
                if stat.S_ISLNK(metadata.st_mode):
                    if not self.fingerprint_symlinks:
                        self._unsupported(child_path, "symlink_not_permitted")
                    child = self._fingerprint_symlink(directory_fd, name, child_path, metadata)
                elif stat.S_ISDIR(metadata.st_mode):
                    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                    try:
                        child_fd = os.open(name, flags, dir_fd=directory_fd)
                    except OSError as exc:
                        raise _InventoryFailure(
                            "directory_open_failed", child_path, unknown=not _is_namespace_race(exc)
                        ) from exc
                    try:
                        opened = os.fstat(child_fd)
                        if self._stat_identity(opened) != self._stat_identity(metadata):
                            raise _InventoryFailure("directory_identity_changed", child_path)
                        child = self._walk_directory(child_fd, child_path, depth + 1)
                    finally:
                        os.close(child_fd)
                    self.directory_count += 1
                elif stat.S_ISREG(metadata.st_mode):
                    child = self._hash_file(directory_fd, name, child_path, metadata)
                else:
                    self._unsupported(child_path, "unsupported_file_type")
                self._emit(child_path, child)
                directory_digest.update(_frame(name.encode("utf-8")))
                directory_digest.update({"file": b"F", "directory": b"D", "symlink": b"L"}[child.kind])
                directory_digest.update(bytes.fromhex(child.node_sha256))
                directory_digest.update(_u64(child.entry_count))
                directory_digest.update(_u64(child.file_count))
                directory_digest.update(_u64(child.directory_count))
                directory_digest.update(_u64(child.size_bytes))
                entries += child.entry_count
                files += child.file_count
                directories += child.directory_count
                size_bytes += child.size_bytes
            after_directory = os.fstat(directory_fd)
            if self._stat_identity(before_directory) != self._stat_identity(after_directory):
                raise _InventoryFailure("directory_changed_during_walk", relative or ".")
            entries += 1
            directories += 1
            node_hash = self._node_hash(
                kind="directory", mode=mode, size_bytes=size_bytes,
                entry_count=entries, file_count=files, directory_count=directories,
                directory_digest=directory_digest.digest(),
            )
            return _Node("directory", node_hash, mode, size_bytes, entries, files, directories)
        finally:
            self.pending_name_weight_bytes -= reserved_weight


def _open_directory_without_symlinks(path: Path) -> int:
    """Open every canonical path component with no-follow descriptor-relative opens."""
    if not path.is_absolute():
        raise _InventoryFailure("root_not_absolute")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    current_fd = os.open(path.anchor, flags)
    try:
        for component in path.parts[1:]:
            next_fd = os.open(component, flags, dir_fd=current_fd)
            os.close(current_fd)
            current_fd = next_fd
        result = current_fd
        current_fd = -1
        return result
    finally:
        if current_fd >= 0:
            os.close(current_fd)


def read_content_metadata(root: Path, relative_path: str, *, max_bytes: int = _MAX_METADATA_FILE_BYTES) -> dict[str, Any]:
    """Read one bounded metadata file through the inventory's no-follow rules.

    The returned content is for a trusted internal parser and must not be copied
    into public evidence. Hashes identify the bytes; they do not authenticate
    the file or establish external-writer exclusion.
    """
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or not 1 <= max_bytes <= _MAX_METADATA_FILE_BYTES:
        raise ValueError("metadata file byte limit is invalid")
    try:
        _validate_reference_path(relative_path)
    except _ReferenceFailure as exc:
        raise ValueError("metadata file path is invalid") from exc
    if (
        os.open not in os.supports_dir_fd
        or not all(hasattr(os, name) for name in ("O_NOFOLLOW", "O_DIRECTORY", "O_NONBLOCK"))
    ):
        return {"schema": "cw.content-file.v1", "status": "INCOMPLETE", "diagnostic_code": "safe_descriptor_open_unsupported", "content": None}
    try:
        canonical_root = root.resolve(strict=True)
    except (OSError, RuntimeError):
        return {
            "schema": "cw.content-file.v1",
            "status": "UNKNOWN",
            "diagnostic_code": "metadata_root_unavailable",
            "content": None,
        }
    if root != canonical_root:
        return {"status": "INCOMPLETE", "diagnostic_code": "root_not_canonical", "content": None}
    try:
        root_fd = _open_directory_without_symlinks(canonical_root)
    except OSError:
        return {"schema": "cw.content-file.v1", "status": "UNKNOWN", "diagnostic_code": "metadata_root_open_failed", "content": None}
    opened = [root_fd]
    try:
        root_metadata = os.fstat(root_fd)
        components = relative_path.split("/")
        parent_fd = root_fd
        for component in components[:-1]:
            descriptor = os.open(
                component,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                dir_fd=parent_fd,
            )
            opened.append(descriptor)
            metadata = os.fstat(descriptor)
            if not stat.S_ISDIR(metadata.st_mode) or metadata.st_dev != root_metadata.st_dev:
                return {"status": "INCOMPLETE", "diagnostic_code": "metadata_path_boundary", "content": None}
            parent_fd = descriptor
        descriptor = os.open(
            components[-1],
            os.O_RDONLY | getattr(os, "O_BINARY", 0) | os.O_NOFOLLOW | os.O_NONBLOCK,
            dir_fd=parent_fd,
        )
        opened.append(descriptor)
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_dev != root_metadata.st_dev:
            return {"status": "INCOMPLETE", "diagnostic_code": "metadata_file_type_or_boundary", "content": None}
        if before.st_size < 0 or before.st_size > max_bytes:
            return {"status": "INCOMPLETE", "diagnostic_code": "metadata_file_limit", "content": None}
        content = bytearray()
        while True:
            remaining = max_bytes - len(content)
            chunk = os.read(descriptor, min(_READ_CHUNK_BYTES, max(1, remaining + 1)))
            if not chunk:
                break
            content.extend(chunk)
            if len(content) > max_bytes:
                return {"status": "INCOMPLETE", "diagnostic_code": "metadata_file_limit", "content": None}
        after = os.fstat(descriptor)
        if _InventoryRun._stat_identity(before) != _InventoryRun._stat_identity(after) or len(content) != after.st_size:
            return {"status": "INCOMPLETE", "diagnostic_code": "metadata_file_changed", "content": None}
        raw = bytes(content)
        return {
            "schema": "cw.content-file.v1",
            "status": "COMPLETE",
            "diagnostic_code": None,
            "path": relative_path,
            "sha256": hashlib.sha256(raw).hexdigest(),
            "size_bytes": len(raw),
            "mode": stat.S_IMODE(after.st_mode),
            "identity": {"device": after.st_dev, "inode": after.st_ino},
            "content": raw,
            "external_writer_exclusion": "NOT_ESTABLISHED",
        }
    except OSError as exc:
        return {
            "schema": "cw.content-file.v1",
            "status": "INCOMPLETE" if _is_namespace_race(exc) else "UNKNOWN",
            "diagnostic_code": "metadata_path_race" if _is_namespace_race(exc) else "metadata_read_failed",
            "content": None,
        }
    finally:
        for descriptor in reversed(opened):
            try:
                os.close(descriptor)
            except OSError:
                pass


def inventory_content_tree(
    root: Path,
    *,
    root_reference: str,
    limits: InventoryLimits = _DEFAULT_LIMITS,
    fingerprint_symlinks: bool = False,
    fingerprint_hardlinks: bool = False,
    expected_entries: Iterable[InventoryReferenceEntry] | None = None,
    expected_reference_sha256: str | None = None,
    expected_root_sha256: str | None = None,
    entry_sink: Callable[[InventoryReferenceEntry], None] | None = None,
    file_digest_sink: Callable[[str, str], None] | None = None,
) -> dict[str, Any]:
    """Inventory a tree with bounded memory, descriptor-relative reads and no temp files.

    ``entry_sink`` is an internal trusted streaming recorder. It receives each
    non-root entry in canonical post-order and must not mutate the tree. A
    recorder failure invalidates the run.
    ``file_digest_sink`` is an internal trusted streaming recorder. It receives
    each regular file's relative path and raw SHA-256 after a stable read; it
    does not change the public evidence schema. A recorder failure makes the
    run ``UNKNOWN``.

    ``fingerprint_symlinks`` is a narrow no-follow mode for internal change
    snapshots. It hashes link target bytes without opening the target and
    cannot be combined with reference comparison or inventory sinks.
    ``fingerprint_hardlinks`` hashes regular-file contents with ``O_NOFOLLOW``
    and binds each node to its observed link count. These modes are for
    internal change snapshots; the default continues to reject both kinds.

    ``COMPLETE`` means traversal and hashing completed without a detected
    mutation. It does not prove external-writer exclusion, authenticity,
    provenance, legitimacy or dependency closure.
    """
    _validate_limits(limits)
    if not isinstance(fingerprint_symlinks, bool):
        raise ValueError("fingerprint_symlinks must be a boolean")
    if not isinstance(fingerprint_hardlinks, bool):
        raise ValueError("fingerprint_hardlinks must be a boolean")
    if (fingerprint_symlinks or fingerprint_hardlinks) and (
        expected_entries is not None
        or expected_reference_sha256 is not None
        or expected_root_sha256 is not None
        or entry_sink is not None
        or file_digest_sink is not None
    ):
        raise ValueError("link fingerprinting cannot use reference comparisons or inventory sinks")
    try:
        _validate_reference_path(root_reference)
    except _ReferenceFailure as exc:
        raise ValueError("root_reference is invalid") from exc
    if expected_reference_sha256 is not None:
        _validate_sha256(expected_reference_sha256, "expected_reference_sha256")
    if expected_root_sha256 is not None:
        _validate_sha256(expected_root_sha256, "expected_root_sha256")
    if expected_entries is None and expected_reference_sha256 is not None:
        raise ValueError("expected_reference_sha256 requires expected_entries")

    evidence: dict[str, Any] = {
        "schema": CONTENT_INVENTORY_SCHEMA,
        "status": "UNKNOWN",
        "complete": False,
        "root": {"reference": root_reference, "identity": None, "sha256": None},
        "observed": {
            "entry_count": 0, "file_count": 0, "directory_count": 0,
            "bytes_read": 0, "bytes_hashed": 0,
            "max_directory_entries_seen": 0,
            "max_pending_name_weight_bytes": 0,
        },
        "reference": {
            "status": "NOT_SUPPLIED" if expected_entries is None else "UNVERIFIED",
            "manifest_sha256": None,
            "expected_manifest_sha256": expected_reference_sha256,
            "expected_root_sha256": expected_root_sha256,
        },
        "comparison": {
            "status": "NOT_REQUESTED" if expected_entries is None else "UNKNOWN",
            "root_matches": None,
            "additional_count": None,
            "missing_count": None,
            "modified_count": None,
            "samples": {"additional": [], "missing": [], "modified": []},
            "sample_limit": limits.max_difference_samples,
        },
        "unsupported": {"count": 0, "samples": []},
        "errors": {"count": 0, "samples": []},
        "limits_reached": [],
        "limits": asdict(limits),
        "stability": {
            "during_read": "UNKNOWN",
            "external_writer_exclusion": "NOT_ESTABLISHED",
        },
        "coverage": {
            "lexical_subtree": "UNKNOWN",
            "symlinks": "TARGET_HASHED_NOFOLLOW" if fingerprint_symlinks else "REJECTED",
            "hardlinks": "CONTENT_HASHED_WITH_LINK_COUNT" if fingerprint_hardlinks else "REJECTED",
            "cross_device_entries": "REJECTED",
            "same_device_mounts": "NOT_ASSESSED",
            "special_entries": "REJECTED",
        },
        "temporary_storage_bytes": 0,
        "authority_effect": "none",
        "provenance": "NOT_ASSESSED",
        "authenticity": "NOT_ASSESSED",
        "dependency_closure": "NOT_ASSESSED",
    }
    if fingerprint_symlinks:
        evidence["observed"]["symlink_count"] = 0
    if fingerprint_hardlinks:
        evidence["observed"]["hardlink_count"] = 0
    if (
        os.open not in os.supports_dir_fd
        or os.stat not in os.supports_dir_fd
        or os.scandir not in os.supports_fd
            or not all(hasattr(os, name) for name in ("O_NOFOLLOW", "O_DIRECTORY", "O_NONBLOCK"))
    ):
        evidence["status"] = "INCOMPLETE"
        evidence["errors"] = {"count": 1, "samples": [{"code": "safe_descriptor_walk_unsupported"}]}
        return evidence

    if fingerprint_symlinks and os.readlink not in os.supports_dir_fd:
        evidence["status"] = "INCOMPLETE"
        evidence["errors"] = {"count": 1, "samples": [{"code": "safe_symlink_read_unsupported"}]}
        evidence["stability"]["during_read"] = "UNKNOWN"
        evidence["coverage"]["lexical_subtree"] = "INCOMPLETE"
        return evidence

    root_path = Path(root)
    root_fd: int | None = None
    reference = (
        _ReferenceCursor(expected_entries, expected_root_sha256, limits.max_entries)
        if expected_entries is not None
        else None
    )
    run = _InventoryRun(
        limits, reference, entry_sink, file_digest_sink,
        fingerprint_symlinks, fingerprint_hardlinks,
    )
    root_sha256: str | None = None
    initial_root: os.stat_result | None = None
    try:
        canonical_root = root_path.resolve(strict=True)
        if not root_path.is_absolute() or canonical_root != root_path:
            raise _InventoryFailure("root_not_canonical")
        root_fd = _open_directory_without_symlinks(root_path)
        initial_root = os.fstat(root_fd)
        if not stat.S_ISDIR(initial_root.st_mode):
            raise _InventoryFailure("root_not_directory")
        root_identity = hashlib.sha256(
            b"cw-content-root-identity-v1\0"
            + _frame(root_reference.encode("utf-8"))
            + _u64(initial_root.st_dev)
            + _u64(initial_root.st_ino)
            + initial_root.st_mode.to_bytes(4, "big")
        ).hexdigest()
        evidence["root"]["identity"] = {
            "sha256": root_identity,
            "device": initial_root.st_dev,
            "inode": initial_root.st_ino,
            "mode": stat.S_IMODE(initial_root.st_mode),
        }
        root_node = run._walk_directory(root_fd, "", 0)
        root_sha256 = hashlib.sha256(
            b"cw-content-root-v1\0"
            + _frame(root_reference.encode("utf-8"))
            + bytes.fromhex(root_node.node_sha256)
            + _u64(root_node.entry_count)
            + _u64(root_node.file_count)
            + _u64(root_node.directory_count)
            + _u64(root_node.size_bytes)
        ).hexdigest()
        final_root = os.fstat(root_fd)
        path_root = os.stat(root_path, follow_symlinks=False)
        if (
            run._stat_identity(initial_root) != run._stat_identity(final_root)
            or run._stat_identity(final_root) != run._stat_identity(path_root)
        ):
            raise _InventoryFailure("root_changed_during_inventory")
        evidence["status"] = "COMPLETE"
        evidence["complete"] = True
        evidence["root"]["sha256"] = root_sha256
        evidence["stability"]["during_read"] = "UNCHANGED_OBSERVED"
        evidence["coverage"]["lexical_subtree"] = "COMPLETE_OBSERVED"
    except _InventoryFailure as exc:
        evidence["status"] = "INCOMPLETE"
        evidence["errors"] = {
            "count": 1,
            "samples": [{"code": exc.code, **({"path": exc.path} if exc.path else {})}],
        }
        if exc.limit:
            evidence["limits_reached"] = [exc.code]
        if exc.unknown:
            evidence["status"] = "UNKNOWN"
        evidence["stability"]["during_read"] = "CHANGED_OR_UNPROVEN" if not exc.unknown else "UNKNOWN"
        evidence["coverage"]["lexical_subtree"] = "INCOMPLETE" if not exc.unknown else "UNKNOWN"
    except OSError:
        evidence["status"] = "UNKNOWN"
        evidence["errors"] = {"count": 1, "samples": [{"code": "filesystem_read_error"}]}
        evidence["stability"]["during_read"] = "UNKNOWN"
        evidence["coverage"]["lexical_subtree"] = "UNKNOWN"
    except (RuntimeError, ValueError):
        evidence["status"] = "UNKNOWN"
        evidence["errors"] = {"count": 1, "samples": [{"code": "root_resolution_failed"}]}
        evidence["stability"]["during_read"] = "UNKNOWN"
        evidence["coverage"]["lexical_subtree"] = "UNKNOWN"
    finally:
        if root_fd is not None:
            os.close(root_fd)

    observed = {
        "entry_count": run.entry_count,
        "file_count": run.file_count,
        "directory_count": run.directory_count,
        "bytes_read": run.bytes_read,
        "bytes_hashed": run.bytes_hashed,
        "max_directory_entries_seen": run.max_directory_entries_seen,
        "max_pending_name_weight_bytes": run.max_pending_name_weight_bytes,
    }
    if fingerprint_symlinks:
        observed["symlink_count"] = run.symlink_count
    if fingerprint_hardlinks:
        observed["hardlink_count"] = run.hardlink_count
    evidence["observed"] = observed
    evidence["unsupported"] = {"count": run.unsupported_count, "samples": run.unsupported_samples}
    evidence["comparison"]["samples"] = run.diff_samples
    if reference is not None:
        if evidence["status"] == "COMPLETE" and reference.invalid_code is None:
            while (missing := reference.pop()) is not None:
                run._sample_diff("missing", missing.path, missing.kind, missing.node_sha256)
        manifest_digest = reference.finish()
        if reference.invalid_code is not None or manifest_digest is None:
            evidence["reference"]["status"] = "INVALID"
            evidence["comparison"]["status"] = "UNKNOWN"
            evidence["errors"]["count"] += 1
            evidence["errors"]["samples"].append({"code": reference.invalid_code or "reference_invalid"})
        else:
            evidence["reference"]["manifest_sha256"] = manifest_digest
            if expected_reference_sha256 is None:
                evidence["reference"]["status"] = "UNVERIFIED"
            elif expected_reference_sha256 == manifest_digest:
                evidence["reference"]["status"] = "HASH_MATCHED"
            else:
                evidence["reference"]["status"] = "HASH_MISMATCHED"
                evidence["comparison"]["status"] = "UNKNOWN"
                evidence["errors"]["count"] += 1
                evidence["errors"]["samples"].append({"code": "reference_hash_mismatch"})
            if evidence["reference"]["status"] != "HASH_MISMATCHED" and evidence["status"] == "COMPLETE":
                root_matches = (
                    None if expected_root_sha256 is None else root_sha256 == expected_root_sha256
                )
                differs = any(run.diff_counts.values()) or root_matches is False
                evidence["comparison"].update(
                    {
                        "status": "DIFFERENT" if differs else "MATCH",
                        "root_matches": root_matches,
                        "additional_count": run.diff_counts["additional"],
                        "missing_count": run.diff_counts["missing"],
                        "modified_count": run.diff_counts["modified"],
                    }
                )
    elif expected_root_sha256 is not None:
        root_matches = None if root_sha256 is None else root_sha256 == expected_root_sha256
        if root_matches is None:
            evidence["reference"]["status"] = "UNKNOWN"
        elif root_matches:
            evidence["reference"]["status"] = "ROOT_HASH_MATCHED"
        else:
            evidence["reference"]["status"] = "ROOT_HASH_MISMATCHED"
        evidence["comparison"]["root_matches"] = root_matches
        evidence["comparison"]["status"] = "UNKNOWN" if root_matches is None else (
            "MATCH" if root_matches else "DIFFERENT"
        )
        if evidence["status"] == "COMPLETE":
            evidence["comparison"]["status"] = "MATCH" if root_matches else "DIFFERENT"
    evidence["runtime"] = {
        "platform": sys.platform,
        "python_implementation": platform.python_implementation(),
        "python_version": platform.python_version(),
        "read_chunk_bytes": _READ_CHUNK_BYTES,
        "temporary_storage_bytes": 0,
    }
    return evidence
