from __future__ import annotations

import re
import shlex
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
