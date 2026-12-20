from __future__ import annotations

import hashlib
import os
import queue
import stat
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

MAX_STATUS_BYTES = 2 * 1024 * 1024
MAX_CHANGE_ENTRIES = 20_000
MAX_PATH_BYTES = 4096
MAX_SINGLE_FILE_HASH_BYTES = 64 * 1024 * 1024
MAX_TOTAL_HASH_BYTES = 256 * 1024 * 1024
_STATUS_CHUNK_BYTES = 65_536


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


def project_change_snapshot(root: Path) -> dict[str, str] | None:
    """Hash Git-reported project changes without retaining file contents.

    ``None`` means a snapshot could not be established; callers must preserve
    that uncertainty rather than treating it as an empty change set.
    """
    status_output = _bounded_git_status(root)
    if status_output is None:
        return None

    records = status_output.split(b"\0")
    snapshot: dict[str, str] = {}
    hashed_bytes = 0
    path_count = 0
    try:
        canonical_root = root.resolve(strict=True)
    except (OSError, RuntimeError):
        return None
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
        path_count += len(relative_paths)
        if path_count > MAX_CHANGE_ENTRIES:
            return None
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
        if new in {"SYMLINK", "NON_FILE"}:
            entry["unsafe"] = True
        changed.append(entry)
    return changed
