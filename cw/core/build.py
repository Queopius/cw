from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

_CW_MODULE_LAUNCHER = (
    "import sys; sys.path.insert(0, sys.argv.pop(1)); "
    "from cw.cli.main import main; raise SystemExit(main())"
)
_MAX_RUNTIME_FILES = 20_000
_MAX_RUNTIME_BYTES = 512 * 1024 * 1024


def runtime_root() -> Path:
    return Path(__file__).resolve().parents[2]


def active_console_executable() -> Path | None:
    """Resolve the console launcher that started this CW process, if any."""

    invoked = Path(sys.argv[0]).expanduser()
    if invoked.name.casefold() not in {"cw", "cw.exe", "cw.cmd"}:
        return None
    # Do not resolve a bare name through PATH: PATH may have changed since the
    # process started and would then report a different controller.
    if not invoked.is_absolute() and invoked.parent == Path("."):
        return None
    try:
        resolved = invoked.resolve(strict=True)
    except OSError:
        return None
    return resolved if resolved.is_file() else None


def controller_command_prefix(
    runtime: Path | None = None,
    interpreter: Path | None = None,
) -> list[str]:
    """Build an argv prefix pinned to this interpreter and imported package."""

    selected_interpreter = Path(interpreter or sys.executable).expanduser()
    selected_runtime = Path(runtime or runtime_root()).expanduser()
    try:
        canonical_interpreter = selected_interpreter.resolve(strict=True)
        canonical_runtime = selected_runtime.resolve(strict=True)
    except OSError as exc:
        raise RuntimeError("The active CW runtime cannot be pinned safely") from exc
    if (
        not selected_interpreter.is_absolute()
        or not canonical_interpreter.is_file()
        or not selected_runtime.is_absolute()
        or not (canonical_runtime / "cw" / "cli" / "main.py").is_file()
    ):
        raise RuntimeError("The active Python interpreter cannot be pinned safely")
    return [str(canonical_interpreter), "-c", _CW_MODULE_LAUNCHER, str(canonical_runtime)]


def controller_hook_command(
    runtime: Path | None = None,
    interpreter: Path | None = None,
) -> str:
    argv = [*controller_command_prefix(runtime, interpreter), "review", "--hook"]
    if os.name == "nt":
        return subprocess.list2cmdline(argv)
    return shlex.join(argv)


def _read_runtime_file(path: Path) -> tuple[str, int, int]:
    try:
        before = path.stat(follow_symlinks=False)
        if not stat.S_ISREG(before.st_mode):
            raise RuntimeError("The active CW runtime contains a non-regular file")
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError as exc:
        raise RuntimeError("The active CW runtime cannot be inspected safely") from exc
    try:
        opened = os.fstat(descriptor)
        expected = (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns, before.st_mode)
        if (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns, opened.st_mode) != expected:
            raise RuntimeError("The active CW runtime changed during inspection")
        digest = hashlib.sha256()
        total = 0
        while chunk := os.read(descriptor, 1024 * 1024):
            total += len(chunk)
            if total > _MAX_RUNTIME_BYTES:
                raise RuntimeError("The active CW runtime exceeds its integrity scan limit")
            digest.update(chunk)
        after = os.fstat(descriptor)
        current = path.stat(follow_symlinks=False)
        if (
            (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns, after.st_mode)
            != (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns, opened.st_mode)
            or (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns, current.st_ctime_ns, current.st_mode)
            != expected
            or total != before.st_size
        ):
            raise RuntimeError("The active CW runtime changed during inspection")
        return digest.hexdigest(), total, stat.S_IMODE(before.st_mode)
    finally:
        os.close(descriptor)


def _runtime_package_identity(root: Path) -> tuple[str, int, int, bool]:
    package = root / "cw"
    try:
        metadata = package.stat(follow_symlinks=False)
    except OSError as exc:
        raise RuntimeError("The active CW package cannot be inspected safely") from exc
    if not stat.S_ISDIR(metadata.st_mode) or package.is_symlink():
        raise RuntimeError("The active CW package root is unsafe")

    entries: list[dict[str, Any]] = []
    total_bytes = 0
    scanned_entries = 0
    nofollow_dirfd = (
        os.open in os.supports_dir_fd
        and os.stat in os.supports_dir_fd
        and os.listdir in os.supports_fd
        and all(hasattr(os, name) for name in ("O_NOFOLLOW", "O_DIRECTORY"))
    )

    if nofollow_dirfd:
        directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        file_flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_BINARY", 0)
        try:
            root_fd = os.open(package, directory_flags)
            opened_root = os.fstat(root_fd)
            if (opened_root.st_dev, opened_root.st_ino) != (metadata.st_dev, metadata.st_ino):
                raise RuntimeError("The active CW package root changed during inspection")
        except OSError as exc:
            raise RuntimeError("The active CW package cannot be opened with no-follow handles") from exc

        def stat_identity(value: os.stat_result) -> tuple[int, int, int, int, int, int]:
            return (value.st_dev, value.st_ino, value.st_size, value.st_mode, value.st_mtime_ns, value.st_ctime_ns)

        def walk(directory_fd: int, parent: str, depth: int = 0) -> None:
            nonlocal scanned_entries, total_bytes
            if depth > 256:
                raise RuntimeError("The active CW package exceeds its directory depth limit")
            directory_before = os.fstat(directory_fd)
            try:
                names_before = sorted(os.listdir(directory_fd))
            except OSError as exc:
                raise RuntimeError("The active CW package cannot be enumerated safely") from exc
            for name in names_before:
                scanned_entries += 1
                if scanned_entries > _MAX_RUNTIME_FILES:
                    raise RuntimeError("The active CW package exceeds its path inventory limit")
                try:
                    name.encode("utf-8")
                    child_stat = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                except (OSError, UnicodeEncodeError) as exc:
                    raise RuntimeError("The active CW package changed or contains an invalid path") from exc
                if stat.S_ISLNK(child_stat.st_mode):
                    raise RuntimeError("The active CW package contains a symbolic link")
                relative = f"{parent}/{name}" if parent else name
                if stat.S_ISDIR(child_stat.st_mode):
                    try:
                        child_fd = os.open(name, directory_flags, dir_fd=directory_fd)
                    except OSError as exc:
                        raise RuntimeError("The active CW package directory changed during inspection") from exc
                    try:
                        opened_child = os.fstat(child_fd)
                        if stat_identity(opened_child) != stat_identity(child_stat):
                            raise RuntimeError("The active CW package directory changed during inspection")
                        walk(child_fd, relative, depth + 1)
                        current_child = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                        if stat_identity(current_child) != stat_identity(opened_child):
                            raise RuntimeError("The active CW package directory was replaced during inspection")
                    finally:
                        os.close(child_fd)
                    continue
                if not stat.S_ISREG(child_stat.st_mode):
                    raise RuntimeError("The active CW package contains a special file")
                if len(entries) >= _MAX_RUNTIME_FILES:
                    raise RuntimeError("The active CW package exceeds its file inventory limit")
                try:
                    descriptor = os.open(name, file_flags, dir_fd=directory_fd)
                except OSError as exc:
                    raise RuntimeError("The active CW package file changed during inspection") from exc
                try:
                    opened = os.fstat(descriptor)
                    if stat_identity(opened) != stat_identity(child_stat):
                        raise RuntimeError("The active CW package file changed during inspection")
                    digest = hashlib.sha256()
                    size = 0
                    while chunk := os.read(descriptor, 1024 * 1024):
                        size += len(chunk)
                        total_bytes += len(chunk)
                        if total_bytes > _MAX_RUNTIME_BYTES:
                            raise RuntimeError("The active CW package exceeds its integrity scan limit")
                        digest.update(chunk)
                    after = os.fstat(descriptor)
                    current_child = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                    if (
                        stat_identity(after) != stat_identity(opened)
                        or stat_identity(current_child) != stat_identity(opened)
                        or size != opened.st_size
                    ):
                        raise RuntimeError("The active CW package file changed during inspection")
                    entries.append({
                        "path": relative,
                        "mode": stat.S_IMODE(opened.st_mode),
                        "size_bytes": size,
                        "sha256": digest.hexdigest(),
                    })
                finally:
                    os.close(descriptor)
            try:
                names_after = sorted(os.listdir(directory_fd))
            except OSError as exc:
                raise RuntimeError("The active CW package changed during inspection") from exc
            directory_after = os.fstat(directory_fd)
            if names_after != names_before or stat_identity(directory_after) != stat_identity(directory_before):
                raise RuntimeError("The active CW package directory changed during inspection")

        try:
            walk(root_fd, "")
            current_root = package.stat(follow_symlinks=False)
            final_root = os.fstat(root_fd)
            if stat_identity(current_root) != stat_identity(final_root):
                raise RuntimeError("The active CW package root was replaced during inspection")
        finally:
            os.close(root_fd)
    else:
        pending = [(package, 0)]
        while pending:
            directory, depth = pending.pop()
            if depth > 256:
                raise RuntimeError("The active CW package exceeds its directory depth limit")
            try:
                with os.scandir(directory) as scan:
                    children = sorted(scan, key=lambda item: item.name, reverse=True)
            except OSError as exc:
                raise RuntimeError("The active CW package cannot be enumerated safely") from exc
            for child in children:
                scanned_entries += 1
                if scanned_entries > _MAX_RUNTIME_FILES:
                    raise RuntimeError("The active CW package exceeds its path inventory limit")
                relative = Path(child.path).relative_to(package).as_posix()
                try:
                    child_stat = child.stat(follow_symlinks=False)
                except OSError as exc:
                    raise RuntimeError("The active CW package changed during inspection") from exc
                if stat.S_ISLNK(child_stat.st_mode):
                    raise RuntimeError("The active CW package contains a symbolic link")
                if stat.S_ISDIR(child_stat.st_mode):
                    pending.append((Path(child.path), depth + 1))
                    continue
                if not stat.S_ISREG(child_stat.st_mode):
                    raise RuntimeError("The active CW package contains a special file")
                if len(entries) >= _MAX_RUNTIME_FILES:
                    raise RuntimeError("The active CW package exceeds its file inventory limit")
                content_sha256, size, mode = _read_runtime_file(Path(child.path))
                total_bytes += size
                if total_bytes > _MAX_RUNTIME_BYTES:
                    raise RuntimeError("The active CW package exceeds its integrity scan limit")
                entries.append({"path": relative, "mode": mode, "size_bytes": size, "sha256": content_sha256})
    entries.sort(key=lambda item: item["path"])
    canonical = json.dumps(entries, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest(), len(entries), total_bytes, nofollow_dirfd


def _read_runtime_version(root: Path) -> tuple[str, str]:
    path = root / "VERSION"
    try:
        before = path.stat(follow_symlinks=False)
        if not stat.S_ISREG(before.st_mode) or before.st_size > 256:
            raise RuntimeError("The active CW runtime version file is unsafe")
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError as exc:
        raise RuntimeError("The active CW runtime version cannot be inspected safely") from exc
    try:
        opened = os.fstat(descriptor)
        expected = (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns, before.st_mode)
        if (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns, opened.st_mode) != expected:
            raise RuntimeError("The active CW runtime version changed during inspection")
        raw = os.read(descriptor, 257)
        after = os.fstat(descriptor)
        current = path.stat(follow_symlinks=False)
        if (
            len(raw) != before.st_size
            or len(raw) > 256
            or (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns, after.st_mode)
            != (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns, opened.st_mode)
            or (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns, current.st_ctime_ns, current.st_mode)
            != expected
        ):
            raise RuntimeError("The active CW runtime version changed during inspection")
        try:
            version = raw.decode("utf-8").strip()
        except UnicodeError as exc:
            raise RuntimeError("The active CW runtime version is not UTF-8") from exc
        if not version or re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.-]+)?", version) is None:
            raise RuntimeError("The active CW runtime version is invalid")
        return version, hashlib.sha256(raw).hexdigest()
    finally:
        os.close(descriptor)


def runtime_identity(
    runtime: Path | None = None,
    interpreter: Path | None = None,
) -> dict[str, Any]:
    """Return a bounded identity and content fingerprint for one CW runtime."""

    selected_runtime = Path(runtime or runtime_root()).expanduser()
    selected_interpreter = Path(interpreter or sys.executable).expanduser()
    prefix = controller_command_prefix(selected_runtime, selected_interpreter)
    canonical_runtime = Path(prefix[3])
    canonical_interpreter = Path(prefix[0])
    executable_sha256, executable_bytes, executable_mode = _read_runtime_file(canonical_interpreter)
    package_sha256, package_files, package_bytes, package_nofollow = _runtime_package_identity(canonical_runtime)
    metadata = build_metadata(canonical_runtime)
    source = source_build(canonical_runtime)
    version, version_sha256 = _read_runtime_version(canonical_runtime)
    build = metadata.get("commit")
    if not isinstance(build, str) or not build or build == "unknown":
        raise RuntimeError("The active CW build provenance is unavailable")
    return {
        "version": version,
        "version_file_sha256": f"sha256:{version_sha256}",
        "runtime_root": str(canonical_runtime),
        "executable": str(canonical_interpreter),
        "python_version": (
            sys.version.split()[0]
            if canonical_interpreter == Path(sys.executable).resolve(strict=True)
            else None
        ),
        "build": build,
        "build_source": metadata.get("source", "unknown"),
        "source_build": source,
        "executable_sha256": f"sha256:{executable_sha256}",
        "executable_size_bytes": executable_bytes,
        "executable_mode": executable_mode,
        "package_sha256": f"sha256:{package_sha256}",
        "package_file_count": package_files,
        "package_size_bytes": package_bytes,
        "filesystem_identity": "descriptor_relative_nofollow" if package_nofollow else "path_checked_only",
        "controller_command": controller_hook_command(canonical_runtime, canonical_interpreter),
        "controller_prefix": prefix,
    }


def parse_controller_hook_command(command: str) -> tuple[Path, Path] | None:
    """Parse only the canonical CW module launcher command, never an arbitrary shell command."""

    if not isinstance(command, str) or not command:
        return None
    try:
        if os.name == "nt":
            import ctypes

            argc = ctypes.c_int()
            shell32 = ctypes.windll.shell32
            shell32.CommandLineToArgvW.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_int)]
            shell32.CommandLineToArgvW.restype = ctypes.POINTER(ctypes.c_wchar_p)
            argv_pointer = shell32.CommandLineToArgvW(command, ctypes.byref(argc))
            if not argv_pointer:
                return None
            try:
                argv = [argv_pointer[index] for index in range(argc.value)]
            finally:
                ctypes.windll.kernel32.LocalFree(argv_pointer)
        else:
            argv = shlex.split(command, posix=True)
    except (OSError, ValueError, AttributeError):
        return None
    if (
        len(argv) != 6
        or argv[1] != "-c"
        or argv[2] != _CW_MODULE_LAUNCHER
        or argv[4:] != ["review", "--hook"]
        or not Path(argv[0]).is_absolute()
        or not Path(argv[3]).is_absolute()
    ):
        return None
    interpreter = Path(argv[0])
    runtime = Path(argv[3])
    try:
        interpreter = _resolve_controller_interpreter(interpreter)
        runtime = runtime.resolve(strict=True)
    except OSError:
        return None
    if interpreter is None:
        return None
    return runtime, interpreter


def _file_identity(metadata: os.stat_result) -> tuple[int, int, int, int, int, int]:
    return (
        metadata.st_dev,
        metadata.st_ino,
        metadata.st_mode,
        metadata.st_size,
        metadata.st_mtime_ns,
        metadata.st_ctime_ns,
    )


def _same_path_and_handle_identity(path_metadata: os.stat_result, handle_metadata: os.stat_result) -> bool:
    """Compare a path stat with its open handle without Windows CRT field drift."""

    stable_fields = (
        path_metadata.st_dev,
        path_metadata.st_ino,
        stat.S_IFMT(path_metadata.st_mode),
        path_metadata.st_size,
        path_metadata.st_mtime_ns,
    )
    handle_fields = (
        handle_metadata.st_dev,
        handle_metadata.st_ino,
        stat.S_IFMT(handle_metadata.st_mode),
        handle_metadata.st_size,
        handle_metadata.st_mtime_ns,
    )
    if stable_fields != handle_fields:
        return False
    return os.name == "nt" or _file_identity(path_metadata) == _file_identity(handle_metadata)


def _same_path(left: Path, right: Path) -> bool:
    return os.path.normcase(os.path.normpath(str(left))) == os.path.normcase(os.path.normpath(str(right)))


def _python_executable_name(path: Path) -> str | None:
    name = path.name.casefold().removesuffix(".exe")
    return name if re.fullmatch(r"python(?:[0-9]+(?:\.[0-9]+)*t?)?", name) else None


def _resolve_controller_interpreter(path: Path) -> Path | None:
    """Resolve a canonical interpreter or a stable, same-directory Python alias.

    Only a direct version alias such as ``python3 -> python3.10`` is accepted.
    It must resolve to the canonical executable in the same directory and keep
    the same filesystem identity across descriptor and path checks.
    """
    if not path.is_absolute():
        return None
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_CLOEXEC", 0)
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        canonical = path.resolve(strict=True)
        parent = path.parent
        if not parent.is_absolute() or not _same_path(parent.resolve(strict=True), parent):
            return None
        alias_before = path.lstat()
        parent_before = parent.stat(follow_symlinks=False)
        if not stat.S_ISDIR(parent_before.st_mode):
            return None
        if stat.S_ISLNK(alias_before.st_mode):
            alias_name = _python_executable_name(path)
            canonical_name = _python_executable_name(canonical)
            if (
                alias_name is None
                or canonical_name is None
                or canonical.parent != parent
                or not canonical_name.startswith(alias_name)
                or canonical_name == alias_name
            ):
                return None
            link_text = os.readlink(path)
            direct_target = Path(link_text)
            if not direct_target.is_absolute():
                direct_target = parent / direct_target
            if not _same_path(direct_target, canonical):
                return None
        elif not stat.S_ISREG(alias_before.st_mode) or not _same_path(path, canonical):
            return None

        canonical_before = canonical.lstat()
        if not stat.S_ISREG(canonical_before.st_mode):
            return None
        canonical_fd = os.open(canonical, flags | nofollow)
        alias_fd = os.open(path, flags | (0 if stat.S_ISLNK(alias_before.st_mode) else nofollow))
        try:
            canonical_opened = os.fstat(canonical_fd)
            alias_opened = os.fstat(alias_fd)
            if (
                not _same_path_and_handle_identity(canonical_before, canonical_opened)
                or _file_identity(alias_opened) != _file_identity(canonical_opened)
                or not stat.S_ISREG(canonical_opened.st_mode)
                or (os.name != "nt" and canonical_opened.st_mode & 0o111 == 0)
            ):
                return None
            alias_after = path.lstat()
            canonical_after = canonical.lstat()
            parent_after = parent.stat(follow_symlinks=False)
            if (
                _file_identity(alias_before) != _file_identity(alias_after)
                or _file_identity(parent_before) != _file_identity(parent_after)
                or _file_identity(canonical_before) != _file_identity(canonical_after)
                or not _same_path_and_handle_identity(canonical_after, os.fstat(canonical_fd))
                or not _same_path_and_handle_identity(canonical_after, os.fstat(alias_fd))
                or not _same_path(path.resolve(strict=True), canonical)
            ):
                return None
            if stat.S_ISLNK(alias_before.st_mode) and os.readlink(path) != link_text:
                return None
        finally:
            os.close(alias_fd)
            os.close(canonical_fd)
        return canonical
    except (OSError, RuntimeError, ValueError):
        return None


def controller_runtime_identities_match(left: dict[str, Any], right: dict[str, Any]) -> bool:
    """Compare verified runtime identity fields, independent of argv spelling."""
    fields = (
        "version",
        "version_file_sha256",
        "runtime_root",
        "build",
        "build_source",
        "source_build",
        "executable",
        "executable_sha256",
        "executable_size_bytes",
        "executable_mode",
        "package_sha256",
        "package_file_count",
        "package_size_bytes",
        "controller_command",
        "controller_prefix",
    )
    return all(left.get(field) == right.get(field) for field in fields)


def configured_controller_hook(root: Path) -> bool:
    """Check that the project Stop hook invokes this exact controller build."""

    path = root / ".codex" / "hooks.json"
    if path.is_symlink() or path.parent.is_symlink() or not path.is_file():
        return False
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    document_hooks = value.get("hooks") if isinstance(value, dict) else None
    if not isinstance(document_hooks, dict):
        return False
    groups = document_hooks.get("Stop", [])
    if not isinstance(groups, list):
        return False
    try:
        expected = (runtime_root().resolve(strict=True), Path(sys.executable).resolve(strict=True))
    except OSError:
        return False
    for group in groups:
        if not isinstance(group, dict):
            continue
        hooks = group.get("hooks")
        if not isinstance(hooks, list):
            continue
        for hook in hooks:
            if not isinstance(hook, dict) or hook.get("type") != "command":
                continue
            parsed = parse_controller_hook_command(hook.get("command", ""))
            if parsed == expected:
                return True
    return False


def git_build(root: Path) -> str | None:
    completed = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=root, text=True, encoding="utf-8", errors="replace",
        capture_output=True, timeout=5, check=False,
    )
    value = completed.stdout.strip()
    if completed.returncode != 0 or not value:
        return None
    dirty = subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=normal"], cwd=root,
        text=True, encoding="utf-8", errors="replace", capture_output=True, timeout=5, check=False,
    )
    return f"{value}-dirty" if dirty.returncode == 0 and dirty.stdout.strip() else value


def build_metadata(root: Path | None = None) -> dict[str, Any]:
    root = (root or runtime_root()).resolve()
    path = root / "BUILD.json"
    if path.is_file() and not path.is_symlink():
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(value, dict) and isinstance(value.get("commit"), str):
                return value
        except (OSError, json.JSONDecodeError):
            pass
    return {"commit": git_build(root) or "unknown", "source": "development"}


def source_build(cwd: Path | None = None) -> str | None:
    root = (cwd or Path.cwd()).resolve()
    if not (root / ".git").exists() or not (root / "pyproject.toml").is_file() or not (root / "cw").is_dir():
        return None
    return git_build(root)


def version_diagnostics(cwd: Path | None = None) -> dict[str, Any]:
    runtime = runtime_root()
    metadata = build_metadata(runtime)
    source = source_build(cwd)
    executable = active_console_executable() or Path(sys.executable).resolve(strict=False)
    installed = str(metadata.get("commit", "unknown"))
    return {
        "executable": str(Path(executable).expanduser().resolve(strict=False)),
        "runtime": str(runtime),
        "build": installed,
        "build_source": str(metadata.get("source", "unknown")),
        "source_build": source,
        "source_match": None if source is None or installed == "unknown" else source == installed,
    }
