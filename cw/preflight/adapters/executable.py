from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cw.core.errors import CwError, ErrorCode
from cw.update.models import Version

TOOLS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "cargo": (("cargo",), ("--version",)),
    "codex": (("codex",), ("--version",)),
    "git": (("git",), ("--version",)),
    "node": (("node",), ("--version",)),
    "npm": (("npm",), ("--version",)),
    "python": (("python3", "python"), ("--version",)),
    "rustc": (("rustc",), ("--version",)),
}
_VERSION_OUTPUTS = {
    "cargo": re.compile(
        r"cargo (?P<version>[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?)(?: \([0-9a-f]{7,40} [0-9]{4}-[0-9]{2}-[0-9]{2}\))?"
    ),
    "codex": re.compile(
        r"codex(?:-cli)?(?: version)? (?P<version>[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?)"
    ),
    "git": re.compile(
        r"git version (?P<version>[0-9]+\.[0-9]+\.[0-9]+)(?:\.[0-9A-Za-z-]+)*"
    ),
    "node": re.compile(
        r"v?(?P<version>[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?)"
    ),
    "npm": re.compile(
        r"(?P<version>[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?)"
    ),
    "python": re.compile(
        r"Python (?P<version>[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?)"
    ),
    "rustc": re.compile(
        r"rustc (?P<version>[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?)(?: \([0-9a-f]{7,40} [0-9]{4}-[0-9]{2}-[0-9]{2}\))?"
    ),
}
_VERSION_TIMEOUT_SECONDS = 5


@dataclass(frozen=True, slots=True)
class ResolvedTool:
    path: Path
    identity: str


def _invalid(message: str) -> CwError:
    return CwError(message, ErrorCode.SCHEMA_VALIDATION_ERROR)


def _version(value: Any, label: str) -> Version:
    if not isinstance(value, str):
        raise _invalid(f"Preflight {label} must be a semantic version")
    try:
        return Version.parse(value)
    except CwError as exc:
        raise _invalid(f"Preflight {label} must be a semantic version") from exc


def _stat_identity(path: Path, metadata: os.stat_result) -> str:
    return hashlib.sha256(
        (
            f"{path}\0{metadata.st_dev}\0{metadata.st_ino}\0{metadata.st_size}\0"
            f"{metadata.st_mtime_ns}\0{metadata.st_ctime_ns}\0{metadata.st_mode}\0{getattr(metadata, 'st_uid', 0)}"
        ).encode()
    ).hexdigest()


def _resolve_tool(tool: str) -> ResolvedTool | None:
    names, _ = TOOLS[tool]
    path_value = os.environ.get("PATH")
    if not path_value:
        return None
    for name in names:
        found = shutil.which(name, path=path_value)
        if found is None:
            continue
        try:
            path = Path(found).resolve(strict=True)
            metadata = path.stat()
        except (OSError, RuntimeError):
            continue
        if not path.is_file() or not os.access(path, os.X_OK):
            continue
        return ResolvedTool(path, _stat_identity(path, metadata))
    return None


def _version_result(
    tool: str, resolved: ResolvedTool
) -> tuple[str, str | None, str | None]:
    _, arguments = TOOLS[tool]
    try:
        current = _resolve_tool(tool)
        if (
            current is None
            or current.path != resolved.path
            or current.identity != resolved.identity
        ):
            return "UNKNOWN", None, "EXECUTABLE_CHANGED_BEFORE_PROBE"
        completed = subprocess.run(
            [os.fspath(resolved.path), *arguments],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_VERSION_TIMEOUT_SECONDS,
            check=False,
            shell=False,
            close_fds=True,
        )
        after = resolved.path.stat()
        if _stat_identity(resolved.path, after) != resolved.identity:
            return "UNKNOWN", None, "EXECUTABLE_CHANGED_DURING_PROBE"
        if completed.returncode != 0:
            return "UNKNOWN", None, "EXECUTABLE_VERSION_PROBE_FAILED"
        output = completed.stdout[:4096].strip()
        match = _VERSION_OUTPUTS[tool].fullmatch(output)
        if match is None:
            return "UNKNOWN", None, "EXECUTABLE_VERSION_UNRECOGNIZED"
        return "PASS", match.group("version"), None
    except (OSError, subprocess.SubprocessError):
        return "UNKNOWN", None, "EXECUTABLE_VERSION_PROBE_FAILED"


class ExecutableProbeAdapter:
    """Closed probes for a small allowlist of operator-provided executables."""

    def validate(self, probe: dict[str, Any]) -> None:
        tool = probe.get("tool")
        if not isinstance(tool, str) or tool not in TOOLS:
            raise _invalid("Preflight executable tool is unsupported")
        probe_type = probe.get("type")
        if probe_type == "executable.present":
            if set(probe) != {"type", "tool"}:
                raise _invalid("executable.present parameters are invalid")
            return
        if probe_type != "executable.version":
            raise _invalid("Preflight executable probe type is unsupported")
        if set(probe) - {"type", "tool", "minimum", "maximum_exclusive"}:
            raise _invalid("executable.version parameters are invalid")
        if not ({"minimum", "maximum_exclusive"} & set(probe)):
            raise _invalid("executable.version needs a version bound")
        minimum = _version(probe["minimum"], "minimum") if "minimum" in probe else None
        maximum = (
            _version(probe["maximum_exclusive"], "maximum_exclusive")
            if "maximum_exclusive" in probe
            else None
        )
        if minimum is not None and maximum is not None and minimum >= maximum:
            raise _invalid("Preflight version bounds are empty")

    def evaluate(self, probe: dict[str, Any]) -> dict[str, Any]:
        tool = str(probe["tool"])
        resolved = _resolve_tool(tool)
        if resolved is None:
            return {
                "status": "BLOCKED",
                "diagnostic_code": "EXECUTABLE_NOT_FOUND",
                "message": f"Required executable '{tool}' was not found on the current PATH.",
                "observed": {"tool": tool, "present": False},
            }
        observed: dict[str, Any] = {
            "tool": tool,
            "present": True,
            "executable_metadata_sha256": resolved.identity,
        }
        if probe["type"] == "executable.present":
            return {
                "status": "PASS",
                "diagnostic_code": None,
                "message": None,
                "observed": observed,
            }
        status, actual_text, diagnostic_code = _version_result(tool, resolved)
        if status != "PASS" or actual_text is None:
            return {
                "status": "UNKNOWN",
                "diagnostic_code": diagnostic_code,
                "message": "The executable was found, but its version could not be verified safely.",
                "observed": observed,
            }
        observed["version"] = actual_text
        actual = _version(actual_text, "observed version")
        minimum = _version(probe["minimum"], "minimum") if "minimum" in probe else None
        maximum = (
            _version(probe["maximum_exclusive"], "maximum_exclusive")
            if "maximum_exclusive" in probe
            else None
        )
        if minimum is not None and actual < minimum:
            status, diagnostic_code = "BLOCKED", "EXECUTABLE_VERSION_TOO_OLD"
        elif maximum is not None and actual >= maximum:
            status, diagnostic_code = "BLOCKED", "EXECUTABLE_VERSION_TOO_NEW"
        else:
            status, diagnostic_code = "PASS", None
        return {
            "status": status,
            "diagnostic_code": diagnostic_code,
            "message": None
            if status == "PASS"
            else f"Observed {tool} {actual_text} does not meet the declared version range.",
            "observed": observed,
        }
