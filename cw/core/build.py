from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

_CW_MODULE_LAUNCHER = (
    "import sys; sys.path.insert(0, sys.argv.pop(1)); "
    "from cw.cli.main import main; raise SystemExit(main())"
)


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


def controller_command_prefix() -> list[str]:
    """Build an argv prefix pinned to this interpreter and imported package."""

    interpreter = Path(sys.executable).expanduser()
    if not interpreter.is_absolute() or not interpreter.is_file():
        raise RuntimeError("The active Python interpreter cannot be pinned safely")
    return [str(interpreter), "-c", _CW_MODULE_LAUNCHER, str(runtime_root())]


def controller_hook_command() -> str:
    argv = [*controller_command_prefix(), "review", "--hook"]
    if os.name == "nt":
        return subprocess.list2cmdline(argv)
    return shlex.join(argv)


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
    expected = controller_hook_command()
    for group in groups:
        if not isinstance(group, dict):
            continue
        hooks = group.get("hooks")
        if isinstance(hooks, list) and any(
            isinstance(hook, dict)
            and hook.get("type") == "command"
            and hook.get("command") == expected
            for hook in hooks
        ):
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
