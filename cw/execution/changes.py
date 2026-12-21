from __future__ import annotations

import hashlib
import os
import queue
import stat
import subprocess
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

from cw.core.content_inventory import InventoryLimits, inventory_content_tree

MAX_STATUS_BYTES = 2 * 1024 * 1024
MAX_CHANGE_ENTRIES = 20_000
# Reuse the existing content-inventory entry ceiling for dense-tree status.
MAX_STATUS_PATHS = 100_000
MAX_HIERARCHICAL_ROOTS = 128
MAX_PATH_BYTES = 4096
MAX_SINGLE_FILE_HASH_BYTES = 64 * 1024 * 1024
MAX_TOTAL_HASH_BYTES = 256 * 1024 * 1024
_STATUS_CHUNK_BYTES = 65_536
_CONTENT_TREE_FINGERPRINT_PREFIX = "content-tree:"


def _bounded_git_status(root: Path, *, include_ignored: bool = False) -> bytes | None:
    arguments = ["git"]
    if include_ignored:
        # Candidate inventory must not run a repository-configured fsmonitor
        # helper or write optional Git index state while enumerating files.
        arguments.extend(("-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false"))
    arguments.extend(("status", "--porcelain=v1", "-z", "--untracked-files=all"))
    if include_ignored:
        # Ignore rules classify these entries but never remove them from an
        # adoption inventory. Callers still decide relevance from the
        # approved review scope and inspect matching paths directly.
        arguments.append("--ignored=matching")
    try:
        environment = dict(os.environ)
        if include_ignored:
            for key in tuple(environment):
                if key.startswith("GIT_"):
                    environment.pop(key, None)
            environment["GIT_OPTIONAL_LOCKS"] = "0"
            environment["GIT_CONFIG_NOSYSTEM"] = "1"
            environment["GIT_CONFIG_GLOBAL"] = os.devnull
        process = subprocess.Popen(
            arguments,
            cwd=root,
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        return None
    if process.stdout is None:
        process.kill()
        process.wait()
        return None

    chunks: list[bytes] = []
    output_queue: queue.Queue[bytes | Exception | None] = queue.Queue(maxsize=4)
    stopped = threading.Event()

    def publish(value: bytes | Exception | None) -> None:
        while not stopped.is_set():
            try:
                output_queue.put(value, timeout=0.1)
                return
            except queue.Full:
                continue

    def read_output() -> None:
        try:
            while not stopped.is_set():
                block = process.stdout.read(_STATUS_CHUNK_BYTES)
                if not block:
                    break
                publish(block)
        except OSError as exc:
            publish(exc)
        finally:
            publish(None)

    reader = threading.Thread(target=read_output, name="cw-git-status-reader", daemon=True)
    reader.start()
    deadline = time.monotonic() + 10
    output_size = 0
    failed = False
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            failed = True
            break
        try:
            item = output_queue.get(timeout=min(0.1, remaining))
        except queue.Empty:
            if not reader.is_alive():
                break
            continue
        if item is None:
            break
        if isinstance(item, Exception):
            failed = True
            break
        output_size += len(item)
        if output_size > MAX_STATUS_BYTES:
            failed = True
            break
        chunks.append(item)

    if failed:
        stopped.set()
        if process.poll() is None:
            process.kill()
    try:
        return_code = process.wait(timeout=max(0.1, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        stopped.set()
        process.kill()
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            pass
        return None
    finally:
        if failed and process.poll() is None:
            process.kill()
    if failed or return_code != 0:
        stopped.set()
        reader.join(timeout=1)
        process.stdout.close()
        return None
    reader.join(timeout=1)
    process.stdout.close()
    if reader.is_alive():
        return None
    return b"".join(chunks)


def _hash_regular_file(path: Path, expected: os.stat_result, limit: int) -> tuple[str, int] | None:
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError:
        return None
    try:
        with os.fdopen(descriptor, "rb") as stream:
            opened = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(opened.st_mode)
                or (opened.st_dev, opened.st_ino) != (expected.st_dev, expected.st_ino)
                or opened.st_size > limit
            ):
                return None
            digest = hashlib.sha256()
            total = 0
            while block := stream.read(min(_STATUS_CHUNK_BYTES, limit - total + 1)):
                total += len(block)
                if total > limit:
                    return None
                digest.update(block)
            return f"sha256:{digest.hexdigest()}", total
    except OSError:
        return None


def _status_paths(status_output: bytes) -> list[str] | None:
    """Parse bounded Git paths, omitting CW metadata before applying path limits."""
    records = status_output.split(b"\0")
    paths: list[str] = []
    index = 0
    while index < len(records):
        record = records[index]
        index += 1
        if not record:
            continue
        if len(record) < 4:
            return None
        status = record[:2]
        relative_paths = [os.fsdecode(record[3:]).replace("\\", "/")]
        if status[0:1] in {b"R", b"C"} or status[1:2] in {b"R", b"C"}:
            if index >= len(records) or not records[index]:
                return None
            relative_paths.append(os.fsdecode(records[index]).replace("\\", "/"))
            index += 1
        for relative in relative_paths:
            if (
                not relative
                or len(os.fsencode(relative)) > MAX_PATH_BYTES
                or relative.startswith("/")
                or ".." in Path(relative).parts
            ):
                return None
            if Path(relative).parts[0] in {".git", ".cw", ".codex"}:
                continue
            paths.append(relative)
            if len(paths) > MAX_STATUS_PATHS:
                return None
    return paths


def _hierarchical_roots(root: Path, paths: list[str]) -> tuple[str, ...] | None:
    """Compact only dense top-level directories with the bounded content inventory."""
    if len(paths) <= MAX_CHANGE_ENTRIES:
        return ()

    counts: dict[str, int] = {}
    for relative in paths:
        parts = Path(relative).parts
        if len(parts) > 1:
            counts[parts[0]] = counts.get(parts[0], 0) + 1

    remaining = len(paths)
    selected: list[str] = []
    for candidate, count in sorted(counts.items(), key=lambda item: (-item[1], item[0])):
        if count < 2:
            continue
        try:
            metadata = (root / candidate).lstat()
        except OSError:
            continue
        if not stat.S_ISDIR(metadata.st_mode):
            continue
        selected.append(candidate)
        remaining -= count - 1
        if remaining <= MAX_CHANGE_ENTRIES:
            return tuple(sorted(selected))
    return None


def _content_tree_fingerprint(
    root: Path, relative: str, limits: InventoryLimits,
) -> tuple[str | None, int, int]:
    """Return a complete physical tree digest, or preserve uncertainty."""
    try:
        evidence = inventory_content_tree(
            root / relative, root_reference=relative, limits=limits,
            fingerprint_symlinks=True, fingerprint_hardlinks=True,
        )
    except (OSError, RuntimeError, ValueError):
        return None, 0, 0
    observed = evidence.get("observed")
    entries = observed.get("entry_count") if isinstance(observed, dict) else None
    bytes_read = observed.get("bytes_read") if isinstance(observed, dict) else None
    if (
        isinstance(entries, bool) or not isinstance(entries, int) or entries < 0
        or isinstance(bytes_read, bool) or not isinstance(bytes_read, int) or bytes_read < 0
    ):
        return None, 0, 0
    if evidence.get("status") != "COMPLETE" or evidence.get("complete") is not True:
        return None, entries, bytes_read
    root_evidence = evidence.get("root")
    digest = root_evidence.get("sha256") if isinstance(root_evidence, dict) else None
    if (
        not isinstance(digest, str)
        or len(digest) != 64
        or any(character not in "0123456789abcdef" for character in digest)
    ):
        return None, entries, bytes_read
    return f"{_CONTENT_TREE_FINGERPRINT_PREFIX}sha256:{digest}", entries, bytes_read


def project_change_snapshot(root: Path) -> dict[str, str] | None:
    """Hash Git-reported project changes without retaining file contents.

    ``None`` means a snapshot could not be established; callers must preserve
    that uncertainty rather than treating it as an empty change set.
    """
    status_output = _bounded_git_status(root)
    if status_output is None:
        return None
    try:
        canonical_root = root.resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    paths = _status_paths(status_output)
    if paths is None:
        return None
    hierarchical_roots = _hierarchical_roots(canonical_root, paths)
    if hierarchical_roots is None:
        return None
    if len(hierarchical_roots) > MAX_HIERARCHICAL_ROOTS:
        return None

    snapshot: dict[str, str] = {}
    hashed_bytes = 0
    grouped = set(hierarchical_roots)
    for relative in paths:
        if Path(relative).parts[0] in grouped:
            continue
        candidate = root / relative
        try:
            candidate.resolve(strict=False).relative_to(canonical_root)
            metadata = candidate.lstat()
            if stat.S_ISLNK(metadata.st_mode):
                fingerprint = "SYMLINK"
            elif stat.S_ISREG(metadata.st_mode):
                remaining_hash_budget = min(
                    MAX_SINGLE_FILE_HASH_BYTES,
                    MAX_TOTAL_HASH_BYTES - hashed_bytes,
                )
                if remaining_hash_budget < 0 or metadata.st_size > remaining_hash_budget:
                    return None
                hashed = _hash_regular_file(candidate, metadata, remaining_hash_budget)
                if hashed is None:
                    return None
                fingerprint, size = hashed
                hashed_bytes += size
            elif stat.S_ISDIR(metadata.st_mode):
                fingerprint = "NON_FILE"
            else:
                fingerprint = "NON_FILE"
        except FileNotFoundError:
            fingerprint = "MISSING"
        except (OSError, ValueError):
            return None
        snapshot[relative] = fingerprint

    inventory_limits = InventoryLimits()
    remaining_entries = inventory_limits.max_entries
    remaining_bytes = inventory_limits.max_total_bytes
    for relative in hierarchical_roots:
        if remaining_entries < 1 or remaining_bytes < 1:
            return None
        limits = replace(
            inventory_limits,
            max_entries=remaining_entries,
            max_directory_entries=min(
                inventory_limits.max_directory_entries, remaining_entries,
            ),
            max_total_bytes=remaining_bytes,
        )
        fingerprint, entries, bytes_read = _content_tree_fingerprint(
            canonical_root, relative, limits,
        )
        if fingerprint is None:
            return None
        snapshot[relative] = fingerprint
        remaining_entries -= entries
        remaining_bytes -= bytes_read
    if len(snapshot) > MAX_CHANGE_ENTRIES:
        return None
    return snapshot


def changed_project_paths(
    before: dict[str, str] | None,
    after: dict[str, str] | None,
) -> list[dict[str, Any]] | None:
    if before is None or after is None:
        return None
    changed: list[dict[str, Any]] = []
    for path in sorted(before.keys() | after.keys()):
        old, new = before.get(path), after.get(path)
        if old == new:
            continue
        if len(changed) >= MAX_CHANGE_ENTRIES:
            return None
        kind = "added" if old is None else "removed" if new is None or new == "MISSING" else "modified"
        entry: dict[str, Any] = {"path": path, "kind": kind}
        if new and len(new) == 71 and new.startswith("sha256:"):
            entry["sha256"] = new
        old_or_new = new if new and new.startswith(_CONTENT_TREE_FINGERPRINT_PREFIX) else old
        if old_or_new and old_or_new.startswith(_CONTENT_TREE_FINGERPRINT_PREFIX):
            entry["hierarchical_inventory"] = True
        if new in {"SYMLINK", "NON_FILE"}:
            entry["unsafe"] = True
        changed.append(entry)
    return changed
