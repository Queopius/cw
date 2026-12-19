from __future__ import annotations

import os
import re
import shlex
import shutil
from pathlib import Path, PureWindowsPath

from .errors import CwError, ErrorCode

_SHELL_SYNTAX = re.compile(r"&&|\|\||[;|<>`]|\$\(")
_SHELL_EXECUTABLES = {
    "bash",
    "cmd",
    "cmd.exe",
    "dash",
    "fish",
    "ksh",
    "powershell",
    "powershell.exe",
    "pwsh",
    "sh",
    "zsh",
}


def command_arguments(command: str) -> list[str]:
    """Parse an approved command without enabling shell interpretation."""
    if not command.strip():
        raise CwError("Required command cannot be empty", ErrorCode.SCHEMA_VALIDATION_ERROR)
    if _SHELL_SYNTAX.search(command):
        raise CwError(
            "Required command contains unsupported shell syntax",
            ErrorCode.SCHEMA_VALIDATION_ERROR,
            "Use one executable with explicit arguments; shell pipelines and redirections are not allowed.",
            details=command,
        )
    try:
        arguments = shlex.split(command, posix=True)
    except ValueError as exc:
        raise CwError(
            "Required command has invalid quoting",
            ErrorCode.SCHEMA_VALIDATION_ERROR,
            details=str(exc),
        ) from exc
    if not arguments:
        raise CwError("Required command cannot be empty", ErrorCode.SCHEMA_VALIDATION_ERROR)
    executable = Path(arguments[0]).name.lower()
    if executable in _SHELL_EXECUTABLES:
        raise CwError(
            "Shell interpreters are not allowed as required commands",
            ErrorCode.SCHEMA_VALIDATION_ERROR,
            "Use the underlying executable directly.",
            details=command,
        )
    return arguments


def validate_command_paths(root: Path, argv: list[str]) -> None:
    """Reject explicit command arguments that resolve outside the project."""

    canonical_root = root.resolve(strict=True)
    for raw in argv[1:]:
        value = raw.split("=", 1)[1] if raw.startswith("-") and "=" in raw else raw
        if not value or value.startswith("-"):
            continue
        candidate = Path(value)
        windows_candidate = PureWindowsPath(value)
        if ".." in candidate.parts or ".." in windows_candidate.parts:
            raise CwError(
                "Verification command contains path traversal",
                ErrorCode.SCHEMA_VALIDATION_ERROR,
            )
        if (windows_candidate.drive or windows_candidate.root) and not candidate.is_absolute():
            raise CwError(
                "Verification command path escapes the project",
                ErrorCode.SCHEMA_VALIDATION_ERROR,
            )
        try:
            resolved = candidate.resolve(strict=False) if candidate.is_absolute() else (canonical_root / candidate).resolve(strict=False)
            resolved.relative_to(canonical_root)
        except (OSError, RuntimeError, ValueError) as exc:
            raise CwError(
                "Verification command path escapes the project",
                ErrorCode.SCHEMA_VALIDATION_ERROR,
            ) from exc


def normalize_executable_search_path(root: Path, path: str | None = None) -> str:
    """Resolve relative PATH entries using the verifier's eventual cwd."""
    canonical_root = root.resolve(strict=True)
    raw_path = os.environ.get("PATH", os.defpath) if path is None else path
    entries = raw_path.split(os.pathsep) if raw_path else [os.defpath]
    normalized: list[str] = []
    for entry in entries:
        candidate = Path(entry) if entry else canonical_root
        if not candidate.is_absolute():
            candidate = canonical_root / candidate
        normalized.append(os.path.normpath(os.fspath(candidate)))
    return os.pathsep.join(normalized)


def resolve_command_executable(root: Path, executable: str, *, path: str | None = None) -> Path:
    """Resolve an approved executable before expensive verification setup."""
    candidate = Path(executable)
    has_separator = "/" in executable or "\\" in executable
    if candidate.is_absolute() or has_separator:
        resolved = candidate if candidate.is_absolute() else root / candidate
        if not candidate.is_absolute():
            try:
                resolved.resolve(strict=False).relative_to(root.resolve(strict=True))
            except (OSError, ValueError) as exc:
                raise CwError(
                    "Verification executable path escapes the project",
                    ErrorCode.SCHEMA_VALIDATION_ERROR,
                ) from exc
        try:
            resolved = resolved.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise CwError(
                f"Verification executable is unavailable: {executable}",
                ErrorCode.VERIFICATION_INFRASTRUCTURE_ERROR,
                "Install or configure the required tool, then rerun validation.",
            ) from exc
    else:
        search_path = normalize_executable_search_path(root, path)
        located = shutil.which(executable, path=search_path)
        if located is None:
            raise CwError(
                f"Verification executable is unavailable: {executable}",
                ErrorCode.VERIFICATION_INFRASTRUCTURE_ERROR,
                "Install or configure the required tool, then rerun validation.",
            )
        resolved = Path(located).resolve(strict=True)
    if not resolved.is_file() or not os.access(resolved, os.X_OK):
        raise CwError(
            f"Verification executable is not runnable: {executable}",
            ErrorCode.VERIFICATION_INFRASTRUCTURE_ERROR,
            "Check the tool installation and executable permissions, then rerun validation.",
        )
    return resolved
