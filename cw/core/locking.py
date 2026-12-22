from __future__ import annotations

import json
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from .errors import CwError, ErrorCode
from .layout import safe_directory, safe_file
from .platform import process_is_alive
from .utils import utc_now


@contextmanager
def operation_lock(
    root: Path,
    operation: str,
    *,
    expected_root_identity: tuple[int, int] | None = None,
) -> Iterator[None]:
    if expected_root_identity is not None:
        with _pinned_operation_lock(root, operation, expected_root_identity):
            yield
        return
    runtime = safe_directory(root / ".cw", ".cw", create=True)
    locks = safe_directory(runtime / "locks", ".cw/locks", create=True)
    lock = locks / "operation.lock"
    safe_file(lock, ".cw/locks/operation.lock")
    try:
        descriptor = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except FileExistsError:
        try:
            data = json.loads(lock.read_text(encoding="utf-8"))
            pid = int(data.get("pid", 0))
        except (OSError, UnicodeError, ValueError, TypeError):
            pid = 0
        if pid and process_is_alive(pid):
            raise CwError("Another CW operation is active", ErrorCode.LOCKED, "Wait for it to finish, then retry.")
        lock.unlink(missing_ok=True)
        descriptor = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        os.write(descriptor, json.dumps({"pid": os.getpid(), "operation": operation, "started_at": utc_now()}).encode())
        os.close(descriptor)
        yield
    finally:
        lock.unlink(missing_ok=True)


@contextmanager
def _pinned_operation_lock(
    root: Path,
    operation: str,
    expected_root_identity: tuple[int, int],
) -> Iterator[None]:
    required = (os.open, os.mkdir, os.stat, os.unlink)
    if (
        not all(function in os.supports_dir_fd for function in required)
        or not all(hasattr(os, name) for name in ("O_NOFOLLOW", "O_DIRECTORY"))
    ):
        raise CwError("Project root cannot be locked through no-follow directory handles", ErrorCode.INTEGRITY_ERROR)
    root_fd: int | None = None
    runtime_fd: int | None = None
    locks_fd: int | None = None
    lock_fd: int | None = None
    created = False
    try:
        root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        opened_root = os.fstat(root_fd)
        current_root = root.stat(follow_symlinks=False)
        if (
            (opened_root.st_dev, opened_root.st_ino) != expected_root_identity
            or (current_root.st_dev, current_root.st_ino) != expected_root_identity
            or not stat.S_ISDIR(opened_root.st_mode)
            or root.resolve(strict=True) != root
        ):
            raise CwError("Project root was replaced before acquiring its operation lock", ErrorCode.OPERATION_CONFLICT)

        directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        try:
            runtime_fd = os.open(".cw", directory_flags, dir_fd=root_fd)
        except FileNotFoundError:
            os.mkdir(".cw", 0o700, dir_fd=root_fd)
            runtime_fd = os.open(".cw", directory_flags, dir_fd=root_fd)
        try:
            locks_fd = os.open("locks", directory_flags, dir_fd=runtime_fd)
        except FileNotFoundError:
            os.mkdir("locks", 0o700, dir_fd=runtime_fd)
            locks_fd = os.open("locks", directory_flags, dir_fd=runtime_fd)

        payload = json.dumps({"pid": os.getpid(), "operation": operation, "started_at": utc_now()}).encode()
        try:
            lock_fd = os.open(
                "operation.lock", os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                0o600, dir_fd=locks_fd,
            )
        except FileExistsError:
            try:
                existing_fd = os.open("operation.lock", os.O_RDONLY | os.O_NOFOLLOW, dir_fd=locks_fd)
                try:
                    existing = os.fstat(existing_fd)
                    data = bytearray()
                    while chunk := os.read(existing_fd, 65536):
                        data.extend(chunk)
                        if len(data) > 65536:
                            raise ValueError("operation lock exceeds its limit")
                    current = os.stat("operation.lock", dir_fd=locks_fd, follow_symlinks=False)
                    if (current.st_dev, current.st_ino) != (existing.st_dev, existing.st_ino):
                        raise CwError("Operation lock changed during inspection", ErrorCode.OPERATION_CONFLICT)
                    pid = int(json.loads(data.decode("utf-8")).get("pid", 0))
                finally:
                    os.close(existing_fd)
            except CwError:
                raise
            except (OSError, UnicodeError, ValueError, TypeError):
                pid = 0
            if pid and process_is_alive(pid):
                raise CwError("Another CW operation is active", ErrorCode.LOCKED, "Wait for it to finish, then retry.")
            os.unlink("operation.lock", dir_fd=locks_fd)
            lock_fd = os.open(
                "operation.lock", os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                0o600, dir_fd=locks_fd,
            )
        created = True
        offset = 0
        while offset < len(payload):
            written = os.write(lock_fd, payload[offset:])
            if written <= 0:
                raise CwError("Operation lock made no write progress", ErrorCode.INTEGRITY_ERROR)
            offset += written
        os.fsync(lock_fd)
        os.fsync(locks_fd)
        yield
    finally:
        if created and locks_fd is not None and lock_fd is not None:
            try:
                lock_stat = os.stat("operation.lock", dir_fd=locks_fd, follow_symlinks=False)
                opened_lock = os.fstat(lock_fd)
                if (lock_stat.st_dev, lock_stat.st_ino) == (opened_lock.st_dev, opened_lock.st_ino):
                    os.unlink("operation.lock", dir_fd=locks_fd)
                    os.fsync(locks_fd)
            except OSError:
                pass
        for descriptor in (lock_fd, locks_fd, runtime_fd, root_fd):
            if descriptor is not None:
                try:
                    os.close(descriptor)
                except OSError:
                    pass
