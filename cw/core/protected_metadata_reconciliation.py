from __future__ import annotations

import ast
import base64
import copy
import difflib
import hashlib
import json
import os
import re
import secrets
import shlex
import stat
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

from cw import __version__

from .authorization import OperationContext, validate_authorization
from .build import (
    controller_command_prefix,
    controller_hook_command,
    controller_runtime_identities_match,
    parse_controller_hook_command,
    runtime_identity,
)
from .errors import CwError, ErrorCode
from .initialize import backup_metadata
from .layout import safe_directory, safe_file, validate_tree
from .platform import fsync_directory
from .revisions import active_revision
from .schema import SCHEMA_VERSION
from .state import load_state, validate_state
from .utils import (
    atomic_json_new,
    atomic_write_bytes,
    load_json,
    sha256_bytes,
    sha256_file,
    utc_now,
)
from .workflow import load_workflow, workflow_hash

PROPOSALS = ".cw/protected-metadata-proposals"
RECEIPTS = ".cw/protected-metadata-reconciliations"
TRANSACTION = ".cw/runtime/protected-metadata-reconciliation-transaction.json"
AUTHORIZATION_ACTION = "protected_metadata.reconcile.apply"
RUNTIME_BINDING_AUTHORIZATION = "runtime_binding.apply"
RUNTIME_BINDING_ROLLBACK_AUTHORIZATION = "runtime_binding.rollback"
RUNTIME_BINDING_PROPOSALS = ".cw/runtime/runtime-binding-proposals"
RUNTIME_BINDING_RECEIPTS = ".cw/runtime/runtime-binding-receipts"
RUNTIME_BINDING_PATHS = (".codex/hooks.json", ".codex/hooks/phase_gate.py")
RUNTIME_BINDING_ID = re.compile(r"(?:rb|rbr)-[0-9a-f]{64}")
PROPOSAL_ID = re.compile(r"pmr-[0-9a-f]{64}")
SHA256 = re.compile(r"sha256:[0-9a-f]{64}")
HEX_ID = re.compile(r"[0-9a-f]{64}")
_PROPOSAL_FIELDS = {
    "schema_version", "kind", "project_id", "repository_root_fingerprint", "workflow_id", "phase",
    "workflow_sha256", "state_sha256", "plan_revision_id", "plan_revision_sha256", "core_version",
    "entries", "effects", "reason", "created_at", "proposal_id", "proposal_sha256",
}
_RECEIPT_FIELDS = {
    "schema_version", "kind", "proposal_id", "proposal_sha256", "project_id",
    "repository_root_fingerprint", "workflow_id", "phase", "workflow_sha256",
    "plan_revision_id", "plan_revision_sha256", "metadata_sha256", "entries", "backup",
    "backup_sha256", "backup_state_sha256", "before_state_sha256", "authorization", "applied_at",
    "cw_version", "readiness_granted", "gate_created", "acceptance_granted", "completion_granted",
    "receipt_sha256",
}
_EVENT_FIELDS = {
    "timestamp", "phase", "action", "event_id", "proposal_id", "proposal_sha256", "receipt",
    "receipt_sha256", "metadata_sha256", "workflow_sha256", "plan_revision_id", "operation_id",
    "actor_id", "actor_origin", "authorization_nonce",
}
FailureInjector = Callable[[str], None]
PROTECTED_PATHS = (
    ".codex/hooks.json",
    ".codex/hooks/phase_gate.py",
    ".codex/prompts/reviewer.md",
    ".codex/schemas/phase-review.schema.json",
    ".codex/schemas/ready-for-review.schema.json",
    ".codex/workflow/phases.yaml",
)

_RUNTIME_PROPOSAL_FIELDS = {
    "schema_version", "kind", "project_id", "repository_root_fingerprint", "project_root_identity", "workflow_id", "phase",
    "workflow_sha256", "state_sha256", "plan_revision_id", "plan_revision_sha256", "current_runtime",
    "target_runtime", "entries", "reason", "created_at", "proposal_id", "proposal_sha256", "rollback_of",
}
_RUNTIME_RECEIPT_FIELDS = {
    "schema_version", "kind", "operation", "proposal_id", "proposal_sha256", "project_id",
    "repository_root_fingerprint", "project_root_identity", "workflow_id", "phase", "workflow_sha256", "state_sha256",
    "plan_revision_id", "plan_revision_sha256", "current_runtime", "target_runtime", "entries",
    "backup", "backup_sha256", "backup_state_sha256", "authorization", "applied_at",
    "readiness_granted", "gate_created", "acceptance_granted", "completion_granted", "receipt_sha256",
}
_RUNTIME_IDENTITY_FIELDS = {
    "version", "version_file_sha256", "runtime_root", "executable", "python_version", "build", "build_source",
    "source_build", "executable_sha256", "executable_size_bytes", "executable_mode", "package_sha256",
    "package_file_count", "package_size_bytes", "filesystem_identity", "controller_command", "controller_prefix",
}


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _digest(value: dict[str, Any], *, omit: tuple[str, ...] = ()) -> str:
    return sha256_bytes(_canonical({key: item for key, item in value.items() if key not in omit}))


def _runtime_binding_proposal_path(root: Path, identifier: str, *, create: bool = False) -> Path:
    if not isinstance(identifier, str) or RUNTIME_BINDING_ID.fullmatch(identifier) is None:
        raise CwError("Runtime binding proposal identity is invalid", ErrorCode.USAGE_ERROR, exit_code=2)
    directory = safe_directory(root / RUNTIME_BINDING_PROPOSALS, RUNTIME_BINDING_PROPOSALS, create=create)
    return safe_file(directory / f"{identifier}.json", f"{RUNTIME_BINDING_PROPOSALS}/{identifier}.json", required=True)


def _runtime_binding_receipt_path(root: Path, identifier: str, *, create: bool = False) -> Path:
    if not isinstance(identifier, str) or RUNTIME_BINDING_ID.fullmatch(identifier) is None:
        raise CwError("Runtime binding receipt identity is invalid", ErrorCode.USAGE_ERROR, exit_code=2)
    directory = safe_directory(root / RUNTIME_BINDING_RECEIPTS, RUNTIME_BINDING_RECEIPTS, create=create)
    return safe_file(directory / f"{identifier}.json", f"{RUNTIME_BINDING_RECEIPTS}/{identifier}.json")


def _valid_runtime_identity(value: Any) -> bool:
    if not isinstance(value, dict) or set(value) != _RUNTIME_IDENTITY_FIELDS:
        return False
    if any(
        not isinstance(value.get(key), str) or SHA256.fullmatch(value[key]) is None
        for key in ("version_file_sha256", "executable_sha256", "package_sha256")
    ):
        return False
    if any(
        isinstance(value.get(key), bool) or not isinstance(value.get(key), int) or value[key] < 0
        for key in ("executable_size_bytes", "executable_mode", "package_file_count", "package_size_bytes")
    ):
        return False
    if (
        value["executable_mode"] > 0o777
        or value["package_file_count"] > 20_000
        or value["package_size_bytes"] > 512 * 1024 * 1024
        or not isinstance(value.get("version"), str)
        or not isinstance(value.get("build"), str)
        or not value["build"]
        or not isinstance(value.get("build_source"), str)
        or (value.get("source_build") is not None and not isinstance(value["source_build"], str))
        or (value.get("python_version") is not None and not isinstance(value["python_version"], str))
        or value.get("filesystem_identity") not in {"descriptor_relative_nofollow", "path_checked_only"}
        or not isinstance(value.get("runtime_root"), str)
        or not Path(value["runtime_root"]).is_absolute()
        or not isinstance(value.get("executable"), str)
        or not Path(value["executable"]).is_absolute()
        or not isinstance(value.get("controller_command"), str)
        or not isinstance(value.get("controller_prefix"), list)
        or any(not isinstance(item, str) for item in value["controller_prefix"])
        or len(value["controller_prefix"]) != 4
        or value["controller_prefix"][0] != value["executable"]
        or value["controller_prefix"][3] != value["runtime_root"]
    ):
        return False
    parsed = parse_controller_hook_command(value["controller_command"])
    return parsed == (Path(value["runtime_root"]), Path(value["executable"]))


def _valid_runtime_reference(value: Any) -> bool:
    return (
        isinstance(value, dict)
        and set(value) == {"status", "identity"}
        and (
            value == {"status": "legacy_unpinned", "identity": None}
            or (value.get("status") == "verified" and _valid_runtime_identity(value.get("identity")))
        )
    )


def _read_runtime_binding_file(root: Path, relative: str) -> tuple[bytes, str, int]:
    return _read_protected_file_details(root, relative)


def _stop_hook_commands(raw: bytes) -> list[tuple[list[int], str]]:
    try:
        document = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise CwError("CW Stop hook metadata is invalid JSON", ErrorCode.INTEGRITY_ERROR) from exc
    hooks = document.get("hooks") if isinstance(document, dict) else None
    stop_groups = hooks.get("Stop") if isinstance(hooks, dict) else None
    if not isinstance(stop_groups, list):
        raise CwError("CW Stop hook metadata has no valid Stop group", ErrorCode.INTEGRITY_ERROR)
    matches: list[tuple[list[int], str]] = []
    for group_index, group in enumerate(stop_groups):
        entries = group.get("hooks") if isinstance(group, dict) else None
        if not isinstance(entries, list):
            continue
        for hook_index, hook in enumerate(entries):
            if not isinstance(hook, dict) or hook.get("type") != "command":
                continue
            command = hook.get("command")
            if command == "cw review --hook" or parse_controller_hook_command(command or "") is not None:
                if not isinstance(command, str):
                    raise CwError("CW Stop hook command is invalid", ErrorCode.INTEGRITY_ERROR)
                matches.append(([group_index, hook_index], command))
    if len(matches) != 1:
        raise CwError("CW Stop hook must contain exactly one recognized controller command", ErrorCode.INTEGRITY_ERROR)
    return matches


def _replace_stop_hook_command(raw: bytes, old: str, new: str) -> bytes:
    old_literals = list(dict.fromkeys((
        json.dumps(old, ensure_ascii=False).encode("utf-8"),
        json.dumps(old, ensure_ascii=True).encode("utf-8"),
    )))
    matches = [(literal, raw.count(literal)) for literal in old_literals]
    matches = [(literal, count) for literal, count in matches if count]
    if len(matches) != 1 or matches[0][1] != 1:
        raise CwError("CW Stop hook command cannot be replaced without ambiguity", ErrorCode.INTEGRITY_ERROR)
    old_literal = matches[0][0]
    ensure_ascii = b"\\u" in old_literal
    new_literal = json.dumps(new, ensure_ascii=ensure_ascii).encode("utf-8")
    result = raw.replace(old_literal, new_literal, 1)
    try:
        json.loads(result.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise CwError("CW Stop hook replacement produced invalid JSON", ErrorCode.INTEGRITY_ERROR) from exc
    return result


def _phase_gate_prefix(raw: bytes) -> tuple[list[str], tuple[int, int]]:
    try:
        source = raw.decode("utf-8")
        tree = ast.parse(source)
    except (UnicodeError, SyntaxError) as exc:
        raise CwError("CW phase hook metadata is invalid Python", ErrorCode.INTEGRITY_ERROR) from exc
    nodes: list[ast.AnnAssign | ast.Assign] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == "CONTROLLER_COMMAND" or isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "CONTROLLER_COMMAND" for target in node.targets
        ):
            nodes.append(node)
    if len(nodes) != 1 or nodes[0].value is None:
        raise CwError("CW phase hook must contain exactly one controller binding", ErrorCode.INTEGRITY_ERROR)
    node = nodes[0]
    value = ast.literal_eval(node.value)
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise CwError("CW phase hook controller binding is invalid", ErrorCode.INTEGRITY_ERROR)
    lines = raw.splitlines(keepends=True)
    start = sum(len(item) for item in lines[: node.value.lineno - 1]) + node.value.col_offset
    end = sum(len(item) for item in lines[: node.value.end_lineno - 1]) + node.value.end_col_offset
    return value, (start, end)


def _replace_phase_gate_prefix(raw: bytes, prefix: list[str]) -> bytes:
    _, (start, end) = _phase_gate_prefix(raw)
    replacement = json.dumps(prefix, ensure_ascii=False).encode("utf-8")
    result = raw[:start] + replacement + raw[end:]
    parsed, _ = _phase_gate_prefix(result)
    if parsed != prefix:
        raise CwError("CW phase hook controller replacement did not verify", ErrorCode.INTEGRITY_ERROR)
    return result


def _runtime_from_prefix(
    prefix: list[str], known_identity: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if not prefix:
        return None
    if (
        len(prefix) != 4
        or prefix[1] != "-c"
        or not Path(prefix[0]).is_absolute()
        or not Path(prefix[3]).is_absolute()
    ):
        raise CwError("CW phase hook controller prefix is not a supported CW runtime", ErrorCode.INTEGRITY_ERROR)
    parsed = parse_controller_hook_command(
        shlex.join([*prefix, "review", "--hook"]) if os.name != "nt" else subprocess.list2cmdline([*prefix, "review", "--hook"])
    )
    if parsed is None:
        raise CwError("CW phase hook controller prefix is not canonical", ErrorCode.INTEGRITY_ERROR)
    try:
        if known_identity is not None and parsed == (
            Path(known_identity["runtime_root"]), Path(known_identity["executable"]),
        ):
            return known_identity
        return runtime_identity(parsed[0], parsed[1])
    except RuntimeError as exc:
        raise CwError("CW phase hook runtime provenance or integrity is unavailable", ErrorCode.INTEGRITY_ERROR) from exc


def _identify_current_runtime(hook_command: str, phase_prefix: list[str], target: dict[str, Any]) -> dict[str, Any]:
    if hook_command == "cw review --hook":
        if phase_prefix:
            raise CwError("CW hook files disagree about the current controller runtime", ErrorCode.INTEGRITY_ERROR)
        return {"status": "legacy_unpinned", "identity": None}
    parsed = parse_controller_hook_command(hook_command)
    if parsed is None:
        raise CwError("Existing CW Stop hook is not a canonical controller command", ErrorCode.INTEGRITY_ERROR)
    if not phase_prefix:
        raise CwError("CW hook files disagree about the current controller runtime", ErrorCode.INTEGRITY_ERROR)
    try:
        current = (
            target
            if parsed == (Path(target["runtime_root"]), Path(target["executable"]))
            else runtime_identity(parsed[0], parsed[1])
        )
    except RuntimeError as exc:
        raise CwError("Existing CW Stop hook runtime identity cannot be verified", ErrorCode.INTEGRITY_ERROR) from exc
    phase_runtime = _runtime_from_prefix(phase_prefix, current)
    if phase_runtime is None or not controller_runtime_identities_match(current, phase_runtime):
        raise CwError("CW hook files disagree about the current controller runtime", ErrorCode.INTEGRITY_ERROR)
    return {"status": "verified", "identity": current}


def _unified_diff(path: str, before: bytes, after: bytes) -> str:
    try:
        before_text = before.decode("utf-8").splitlines(keepends=True)
        after_text = after.decode("utf-8").splitlines(keepends=True)
    except UnicodeError as exc:
        raise CwError("Runtime binding diff is not valid UTF-8", ErrorCode.INTEGRITY_ERROR) from exc
    return "".join(difflib.unified_diff(before_text, after_text, fromfile=f"a/{path}", tofile=f"b/{path}"))


def _read_protected_file(root: Path, relative: str) -> tuple[bytes, str]:
    content, digest, _ = _read_protected_file_details(root, relative)
    return content, digest


def _read_protected_file_details(root: Path, relative: str) -> tuple[bytes, str, int]:
    parts = relative.split("/")
    if not parts or any(part in {"", ".", ".."} for part in parts) or "\\" in relative:
        raise CwError("Protected metadata path is invalid", ErrorCode.INTEGRITY_ERROR, details=relative)
    directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    file_flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    descriptors: list[int] = []
    path = root.joinpath(*parts)
    try:
        canonical_root = root.resolve(strict=True)
        if canonical_root != root or root.is_symlink():
            raise CwError("Protected metadata root is not canonical", ErrorCode.INTEGRITY_ERROR)
        if os.open in os.supports_dir_fd and hasattr(os, "O_NOFOLLOW") and hasattr(os, "O_DIRECTORY"):
            current = os.open(root, directory_flags)
            descriptors.append(current)
            for component in parts[:-1]:
                current = os.open(component, directory_flags, dir_fd=current)
                descriptors.append(current)
            descriptor = os.open(parts[-1], file_flags, dir_fd=current)
            descriptors.append(descriptor)
            before = os.fstat(descriptor)
            path_metadata = os.stat(parts[-1], dir_fd=current, follow_symlinks=False)
        else:
            current_path = root
            parent_identities: list[tuple[Path, tuple[int, int]]] = []
            for component in parts[:-1]:
                current_path = current_path / component
                parent = current_path.stat(follow_symlinks=False)
                if not stat.S_ISDIR(parent.st_mode):
                    raise CwError("Protected metadata contains an unsafe parent path", ErrorCode.INTEGRITY_ERROR, details=relative)
                parent_identities.append((current_path, (parent.st_dev, parent.st_ino)))
            path_metadata = path.stat(follow_symlinks=False)
            descriptor = os.open(path, file_flags)
            descriptors.append(descriptor)
            before = os.fstat(descriptor)
            if any(
                (current.stat(follow_symlinks=False).st_dev, current.stat(follow_symlinks=False).st_ino) != identity
                for current, identity in parent_identities
            ):
                raise CwError("Protected metadata parent changed during inspection", ErrorCode.OPERATION_CONFLICT, details=relative)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_nlink != 1
            or before.st_size > 4 * 1024 * 1024
            or not stat.S_ISREG(path_metadata.st_mode)
            or path_metadata.st_nlink != 1
            or (path_metadata.st_dev, path_metadata.st_ino) != (before.st_dev, before.st_ino)
        ):
            raise CwError("Protected metadata is not a bounded, singly linked regular file", ErrorCode.INTEGRITY_ERROR, details=relative)
        content = bytearray()
        while chunk := os.read(descriptor, min(65_536, 4 * 1024 * 1024 - len(content) + 1)):
            content.extend(chunk)
            if len(content) > 4 * 1024 * 1024:
                raise CwError("Protected metadata exceeds its size limit", ErrorCode.INTEGRITY_ERROR, details=relative)
        after = os.fstat(descriptor)
        if (after.st_dev, after.st_ino, after.st_size) != (before.st_dev, before.st_ino, before.st_size) or len(content) != before.st_size:
            raise CwError("Protected metadata changed during inspection", ErrorCode.OPERATION_CONFLICT, details=relative)
        return bytes(content), sha256_bytes(content), stat.S_IMODE(before.st_mode)
    except CwError:
        raise
    except OSError as exc:
        raise CwError("Protected metadata cannot be inspected safely", ErrorCode.INTEGRITY_ERROR, details=relative) from exc
    finally:
        for descriptor in reversed(descriptors):
            try:
                os.close(descriptor)
            except OSError:
                pass


def _metadata_entries(root: Path) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    from .initialize import managed_codex_assets

    workflow = load_workflow(root)
    state = load_state(root)
    validate_state(root, state, workflow)
    if workflow.id != workflow.repository:
        raise CwError("Protected workflow identity does not match the repository", ErrorCode.WORKFLOW_PROJECT_MISMATCH)
    if workflow.status != "APPROVED" or state.get("current_phase") is None:
        raise CwError("Protected metadata reconciliation requires an approved active workflow", ErrorCode.INVALID_STATE)
    revision_id, revision_sha = active_revision(root, state, workflow)
    if state.get("active_plan_revision") is None:
        raise CwError("Protected workflow has no explicit governed plan revision", ErrorCode.PLAN_REVISION_INVALID)
    from .audit import audit_history

    history_audit = audit_history(root, workflow, state)
    from .artifact_adoption import _project_identity

    project = _project_identity(root, workflow)
    generated = managed_codex_assets()
    entries: list[dict[str, Any]] = []
    for relative in PROTECTED_PATHS[:-1]:
        content, actual_sha = _read_protected_file(root, relative)
        expected = generated[relative]
        expected_sha = sha256_bytes(expected)
        if content != expected:
            raise CwError(
                "Protected metadata does not match the current trusted Core generator",
                ErrorCode.INTEGRITY_ERROR,
                "Preserve the file and recover it from a verified backup or trusted Core source before proposing reconciliation.",
                details=f"{relative}: expected {expected_sha}, observed {actual_sha}",
            )
        entries.append({
            "path": relative,
            "classification": "current_core_generator_equivalent",
            "historical_writer": "not_attested",
            "generator_version": __version__,
            "expected_sha256": expected_sha,
            "observed_sha256": actual_sha,
        })

    plan_relative = PROTECTED_PATHS[-1]
    _, plan_sha = _read_protected_file(root, plan_relative)
    if workflow_hash(root / plan_relative) != state.get("workflow_sha256"):
        raise CwError("Protected workflow bytes do not match the state binding", ErrorCode.OPERATION_CONFLICT)

    # A supported recovery backup is useful corroboration, but the active
    # workflow is trusted only because Core validates its explicit revision,
    # identity, and complete current history above.
    matching_backups: list[str] = []
    for event in state.get("history", []):
        if not isinstance(event, dict) or event.get("action") not in {
            "reopened", "rebaseline_recovery_applied", "session_disposition_applied",
        }:
            continue
        reference = event.get("backup")
        if not isinstance(reference, str) or not re.fullmatch(r"\.cw/backups/[A-Za-z0-9._-]+", reference):
            continue
        backup = root / reference
        plan = backup / "phases.yaml"
        if backup.is_symlink() or not backup.is_dir() or plan.is_symlink() or not plan.is_file():
            continue
        if sha256_file(plan) == plan_sha:
            matching_backups.append(reference)
    entries.append({
        "path": plan_relative,
        "classification": "active_governed_workflow",
        "historical_writer": "governed_revision_and_audited_backup",
        "plan_revision_id": revision_id,
        "plan_revision_sha256": revision_sha,
        "observed_sha256": plan_sha,
        "matching_governed_backups": sorted(set(matching_backups)),
        "history_events_verified": history_audit.get("events", 0),
        "plan_revisions_verified": history_audit.get("plan_revisions", 1),
    })
    return entries, {
        "project_id": project["project_id"],
        "repository_root_fingerprint": project["repository_root_fingerprint"],
        "workflow_id": workflow.id,
        "workflow_sha256": plan_sha,
        "phase": state.get("current_phase"),
        "state_sha256": sha256_file(root / ".cw/state.json"),
        "plan_revision_id": revision_id,
        "plan_revision_sha256": revision_sha,
    }


def _runtime_project_root_identity(root: Path) -> dict[str, int]:
    try:
        canonical = root.resolve(strict=True)
        metadata = root.stat(follow_symlinks=False)
    except (OSError, RuntimeError) as exc:
        raise CwError("Runtime binding project root cannot be identified safely", ErrorCode.INTEGRITY_ERROR) from exc
    if (
        not root.is_absolute()
        or canonical != root
        or root.is_symlink()
        or not stat.S_ISDIR(metadata.st_mode)
        or metadata.st_ino <= 0
    ):
        raise CwError("Runtime binding project root is not a stable directory", ErrorCode.INTEGRITY_ERROR)
    return {"device": int(metadata.st_dev), "inode": int(metadata.st_ino)}


def _valid_runtime_project_root_identity(value: Any) -> bool:
    return (
        isinstance(value, dict)
        and set(value) == {"device", "inode"}
        and all(
            not isinstance(value.get(key), bool)
            and isinstance(value.get(key), int)
            and value[key] >= 0
            for key in ("device", "inode")
        )
        and value["inode"] > 0
    )


def _runtime_binding_dirfd_available() -> bool:
    # `os.replace` exposes the same descriptor-relative primitive as
    # `os.rename` on supported POSIX runtimes, although CPython records only
    # `rename` in `supports_dir_fd`. The writer requires both no-follow opens
    # and no-follow hard-link creation before any proposal or transaction is
    # allowed to persist.
    return (
        all(hasattr(os, name) for name in ("O_NOFOLLOW", "O_DIRECTORY"))
        and all(
            function in os.supports_dir_fd
            for function in (os.open, os.mkdir, os.stat, os.link, os.unlink, os.rename)
        )
        and os.link in getattr(os, "supports_follow_symlinks", set())
    )


def _require_runtime_project_root_identity(root: Path, expected: dict[str, int]) -> None:
    if not _valid_runtime_project_root_identity(expected) or _runtime_project_root_identity(root) != expected:
        raise CwError(
            "Runtime binding project root was replaced during the operation",
            ErrorCode.TRANSACTION_RECOVERY_REQUIRED,
        )


def _make_proposal(root: Path, reason: str, *, created_at: str | None = None) -> dict[str, Any]:
    if not isinstance(reason, str) or not reason.strip() or len(reason.encode("utf-8")) > 4096:
        raise CwError("Protected metadata reconciliation requires a bounded reason", ErrorCode.USAGE_ERROR, exit_code=2)
    entries, identity = _metadata_entries(root)
    body = {
        "schema_version": SCHEMA_VERSION,
        "kind": "protected_metadata_reconciliation_proposal",
        "project_id": identity["project_id"],
        "repository_root_fingerprint": identity["repository_root_fingerprint"],
        "workflow_id": identity["workflow_id"],
        "phase": identity["phase"],
        "workflow_sha256": identity["workflow_sha256"],
        "state_sha256": identity["state_sha256"],
        "plan_revision_id": identity["plan_revision_id"],
        "plan_revision_sha256": identity["plan_revision_sha256"],
        "core_version": __version__,
        "entries": entries,
        "effects": [
            "back up the exact CW metadata and six protected .codex files",
            "record the exact verified metadata hashes in CW history and a durable receipt",
            "preserve .codex bytes, current phase and status, existing history, readiness, gates, reviews, and Completion Contract decisions; append one reconciliation audit event",
            "grant no readiness, gate, acceptance, or completion result",
        ],
        "reason": reason.strip(),
        "created_at": created_at or utc_now(),
    }
    digest = _digest(body)
    return {**body, "proposal_id": "pmr-" + digest.removeprefix("sha256:"), "proposal_sha256": digest}


def _runtime_binding_snapshot(
    root: Path,
    reason: str,
    *,
    created_at: str | None = None,
) -> tuple[dict[str, Any], dict[str, bytes]]:
    if not isinstance(reason, str) or not reason.strip() or len(reason.encode("utf-8")) > 4096:
        raise CwError("Runtime binding requires a bounded reason", ErrorCode.USAGE_ERROR, exit_code=2)
    project_root_identity = _runtime_project_root_identity(root)
    workflow = load_workflow(root)
    state = load_state(root)
    _check_quiescent(root, workflow, state)
    project = _project_identity_readonly(root, workflow)
    revision_id, revision_sha = active_revision(root, state, workflow)
    try:
        target_runtime = runtime_identity()
        hook_command = controller_hook_command()
        target_prefix = controller_command_prefix()
    except RuntimeError as exc:
        raise CwError("The active CW runtime identity, provenance, or integrity cannot be verified", ErrorCode.INTEGRITY_ERROR) from exc

    before: dict[str, tuple[bytes, str, int]] = {
        relative: _read_runtime_binding_file(root, relative)
        for relative in RUNTIME_BINDING_PATHS
    }
    hook_matches = _stop_hook_commands(before[RUNTIME_BINDING_PATHS[0]][0])
    _, current_hook_command = hook_matches[0]
    current_phase_prefix, _ = _phase_gate_prefix(before[RUNTIME_BINDING_PATHS[1]][0])
    current_runtime = _identify_current_runtime(current_hook_command, current_phase_prefix, target_runtime)

    after_bytes = {
        RUNTIME_BINDING_PATHS[0]: _replace_stop_hook_command(
            before[RUNTIME_BINDING_PATHS[0]][0], current_hook_command, hook_command,
        ),
        RUNTIME_BINDING_PATHS[1]: _replace_phase_gate_prefix(
            before[RUNTIME_BINDING_PATHS[1]][0], target_prefix,
        ),
    }
    entries = []
    for relative in RUNTIME_BINDING_PATHS:
        old_bytes, old_sha, old_mode = before[relative]
        new_bytes = after_bytes[relative]
        entries.append({
            "path": relative,
            "before_sha256": old_sha,
            "after_sha256": sha256_bytes(new_bytes),
            "before_mode": old_mode,
            "after_mode": old_mode,
            "diff": _unified_diff(relative, old_bytes, new_bytes),
        })
    _require_runtime_project_root_identity(root, project_root_identity)
    body = {
        "schema_version": SCHEMA_VERSION,
        "kind": "cw_runtime_binding_proposal",
        "project_id": project["project_id"],
        "repository_root_fingerprint": project["repository_root_fingerprint"],
        "project_root_identity": project_root_identity,
        "workflow_id": workflow.id,
        "phase": state.get("current_phase"),
        "workflow_sha256": workflow_hash(root / ".codex/workflow/phases.yaml"),
        "state_sha256": sha256_file(root / ".cw/state.json"),
        "plan_revision_id": revision_id,
        "plan_revision_sha256": revision_sha,
        "current_runtime": current_runtime,
        "target_runtime": target_runtime,
        "entries": entries,
        "reason": reason.strip(),
        "created_at": created_at or utc_now(),
        "rollback_of": None,
    }
    digest = _digest(body)
    return {
        **body,
        "proposal_id": "rb-" + digest.removeprefix("sha256:"),
        "proposal_sha256": digest,
    }, after_bytes


def _make_runtime_binding_rollback_proposal(
    root: Path,
    receipt_id: str,
    reason: str,
    *,
    created_at: str | None = None,
) -> tuple[dict[str, Any], dict[str, bytes]]:
    if not isinstance(reason, str) or not reason.strip() or len(reason.encode("utf-8")) > 4096:
        raise CwError("Runtime rollback requires a bounded reason", ErrorCode.USAGE_ERROR, exit_code=2)
    project_root_identity = _runtime_project_root_identity(root)
    receipt = _validate_runtime_binding_receipt(root, receipt_id)
    if receipt.get("operation") != "bind":
        raise CwError("Runtime rollback requires an applied binding receipt", ErrorCode.INVALID_STATE)
    prior_runtime = receipt.get("current_runtime")
    if (
        isinstance(prior_runtime, dict)
        and prior_runtime.get("status") == "verified"
        and not _runtime_binding_target_matches(prior_runtime["identity"])
    ):
        raise CwError(
            "The previously bound runtime changed since the original binding; rollback cannot restore it as verified",
            ErrorCode.OPERATION_CONFLICT,
        )
    workflow = load_workflow(root)
    state = load_state(root)
    _check_quiescent(root, workflow, state)
    project = _project_identity_readonly(root, workflow)
    revision_id, revision_sha = active_revision(root, state, workflow)
    before: dict[str, tuple[bytes, str, int]] = {
        relative: _read_runtime_binding_file(root, relative)
        for relative in RUNTIME_BINDING_PATHS
    }
    target_bytes: dict[str, bytes] = {}
    entries = []
    for old_entry in receipt["entries"]:
        relative = old_entry["path"]
        old_bytes, old_sha, old_mode = before[relative]
        if old_sha != old_entry["after_sha256"]:
            raise CwError("Runtime binding no longer matches its applied receipt", ErrorCode.OPERATION_CONFLICT, details=relative)
        backup_relative = f"{receipt['backup']}/protected-codex/{relative.removeprefix('.codex/')}"
        backup_bytes, backup_sha, backup_mode = _read_protected_file_details(root, backup_relative)
        if backup_sha != old_entry["before_sha256"]:
            raise CwError("Runtime binding backup does not match the recorded original", ErrorCode.INTEGRITY_ERROR, details=relative)
        target_bytes[relative] = backup_bytes
        entries.append({
            "path": relative,
            "before_sha256": old_sha,
            "after_sha256": backup_sha,
            "before_mode": old_mode,
            "after_mode": backup_mode,
            "diff": _unified_diff(relative, old_bytes, backup_bytes),
        })
    _require_runtime_project_root_identity(root, project_root_identity)
    body = {
        "schema_version": SCHEMA_VERSION,
        "kind": "cw_runtime_binding_rollback_proposal",
        "project_id": project["project_id"],
        "repository_root_fingerprint": project["repository_root_fingerprint"],
        "project_root_identity": project_root_identity,
        "workflow_id": workflow.id,
        "phase": state.get("current_phase"),
        "workflow_sha256": workflow_hash(root / ".codex/workflow/phases.yaml"),
        "state_sha256": sha256_file(root / ".cw/state.json"),
        "plan_revision_id": revision_id,
        "plan_revision_sha256": revision_sha,
        "current_runtime": receipt["target_runtime"],
        "target_runtime": receipt["current_runtime"],
        "entries": entries,
        "reason": reason.strip(),
        "created_at": created_at or utc_now(),
        "rollback_of": receipt_id,
    }
    digest = _digest(body)
    return {
        **body,
        "proposal_id": "rbr-" + digest.removeprefix("sha256:"),
        "proposal_sha256": digest,
    }, target_bytes


def _validate_runtime_binding_proposal(root: Path, identifier: str) -> dict[str, Any]:
    payload = load_json(_runtime_binding_proposal_path(root, identifier))
    if (
        not isinstance(payload, dict)
        or set(payload) != _RUNTIME_PROPOSAL_FIELDS
        or payload.get("schema_version") != SCHEMA_VERSION
        or payload.get("kind") not in {
            "cw_runtime_binding_proposal", "cw_runtime_binding_rollback_proposal",
        }
        or payload.get("proposal_id") != identifier
        or payload.get("proposal_sha256") != _digest(payload, omit=("proposal_id", "proposal_sha256"))
        or payload.get("proposal_id") != f"{'rbr' if payload.get('kind') == 'cw_runtime_binding_rollback_proposal' else 'rb'}-{str(payload.get('proposal_sha256', '')).removeprefix('sha256:')}"
        or not isinstance(payload.get("project_id"), str)
        or not isinstance(payload.get("repository_root_fingerprint"), str)
        or HEX_ID.fullmatch(str(payload.get("repository_root_fingerprint"))) is None
        or not _valid_runtime_project_root_identity(payload.get("project_root_identity"))
        or not isinstance(payload.get("workflow_id"), str)
        or any(not isinstance(payload.get(key), str) or SHA256.fullmatch(payload[key]) is None for key in ("workflow_sha256", "state_sha256"))
        or (payload.get("plan_revision_id") is not None and not isinstance(payload.get("plan_revision_id"), str))
        or (payload.get("plan_revision_sha256") is not None and (not isinstance(payload.get("plan_revision_sha256"), str) or SHA256.fullmatch(payload["plan_revision_sha256"]) is None))
        or (
            payload.get("kind") == "cw_runtime_binding_proposal"
            and (not _valid_runtime_reference(payload.get("current_runtime")) or not _valid_runtime_identity(payload.get("target_runtime")))
        )
        or (
            payload.get("kind") == "cw_runtime_binding_rollback_proposal"
            and (not _valid_runtime_identity(payload.get("current_runtime")) or not _valid_runtime_reference(payload.get("target_runtime")))
        )
        or not isinstance(payload.get("entries"), list)
        or [item.get("path") for item in payload["entries"] if isinstance(item, dict)] != list(RUNTIME_BINDING_PATHS)
        or any(
            not isinstance(item, dict)
            or set(item) != {"path", "before_sha256", "after_sha256", "before_mode", "after_mode", "diff"}
            or any(not isinstance(item.get(key), str) or SHA256.fullmatch(item[key]) is None for key in ("before_sha256", "after_sha256"))
            or any(isinstance(item.get(key), bool) or not isinstance(item.get(key), int) or item[key] < 0 or item[key] > 0o777 for key in ("before_mode", "after_mode"))
            or not isinstance(item.get("diff"), str)
            for item in payload["entries"]
        )
        or not isinstance(payload.get("reason"), str)
        or not payload["reason"].strip()
        or not isinstance(payload.get("created_at"), str)
        or (payload.get("kind") == "cw_runtime_binding_proposal" and payload.get("rollback_of") is not None)
        or (payload.get("kind") == "cw_runtime_binding_rollback_proposal" and (not isinstance(payload.get("rollback_of"), str) or RUNTIME_BINDING_ID.fullmatch(payload["rollback_of"]) is None))
    ):
        raise CwError("Runtime binding proposal integrity failed", ErrorCode.INTEGRITY_ERROR)
    workflow = load_workflow(root)
    project = _project_identity_readonly(root, workflow)
    if (
        payload["project_id"] != project["project_id"]
        or payload["repository_root_fingerprint"] != project["repository_root_fingerprint"]
        or payload["project_root_identity"] != _runtime_project_root_identity(root)
        or payload["workflow_id"] != workflow.id
    ):
        raise CwError("Runtime binding proposal belongs to another project or workflow", ErrorCode.INTEGRITY_ERROR)
    return payload


def _backup_runtime_binding_files(root: Path, backup: str, entries: list[dict[str, Any]]) -> bool:
    if not isinstance(backup, str) or re.fullmatch(r"\.cw/backups/[A-Za-z0-9._-]+", backup) is None:
        return False
    backup_root = root / backup
    try:
        validate_tree(backup_root, "Runtime binding backup")
        for item in entries:
            relative = item.get("path")
            if relative not in RUNTIME_BINDING_PATHS:
                return False
            _, copied_sha, copied_mode = _read_protected_file_details(
                root,
                f"{backup}/protected-codex/{relative.removeprefix('.codex/')}",
            )
            if copied_sha != item.get("before_sha256"):
                return False
            if copied_mode != item.get("before_mode"):
                return False
    except (CwError, OSError):
        return False
    return True


def _validate_runtime_binding_receipt(root: Path, identifier: str) -> dict[str, Any]:
    path = _runtime_binding_receipt_path(root, identifier)
    receipt = load_json(path)
    if (
        not isinstance(receipt, dict)
        or set(receipt) != _RUNTIME_RECEIPT_FIELDS
        or receipt.get("schema_version") != SCHEMA_VERSION
        or receipt.get("kind") != "cw_runtime_binding_receipt"
        or receipt.get("proposal_id") != identifier
        or receipt.get("operation") not in {"bind", "rollback"}
        or receipt.get("receipt_sha256") != _digest(receipt, omit=("receipt_sha256",))
        or not isinstance(receipt.get("proposal_sha256"), str)
        or SHA256.fullmatch(receipt["proposal_sha256"]) is None
        or not isinstance(receipt.get("backup"), str)
        or receipt.get("backup_sha256") != _backup_digest(root, receipt["backup"])
        or receipt.get("backup_state_sha256") != receipt.get("state_sha256")
        or not isinstance(receipt.get("authorization"), dict)
        or not isinstance(receipt.get("entries"), list)
        or [item.get("path") for item in receipt["entries"] if isinstance(item, dict)] != list(RUNTIME_BINDING_PATHS)
        or any(
            not isinstance(item, dict)
            or set(item) != {"path", "before_sha256", "after_sha256", "before_mode", "after_mode"}
            or any(not isinstance(item.get(key), str) or SHA256.fullmatch(item[key]) is None for key in ("before_sha256", "after_sha256"))
            or any(isinstance(item.get(key), bool) or not isinstance(item.get(key), int) or item[key] < 0 or item[key] > 0o777 for key in ("before_mode", "after_mode"))
            for item in receipt["entries"]
        )
        or any(receipt.get(key) is not False for key in ("readiness_granted", "gate_created", "acceptance_granted", "completion_granted"))
        or not _backup_runtime_binding_files(root, receipt.get("backup", ""), receipt.get("entries", []))
    ):
        raise CwError("Runtime binding receipt integrity failed", ErrorCode.INTEGRITY_ERROR)
    proposal = _validate_runtime_binding_proposal(root, identifier)
    expected_operation = "rollback" if proposal["kind"] == "cw_runtime_binding_rollback_proposal" else "bind"
    expected_entries = [
        {key: item[key] for key in ("path", "before_sha256", "after_sha256", "before_mode", "after_mode")}
        for item in proposal["entries"]
    ]
    authorization = receipt["authorization"]
    if (
        receipt["operation"] != expected_operation
        or receipt["proposal_sha256"] != proposal["proposal_sha256"]
        or any(
            receipt.get(key) != proposal.get(key)
            for key in (
                "project_id", "repository_root_fingerprint", "project_root_identity", "workflow_id", "phase", "workflow_sha256",
                "state_sha256", "plan_revision_id", "plan_revision_sha256", "current_runtime", "target_runtime",
            )
        )
        or receipt["entries"] != expected_entries
        or set(authorization) != {
            "action", "resource_id", "operation_id", "actor_id", "actor_origin", "issued_at", "expires_at", "authorization_nonce",
        }
        or authorization.get("action") != (
            RUNTIME_BINDING_ROLLBACK_AUTHORIZATION if expected_operation == "rollback" else RUNTIME_BINDING_AUTHORIZATION
        )
        or authorization.get("resource_id") != proposal["proposal_sha256"]
        or authorization.get("operation_id") != identifier
        or not isinstance(authorization.get("actor_id"), str)
        or not authorization["actor_id"]
        or authorization.get("actor_origin") not in {"human_cli", "chatgpt_app", "codex_plugin"}
        or not isinstance(authorization.get("issued_at"), str)
        or not isinstance(authorization.get("expires_at"), str)
        or not isinstance(authorization.get("authorization_nonce"), str)
        or re.fullmatch(r"[0-9a-f]{32}", authorization["authorization_nonce"]) is None
    ):
        raise CwError("Runtime binding receipt does not match its exact proposal and authorization", ErrorCode.INTEGRITY_ERROR)
    return receipt


def prepare_runtime_binding(root: Path, reason: str) -> dict[str, Any]:
    proposal, _ = _runtime_binding_snapshot(root, reason)
    changed = any(item["before_sha256"] != item["after_sha256"] for item in proposal["entries"])
    return {
        **proposal,
        "status": "DRY_RUN" if changed else "ALREADY_BOUND",
        "changed": changed,
        "persisted": False,
        "approval_required": changed,
        "automatic_approval": False,
        "authority_effect": "controller_binding_only",
        "next_action": "Persist and inspect the exact runtime binding proposal before explicit authorization." if changed else "The project already points to this exact verified runtime.",
    }


def create_runtime_binding_proposal(root: Path, reason: str) -> dict[str, Any]:
    from .locking import operation_lock

    if not _runtime_binding_dirfd_available():
        raise CwError(
            "Persisted runtime-binding proposals require descriptor-relative no-follow operations; use --dry-run or a supported platform",
            ErrorCode.INTEGRITY_ERROR,
        )
    root_identity = _runtime_project_root_identity(root)
    expected_lock_identity = (
        (root_identity["device"], root_identity["inode"])
        if _runtime_binding_dirfd_available() else None
    )
    with operation_lock(root, "runtime-binding-propose", expected_root_identity=expected_lock_identity):
        _require_runtime_project_root_identity(root, root_identity)
        proposal, _ = _runtime_binding_snapshot(root, reason)
        _require_runtime_project_root_identity(root, root_identity)
        if not any(item["before_sha256"] != item["after_sha256"] for item in proposal["entries"]):
            return {**proposal, "status": "ALREADY_BOUND", "changed": False, "persisted": False, "approval_required": False, "automatic_approval": False}
        proposal_relative = f"{RUNTIME_BINDING_PROPOSALS}/{proposal['proposal_id']}.json"
        path = root / proposal_relative
        if path.exists() or path.is_symlink():
            _require_runtime_project_root_identity(root, root_identity)
            if _validate_runtime_binding_proposal(root, proposal["proposal_id"]) != proposal:
                raise CwError("Runtime binding proposal identity collision", ErrorCode.INTEGRITY_ERROR)
            _require_runtime_project_root_identity(root, root_identity)
        else:
            _atomic_protected_metadata_json_new(root, root_identity, proposal_relative, proposal)
            if _validate_runtime_binding_proposal(root, proposal["proposal_id"]) != proposal:
                raise CwError("Persisted runtime binding proposal is not reachable at its protected path", ErrorCode.INTEGRITY_ERROR)
            _require_runtime_project_root_identity(root, root_identity)
        return {
            **proposal,
            "status": "PENDING",
            "changed": True,
            "persisted": True,
            "approval_required": True,
            "automatic_approval": False,
            "proposal_reference": path.relative_to(root).as_posix(),
            "authority_effect": "controller_binding_only",
        }


def create_runtime_binding_rollback_proposal(
    root: Path,
    receipt_id: str,
    reason: str,
) -> dict[str, Any]:
    from .locking import operation_lock

    if not _runtime_binding_dirfd_available():
        raise CwError(
            "Persisted runtime-binding rollback proposals require descriptor-relative no-follow operations; use --dry-run or a supported platform",
            ErrorCode.INTEGRITY_ERROR,
        )
    root_identity = _runtime_project_root_identity(root)
    expected_lock_identity = (
        (root_identity["device"], root_identity["inode"])
        if _runtime_binding_dirfd_available() else None
    )
    with operation_lock(root, "runtime-binding-rollback-propose", expected_root_identity=expected_lock_identity):
        _require_runtime_project_root_identity(root, root_identity)
        proposal, _ = _make_runtime_binding_rollback_proposal(root, receipt_id, reason)
        _require_runtime_project_root_identity(root, root_identity)
        proposal_relative = f"{RUNTIME_BINDING_PROPOSALS}/{proposal['proposal_id']}.json"
        path = root / proposal_relative
        if path.exists() or path.is_symlink():
            _require_runtime_project_root_identity(root, root_identity)
            if _validate_runtime_binding_proposal(root, proposal["proposal_id"]) != proposal:
                raise CwError("Runtime rollback proposal identity collision", ErrorCode.INTEGRITY_ERROR)
            _require_runtime_project_root_identity(root, root_identity)
        else:
            _atomic_protected_metadata_json_new(root, root_identity, proposal_relative, proposal)
            if _validate_runtime_binding_proposal(root, proposal["proposal_id"]) != proposal:
                raise CwError("Persisted runtime rollback proposal is not reachable at its protected path", ErrorCode.INTEGRITY_ERROR)
            _require_runtime_project_root_identity(root, root_identity)
        return {
            **proposal,
            "status": "PENDING",
            "changed": True,
            "persisted": True,
            "approval_required": True,
            "automatic_approval": False,
            "proposal_reference": path.relative_to(root).as_posix(),
            "authority_effect": "controller_binding_only",
        }


def prepare_runtime_binding_rollback(root: Path, receipt_id: str, reason: str) -> dict[str, Any]:
    proposal, _ = _make_runtime_binding_rollback_proposal(root, receipt_id, reason)
    return {
        **proposal,
        "status": "DRY_RUN",
        "changed": True,
        "persisted": False,
        "approval_required": True,
        "automatic_approval": False,
        "authority_effect": "controller_binding_only",
    }


def show_runtime_binding_proposal(root: Path, identifier: str) -> dict[str, Any]:
    proposal = _validate_runtime_binding_proposal(root, identifier)
    receipt_path = _runtime_binding_receipt_path(root, identifier)
    if receipt_path.is_file() and not receipt_path.is_symlink():
        receipt = _validate_runtime_binding_receipt(root, identifier)
        current_matches = all(
            _read_runtime_binding_file(root, item["path"])[1] == item["after_sha256"]
            for item in receipt["entries"]
        )
        return {
            **proposal,
            "status": "APPLIED" if current_matches else "APPLIED_BUT_MODIFIED",
            "receipt": receipt_path.relative_to(root).as_posix(),
            "receipt_sha256": receipt["receipt_sha256"],
            "approval_required": False,
            "automatic_approval": False,
            "gate_created": False,
            "readiness_granted": False,
        }
    try:
        if proposal["kind"] == "cw_runtime_binding_proposal":
            current, _ = _runtime_binding_snapshot(root, proposal["reason"], created_at=proposal["created_at"])
        else:
            current, _ = _make_runtime_binding_rollback_proposal(
                root, str(proposal["rollback_of"]), proposal["reason"], created_at=proposal["created_at"],
            )
        status = "PENDING" if current == proposal else "STALE"
        stale_reasons = [] if status == "PENDING" else ["runtime, protected files, workflow, state, or plan revision changed"]
    except CwError as exc:
        status = "STALE"
        stale_reasons = [exc.message]
    return {
        **proposal,
        "status": status,
        "stale_reasons": stale_reasons,
        "approval_required": status == "PENDING",
        "automatic_approval": False,
        "authority_effect": "controller_binding_only",
    }


def _runtime_binding_open_root(root: Path, expected_identity: dict[str, int]) -> int:
    if not all(hasattr(os, name) for name in ("O_NOFOLLOW", "O_DIRECTORY")) or os.open not in os.supports_dir_fd:
        raise CwError("Project root identity cannot be pinned with no-follow handles", ErrorCode.INTEGRITY_ERROR)
    try:
        descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        opened = os.fstat(descriptor)
        current = root.stat(follow_symlinks=False)
        canonical = root.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise CwError("Project root cannot be opened safely for runtime binding", ErrorCode.INTEGRITY_ERROR) from exc
    if (
        (opened.st_dev, opened.st_ino) != (expected_identity.get("device"), expected_identity.get("inode"))
        or (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino)
        or not stat.S_ISDIR(opened.st_mode)
        or canonical != root
    ):
        os.close(descriptor)
        raise CwError("Runtime binding project root was replaced during the operation", ErrorCode.OPERATION_CONFLICT)
    return descriptor


def _runtime_binding_backup_metadata(root: Path, expected_identity: dict[str, int]) -> Path:
    from .initialize import backup_metadata

    root_fd = _runtime_binding_open_root(root, expected_identity)
    backup_parent_fd: int | None = None
    backup_fd: int | None = None
    try:
        descriptor_root = _runtime_binding_descriptor_path(root_fd)
        backup_parent_fd, backup_name = _runtime_binding_parent_fd(
            root_fd, ".cw/backups", create_parents=True,
        )
        directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        try:
            backup_fd = os.open(backup_name, directory_flags, dir_fd=backup_parent_fd)
        except FileNotFoundError:
            try:
                os.mkdir(backup_name, 0o700, dir_fd=backup_parent_fd)
            except FileExistsError:
                pass
            os.fsync(backup_parent_fd)
            backup_fd = os.open(backup_name, directory_flags, dir_fd=backup_parent_fd)
        backup_opened = os.fstat(backup_fd)
        backup_entry = os.stat(backup_name, dir_fd=backup_parent_fd, follow_symlinks=False)
        if (
            not stat.S_ISDIR(backup_opened.st_mode)
            or not stat.S_ISDIR(backup_entry.st_mode)
            or (backup_entry.st_dev, backup_entry.st_ino) != (backup_opened.st_dev, backup_opened.st_ino)
        ):
            raise CwError("Runtime binding backup directory is not safely pinned", ErrorCode.INTEGRITY_ERROR)
        descriptor_backup = _runtime_binding_descriptor_path(backup_fd)
        backup_path = backup_metadata(descriptor_root, _destination_parent_fd=backup_fd)
        try:
            relative = backup_path.relative_to(descriptor_backup)
        except ValueError as exc:
            raise CwError("Runtime binding backup escaped its pinned destination directory", ErrorCode.INTEGRITY_ERROR) from exc
        current_backup_entry = os.stat(backup_name, dir_fd=backup_parent_fd, follow_symlinks=False)
        current_backup_fd = os.fstat(backup_fd)
        current_cw_entry = os.stat(".cw", dir_fd=root_fd, follow_symlinks=False)
        pinned_cw = os.fstat(backup_parent_fd)
        if (
            not stat.S_ISDIR(current_backup_entry.st_mode)
            or (current_backup_entry.st_dev, current_backup_entry.st_ino) != (current_backup_fd.st_dev, current_backup_fd.st_ino)
            or not stat.S_ISDIR(current_cw_entry.st_mode)
            or (current_cw_entry.st_dev, current_cw_entry.st_ino) != (pinned_cw.st_dev, pinned_cw.st_ino)
        ):
            raise CwError("Runtime binding backup directory changed during the operation", ErrorCode.OPERATION_CONFLICT)
        _require_runtime_project_root_identity(root, expected_identity)
        return root / ".cw" / "backups" / relative
    except CwError:
        raise
    except OSError as exc:
        raise CwError("Runtime binding backup directory could not be pinned safely", ErrorCode.INTEGRITY_ERROR) from exc
    finally:
        if backup_fd is not None:
            os.close(backup_fd)
        if backup_parent_fd is not None:
            os.close(backup_parent_fd)
        os.close(root_fd)


def _runtime_binding_descriptor_path(descriptor: int) -> Path:
    try:
        pinned = os.fstat(descriptor)
    except OSError as exc:
        raise CwError("Runtime binding directory descriptor is unavailable", ErrorCode.INTEGRITY_ERROR) from exc
    if not stat.S_ISDIR(pinned.st_mode):
        raise CwError("Runtime binding directory descriptor is not a directory", ErrorCode.INTEGRITY_ERROR)
    descriptor_path = next(
        (
            candidate for prefix in ("/dev/fd", "/proc/self/fd")
            if (candidate := Path(prefix) / str(descriptor)).is_dir()
            and (metadata := candidate.stat()).st_dev == pinned.st_dev
            and metadata.st_ino == pinned.st_ino
        ),
        None,
    )
    if descriptor_path is None:
        raise CwError(
            "Runtime binding cannot address its pinned project directory on this platform",
            ErrorCode.INTEGRITY_ERROR,
        )
    return descriptor_path


def _runtime_binding_parent_fd(
    root_fd: int,
    relative: str,
    *,
    create_parents: bool,
) -> tuple[int, str]:
    parts = relative.split("/")
    if not parts or any(part in {"", ".", ".."} for part in parts):
        raise CwError("Runtime binding transaction path is invalid", ErrorCode.INTEGRITY_ERROR)
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent_fd = os.dup(root_fd)
    try:
        for component in parts[:-1]:
            try:
                child_fd = os.open(component, directory_flags, dir_fd=parent_fd)
            except FileNotFoundError:
                if not create_parents or os.mkdir not in os.supports_dir_fd:
                    raise
                os.mkdir(component, 0o700, dir_fd=parent_fd)
                os.fsync(parent_fd)
                child_fd = os.open(component, directory_flags, dir_fd=parent_fd)
            os.close(parent_fd)
            parent_fd = child_fd
        return parent_fd, parts[-1]
    except OSError as exc:
        os.close(parent_fd)
        raise CwError("Runtime binding transaction directory changed or is unsafe", ErrorCode.INTEGRITY_ERROR) from exc


def _runtime_binding_parent_attachment_snapshot(root_fd: int, relative: str) -> tuple[tuple[tuple[int, ...], ...], tuple[int, int]]:
    """Record the directory chain and mutation clocks that attach a parent to the pinned root.

    The final directory's own timestamps are omitted because creating the
    requested leaf changes them. Its identity is retained; timestamps of its
    ancestors detect a parent directory that was detached and then restored.
    """
    parts = relative.split("/")
    if not parts or any(part in {"", ".", ".."} for part in parts):
        raise CwError("Runtime binding transaction path is invalid", ErrorCode.INTEGRITY_ERROR)
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent_fd = os.dup(root_fd)
    ancestors: list[tuple[int, ...]] = []
    try:
        for component in parts[:-1]:
            parent_stat = os.fstat(parent_fd)
            ancestors.append((
                parent_stat.st_dev,
                parent_stat.st_ino,
                getattr(parent_stat, "st_ctime_ns", int(parent_stat.st_ctime * 1_000_000_000)),
                getattr(parent_stat, "st_mtime_ns", int(parent_stat.st_mtime * 1_000_000_000)),
            ))
            child_fd = os.open(component, directory_flags, dir_fd=parent_fd)
            os.close(parent_fd)
            parent_fd = child_fd
        final_stat = os.fstat(parent_fd)
        if not stat.S_ISDIR(final_stat.st_mode):
            raise CwError("Runtime binding parent is not a directory", ErrorCode.INTEGRITY_ERROR)
        return tuple(ancestors), (final_stat.st_dev, final_stat.st_ino)
    except CwError:
        raise
    except OSError as exc:
        raise CwError("Runtime binding parent is not attached through safe directories", ErrorCode.INTEGRITY_ERROR) from exc
    finally:
        os.close(parent_fd)


def _require_runtime_binding_parent_attached(
    root_fd: int,
    relative: str,
    expected_parent_fd: int,
    expected_snapshot: tuple[tuple[tuple[int, ...], ...], tuple[int, int]],
) -> None:
    current = _runtime_binding_parent_attachment_snapshot(root_fd, relative)
    expected_descriptor = os.fstat(expected_parent_fd)
    if (
        current != expected_snapshot
        or (expected_descriptor.st_dev, expected_descriptor.st_ino) != expected_snapshot[1]
    ):
        raise CwError(
            "Runtime binding parent changed or was temporarily detached during persistence",
            ErrorCode.OPERATION_CONFLICT,
        )


def _atomic_protected_metadata_json_new(
    root: Path,
    expected_root_identity: dict[str, int],
    relative: str,
    payload: dict[str, Any],
) -> None:
    if not all(function in os.supports_dir_fd for function in (os.link, os.unlink, os.stat)):
        raise CwError("Atomic runtime binding receipts require descriptor-relative file operations", ErrorCode.INTEGRITY_ERROR)
    root_fd = _runtime_binding_open_root(root, expected_root_identity)
    parent_fd: int | None = None
    temporary_name: str | None = None
    file_fd: int | None = None
    linked_name = False
    target_identity: tuple[int, int] | None = None
    persisted = False
    try:
        # Create any missing parent directories first, then take the attachment
        # snapshot before opening the directory used for the atomic write.
        ensure_parent_fd, _ = _runtime_binding_parent_fd(root_fd, relative, create_parents=True)
        os.close(ensure_parent_fd)
        attachment = _runtime_binding_parent_attachment_snapshot(root_fd, relative)
        parent_fd, name = _runtime_binding_parent_fd(root_fd, relative, create_parents=False)
        _require_runtime_binding_parent_attached(root_fd, relative, parent_fd, attachment)
        content = (json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=False) + "\n").encode("utf-8")
        temporary_name = f".{name}.cw-{secrets.token_hex(16)}.tmp"
        file_fd = os.open(
            temporary_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_BINARY", 0),
            0o600,
            dir_fd=parent_fd,
        )
        offset = 0
        while offset < len(content):
            written = os.write(file_fd, content[offset:])
            if written <= 0:
                raise CwError("Runtime binding transaction made no write progress", ErrorCode.INTEGRITY_ERROR)
            offset += written
        os.fsync(file_fd)
        temporary_identity = os.fstat(file_fd)
        _require_runtime_binding_parent_attached(root_fd, relative, parent_fd, attachment)
        os.link(temporary_name, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd, follow_symlinks=False)
        linked_name = True
        target_identity = (temporary_identity.st_dev, temporary_identity.st_ino)
        observed_target = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        if (observed_target.st_dev, observed_target.st_ino) != (temporary_identity.st_dev, temporary_identity.st_ino):
            raise CwError("Runtime binding transaction entry changed during creation", ErrorCode.OPERATION_CONFLICT)
        _require_runtime_binding_parent_attached(root_fd, relative, parent_fd, attachment)
        os.unlink(temporary_name, dir_fd=parent_fd)
        temporary_name = None
        os.fsync(parent_fd)
        _require_runtime_binding_parent_attached(root_fd, relative, parent_fd, attachment)
        _require_runtime_project_root_identity(root, expected_root_identity)
        persisted = True
    except FileExistsError as exc:
        raise CwError("Runtime binding transaction or receipt already exists", ErrorCode.OPERATION_CONFLICT) from exc
    except OSError as exc:
        raise CwError("Runtime binding transaction or receipt could not be written safely", ErrorCode.INTEGRITY_ERROR) from exc
    finally:
        if temporary_name is not None and parent_fd is not None:
            try:
                os.unlink(temporary_name, dir_fd=parent_fd)
            except OSError:
                pass
        if not persisted and linked_name and target_identity is not None and parent_fd is not None:
            try:
                current = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                if (current.st_dev, current.st_ino) == target_identity:
                    os.unlink(name, dir_fd=parent_fd)
                    os.fsync(parent_fd)
            except OSError:
                pass
        if file_fd is not None:
            os.close(file_fd)
        if parent_fd is not None:
            os.close(parent_fd)
        os.close(root_fd)
    _require_runtime_project_root_identity(root, expected_root_identity)


def _unlink_protected_metadata_transaction(
    root: Path,
    expected_root_identity: dict[str, int],
    expected_transaction: dict[str, Any],
    *,
    expected_attachment: tuple[tuple[tuple[int, ...], ...], tuple[int, int]] | None = None,
    expected_file_identity: tuple[int, int] | None = None,
) -> None:
    if os.open not in os.supports_dir_fd or os.unlink not in os.supports_dir_fd or not all(
        hasattr(os, name) for name in ("O_NOFOLLOW", "O_DIRECTORY")
    ):
        raise CwError("Runtime binding transaction cannot be removed through no-follow handles", ErrorCode.INTEGRITY_ERROR)
    root_fd = _runtime_binding_open_root(root, expected_root_identity)
    parent_fd: int | None = None
    file_fd: int | None = None
    try:
        attachment = _runtime_binding_parent_attachment_snapshot(root_fd, TRANSACTION)
        if expected_attachment is not None and attachment != expected_attachment:
            raise CwError("Runtime binding transaction parent changed before cleanup", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
        attachment = expected_attachment or attachment
        parent_fd, name = _runtime_binding_parent_fd(root_fd, TRANSACTION, create_parents=False)
        _require_runtime_binding_parent_attached(root_fd, TRANSACTION, parent_fd, attachment)
        file_fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_BINARY", 0), dir_fd=parent_fd)
        opened = os.fstat(file_fd)
        if (
            not stat.S_ISREG(opened.st_mode)
            or opened.st_size > 16 * 1024 * 1024
            or (expected_file_identity is not None and (opened.st_dev, opened.st_ino) != expected_file_identity)
        ):
            raise CwError("Runtime binding transaction file is unsafe", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
        content = bytearray()
        while chunk := os.read(file_fd, 1024 * 1024):
            content.extend(chunk)
            if len(content) > 16 * 1024 * 1024:
                raise CwError("Runtime binding transaction file exceeds its limit", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
        current = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        try:
            actual_transaction = json.loads(content.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise CwError("Runtime binding transaction changed before cleanup", ErrorCode.TRANSACTION_RECOVERY_REQUIRED) from exc
        if (
            (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino)
            or not isinstance(actual_transaction, dict)
            or actual_transaction.get("transaction_sha256") != expected_transaction.get("transaction_sha256")
            or actual_transaction.get("transaction_sha256") != _digest(actual_transaction, omit=("transaction_sha256",))
        ):
            raise CwError("Runtime binding transaction changed before cleanup", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
        _require_runtime_binding_parent_attached(root_fd, TRANSACTION, parent_fd, attachment)
        os.unlink(name, dir_fd=parent_fd)
        os.fsync(parent_fd)
        _require_runtime_binding_parent_attached(root_fd, TRANSACTION, parent_fd, attachment)
    except CwError:
        raise
    except OSError as exc:
        raise CwError("Runtime binding transaction could not be removed safely", ErrorCode.TRANSACTION_RECOVERY_REQUIRED) from exc
    finally:
        if file_fd is not None:
            os.close(file_fd)
        if parent_fd is not None:
            os.close(parent_fd)
        os.close(root_fd)


def _runtime_binding_transaction_attachment(
    root: Path,
    expected_root_identity: dict[str, int],
    expected_transaction_sha256: str,
) -> tuple[tuple[tuple[tuple[int, ...], ...], tuple[int, int]], tuple[int, int]]:
    """Verify the transaction is reachable at its protected path and return its attachment identity."""
    root_fd = _runtime_binding_open_root(root, expected_root_identity)
    parent_fd: int | None = None
    file_fd: int | None = None
    try:
        parent_fd, name = _runtime_binding_parent_fd(root_fd, TRANSACTION, create_parents=False)
        attachment = _runtime_binding_parent_attachment_snapshot(root_fd, TRANSACTION)
        _require_runtime_binding_parent_attached(root_fd, TRANSACTION, parent_fd, attachment)
        file_fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_BINARY", 0), dir_fd=parent_fd)
        opened = os.fstat(file_fd)
        if not stat.S_ISREG(opened.st_mode) or opened.st_size > 16 * 1024 * 1024:
            raise CwError("Runtime binding transaction file is unsafe", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
        content = bytearray()
        while chunk := os.read(file_fd, 1024 * 1024):
            content.extend(chunk)
            if len(content) > 16 * 1024 * 1024:
                raise CwError("Runtime binding transaction file exceeds its limit", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
        current = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        try:
            transaction = json.loads(content.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise CwError("Runtime binding transaction changed during verification", ErrorCode.TRANSACTION_RECOVERY_REQUIRED) from exc
        if (
            (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino)
            or not isinstance(transaction, dict)
            or transaction.get("transaction_sha256") != expected_transaction_sha256
            or transaction.get("transaction_sha256") != _digest(transaction, omit=("transaction_sha256",))
        ):
            raise CwError("Runtime binding transaction changed during verification", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
        _require_runtime_binding_parent_attached(root_fd, TRANSACTION, parent_fd, attachment)
        return attachment, (opened.st_dev, opened.st_ino)
    except CwError:
        raise
    except OSError as exc:
        raise CwError("Runtime binding transaction cannot be verified through its protected path", ErrorCode.TRANSACTION_RECOVERY_REQUIRED) from exc
    finally:
        if file_fd is not None:
            os.close(file_fd)
        if parent_fd is not None:
            os.close(parent_fd)
        os.close(root_fd)


def _require_runtime_binding_transaction_attached(
    root: Path,
    expected_root_identity: dict[str, int],
    expected_attachment: tuple[tuple[tuple[int, ...], ...], tuple[int, int]],
    expected_file_identity: tuple[int, int],
    expected_transaction_sha256: str,
) -> None:
    attachment, file_identity = _runtime_binding_transaction_attachment(
        root, expected_root_identity, expected_transaction_sha256,
    )
    if attachment != expected_attachment or file_identity != expected_file_identity:
        raise CwError(
            "Runtime binding transaction was detached or replaced during the operation",
            ErrorCode.TRANSACTION_RECOVERY_REQUIRED,
        )


def _write_runtime_binding_file(
    root: Path,
    relative: str,
    expected_sha: str,
    content: bytes,
    mode: int,
    expected_root_identity: dict[str, int],
) -> None:
    if (
        os.open not in os.supports_dir_fd
        or os.rename not in os.supports_dir_fd
        or os.stat not in os.supports_dir_fd
        or not all(hasattr(os, name) for name in ("O_NOFOLLOW", "O_DIRECTORY"))
    ):
        raise CwError(
            "This platform cannot atomically replace protected controller metadata through no-follow directory handles",
            ErrorCode.INTEGRITY_ERROR,
        )
    if len(content) > 4 * 1024 * 1024:
        raise CwError("Protected controller file exceeds its runtime binding limit", ErrorCode.INTEGRITY_ERROR, details=relative)
    parts = relative.split("/")
    if not parts or any(part in {"", ".", ".."} for part in parts):
        raise CwError("Protected controller path is invalid", ErrorCode.INTEGRITY_ERROR, details=relative)
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    file_flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | os.O_NOFOLLOW
    descriptors: list[int] = []
    parent_fd: int | None = None
    temporary_name: str | None = None
    try:
        canonical_root = root.resolve(strict=True)
        if canonical_root != root or root.is_symlink():
            raise CwError("Protected controller root changed during runtime binding", ErrorCode.OPERATION_CONFLICT)
        parent_fd = os.open(root, directory_flags)
        descriptors.append(parent_fd)
        opened_root = os.fstat(parent_fd)
        if (opened_root.st_dev, opened_root.st_ino) != (
            expected_root_identity.get("device"), expected_root_identity.get("inode"),
        ):
            raise CwError("Runtime binding project root was replaced during the operation", ErrorCode.OPERATION_CONFLICT)
        for component in parts[:-1]:
            parent_fd = os.open(component, directory_flags, dir_fd=parent_fd)
            descriptors.append(parent_fd)
        name = parts[-1]
        before_path = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        if not stat.S_ISREG(before_path.st_mode) or before_path.st_nlink != 1 or before_path.st_size > 4 * 1024 * 1024:
            raise CwError("Protected controller file is unsafe", ErrorCode.INTEGRITY_ERROR, details=relative)
        original_fd = os.open(name, file_flags, dir_fd=parent_fd)
        descriptors.append(original_fd)
        opened = os.fstat(original_fd)
        if (opened.st_dev, opened.st_ino, opened.st_size) != (before_path.st_dev, before_path.st_ino, before_path.st_size):
            raise CwError("Protected controller file changed before runtime binding", ErrorCode.OPERATION_CONFLICT, details=relative)
        digest = hashlib.sha256()
        total = 0
        while chunk := os.read(original_fd, 1024 * 1024):
            total += len(chunk)
            if total > 4 * 1024 * 1024:
                raise CwError("Protected controller file exceeds its runtime binding limit", ErrorCode.INTEGRITY_ERROR, details=relative)
            digest.update(chunk)
        if f"sha256:{digest.hexdigest()}" != expected_sha or total != opened.st_size:
            raise CwError("Protected controller file changed before runtime binding", ErrorCode.OPERATION_CONFLICT, details=relative)
        current_path = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        if (current_path.st_dev, current_path.st_ino) != (opened.st_dev, opened.st_ino):
            raise CwError("Protected controller file was replaced before runtime binding", ErrorCode.OPERATION_CONFLICT, details=relative)

        temporary_name = f".{name}.cw-{secrets.token_hex(16)}.tmp"
        temporary_fd = os.open(
            temporary_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_BINARY", 0),
            mode,
            dir_fd=parent_fd,
        )
        descriptors.append(temporary_fd)
        offset = 0
        while offset < len(content):
            written = os.write(temporary_fd, content[offset:])
            if written <= 0:
                raise CwError("Protected controller replacement made no write progress", ErrorCode.INTEGRITY_ERROR)
            offset += written
        os.fchmod(temporary_fd, mode)
        os.fsync(temporary_fd)
        final_before_replace = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        if (final_before_replace.st_dev, final_before_replace.st_ino) != (opened.st_dev, opened.st_ino):
            raise CwError("Protected controller file was replaced during runtime binding", ErrorCode.OPERATION_CONFLICT, details=relative)
        os.replace(temporary_name, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        temporary_name = None
        os.fsync(parent_fd)
        verified_fd = os.open(name, file_flags, dir_fd=parent_fd)
        descriptors.append(verified_fd)
        verified = os.fstat(verified_fd)
        verify_digest = hashlib.sha256()
        verify_size = 0
        while chunk := os.read(verified_fd, 1024 * 1024):
            verify_size += len(chunk)
            verify_digest.update(chunk)
        final_path = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        if (
            not stat.S_ISREG(verified.st_mode)
            or verified.st_nlink != 1
            or (final_path.st_dev, final_path.st_ino) != (verified.st_dev, verified.st_ino)
            or verify_size != verified.st_size
            or f"sha256:{verify_digest.hexdigest()}" != sha256_bytes(content)
            or stat.S_IMODE(verified.st_mode) != mode
        ):
            raise CwError("Protected controller file replacement did not verify", ErrorCode.INTEGRITY_ERROR, details=relative)
        _require_runtime_project_root_identity(root, expected_root_identity)
    except CwError:
        raise
    except OSError as exc:
        raise CwError("Protected controller file could not be replaced safely", ErrorCode.INTEGRITY_ERROR, details=relative) from exc
    finally:
        if temporary_name is not None and parent_fd is not None:
            try:
                os.unlink(temporary_name, dir_fd=parent_fd)
            except OSError:
                pass
        for descriptor in reversed(descriptors):
            try:
                os.close(descriptor)
            except OSError:
                pass


def _rollback_runtime_binding_files(
    root: Path,
    backup: str,
    entries: list[dict[str, Any]],
    expected_root_identity: dict[str, int],
    transaction_guard: Callable[[], None] | None = None,
) -> None:
    """Restore only transaction-owned bytes, rejecting any intervening writer."""
    for item in entries:
        relative = item["path"]
        _, current_sha, current_mode = _read_runtime_binding_file(root, relative)
        if (current_sha, current_mode) == (item["before_sha256"], item["before_mode"]):
            continue
        if (current_sha, current_mode) != (item["after_sha256"], item["after_mode"]):
            raise CwError(
                "Runtime binding recovery found a protected file changed outside the transaction",
                ErrorCode.TRANSACTION_RECOVERY_REQUIRED,
                details=relative,
            )
        before_bytes, backup_sha, backup_mode = _read_protected_file_details(
            root,
            f"{backup}/protected-codex/{relative.removeprefix('.codex/')}",
        )
        if backup_sha != item["before_sha256"] or backup_mode != item["before_mode"]:
            raise CwError(
                "Runtime binding recovery backup does not match its transaction",
                ErrorCode.TRANSACTION_RECOVERY_REQUIRED,
                details=relative,
            )
        if transaction_guard is not None:
            transaction_guard()
        _write_runtime_binding_file(
            root, relative, item["after_sha256"], before_bytes, item["before_mode"], expected_root_identity,
        )
        if transaction_guard is not None:
            transaction_guard()


def _runtime_receipt_payload(
    proposal: dict[str, Any],
    authorization: dict[str, str],
    backup: str,
    backup_sha256: str,
    applied_at: str,
) -> dict[str, Any]:
    entries = [
        {key: item[key] for key in ("path", "before_sha256", "after_sha256", "before_mode", "after_mode")}
        for item in proposal["entries"]
    ]
    body = {
        "schema_version": SCHEMA_VERSION,
        "kind": "cw_runtime_binding_receipt",
        "operation": "rollback" if proposal["kind"] == "cw_runtime_binding_rollback_proposal" else "bind",
        "proposal_id": proposal["proposal_id"],
        "proposal_sha256": proposal["proposal_sha256"],
        "project_id": proposal["project_id"],
        "repository_root_fingerprint": proposal["repository_root_fingerprint"],
        "project_root_identity": proposal["project_root_identity"],
        "workflow_id": proposal["workflow_id"],
        "phase": proposal["phase"],
        "workflow_sha256": proposal["workflow_sha256"],
        "state_sha256": proposal["state_sha256"],
        "plan_revision_id": proposal["plan_revision_id"],
        "plan_revision_sha256": proposal["plan_revision_sha256"],
        "current_runtime": proposal["current_runtime"],
        "target_runtime": proposal["target_runtime"],
        "entries": entries,
        "backup": backup,
        "backup_sha256": backup_sha256,
        "backup_state_sha256": proposal["state_sha256"],
        "authorization": authorization,
        "applied_at": applied_at,
        "readiness_granted": False,
        "gate_created": False,
        "acceptance_granted": False,
        "completion_granted": False,
    }
    return {**body, "receipt_sha256": _digest(body)}


def _runtime_binding_target_matches(target_runtime: dict[str, Any]) -> bool:
    runtime_root = target_runtime.get("runtime_root")
    executable = target_runtime.get("executable")
    if not isinstance(runtime_root, str) or not isinstance(executable, str):
        return False
    try:
        return runtime_identity(Path(runtime_root), Path(executable)) == target_runtime
    except RuntimeError:
        return False


def _runtime_binding_applying_runtime(proposal: dict[str, Any]) -> dict[str, Any]:
    # A rollback runs under the just-applied target runtime while restoring a
    # prior controller that may have been unpinned and cannot be identified.
    return proposal["current_runtime"] if proposal["kind"] == "cw_runtime_binding_rollback_proposal" else proposal["target_runtime"]


def _runtime_binding_identities_match(proposal: dict[str, Any]) -> bool:
    identities = [_runtime_binding_applying_runtime(proposal)]
    if proposal["kind"] == "cw_runtime_binding_rollback_proposal":
        prior = proposal["target_runtime"]
        if prior["status"] == "verified":
            identities.append(prior["identity"])
    return all(_runtime_binding_target_matches(identity) for identity in identities)


def apply_runtime_binding(
    root: Path,
    identifier: str,
    proposal_sha256: str,
    authorization: OperationContext,
    *,
    failure_injector: FailureInjector | None = None,
) -> dict[str, Any]:
    from .locking import operation_lock

    proposal = _validate_runtime_binding_proposal(root, identifier)
    action = (
        RUNTIME_BINDING_ROLLBACK_AUTHORIZATION
        if proposal["kind"] == "cw_runtime_binding_rollback_proposal"
        else RUNTIME_BINDING_AUTHORIZATION
    )
    grant = validate_authorization(authorization.authorization, action=action, resource_id=proposal_sha256)
    if (
        proposal.get("proposal_sha256") != proposal_sha256
        or authorization.requested_capability != action
        or authorization.operation_id != identifier
        or grant.operation_id != identifier
        or authorization.actor != grant.actor
    ):
        raise CwError("Runtime binding authorization does not match the exact proposal", ErrorCode.AUTHORIZATION_REQUIRED)

    project_root_identity = proposal["project_root_identity"]
    if not _runtime_binding_dirfd_available():
        raise CwError(
            "Runtime binding apply is unavailable without descriptor-relative no-follow operations",
            ErrorCode.INTEGRITY_ERROR,
        )
    with operation_lock(
        root, "runtime-binding-apply",
        expected_root_identity=(project_root_identity["device"], project_root_identity["inode"]),
    ):
        grant = validate_authorization(authorization.authorization, action=action, resource_id=proposal_sha256)
        _require_runtime_project_root_identity(root, project_root_identity)
        transaction_path = root / TRANSACTION
        if transaction_path.exists() or transaction_path.is_symlink():
            raise CwError("A protected metadata transaction requires recovery", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
        receipt_path = _runtime_binding_receipt_path(root, identifier)
        if receipt_path.is_file() and not receipt_path.is_symlink():
            receipt = _validate_runtime_binding_receipt(root, identifier)
            if receipt["proposal_sha256"] != proposal_sha256:
                raise CwError("Runtime binding receipt conflicts with this proposal", ErrorCode.INTEGRITY_ERROR)
            current_matches = all(
                _read_runtime_binding_file(root, item["path"])[1] == item["after_sha256"]
                for item in receipt["entries"]
            )
            if not current_matches:
                raise CwError("Previously applied runtime binding was modified", ErrorCode.OPERATION_CONFLICT)
            return {
                "status": "APPLIED", "proposal_id": identifier, "proposal_sha256": proposal_sha256,
                "receipt": receipt_path.relative_to(root).as_posix(), "receipt_sha256": receipt["receipt_sha256"],
                "idempotent_replay": True, "gate_created": False, "readiness_granted": False,
                "acceptance_granted": False, "completion_granted": False,
            }

        if proposal["kind"] == "cw_runtime_binding_proposal":
            current, target_bytes = _runtime_binding_snapshot(root, proposal["reason"], created_at=proposal["created_at"])
        else:
            current, target_bytes = _make_runtime_binding_rollback_proposal(
                root, str(proposal["rollback_of"]), proposal["reason"], created_at=proposal["created_at"],
            )
        if current != proposal:
            raise CwError("Runtime binding proposal became stale", ErrorCode.OPERATION_CONFLICT)
        applying_runtime = _runtime_binding_applying_runtime(proposal)
        if applying_runtime.get("filesystem_identity") != "descriptor_relative_nofollow":
            raise CwError(
                "Runtime binding apply is unavailable without descriptor-relative no-follow runtime identity",
                ErrorCode.INTEGRITY_ERROR,
            )

        before_state_sha = sha256_file(root / ".cw/state.json")
        _require_runtime_project_root_identity(root, project_root_identity)
        backup_path = _runtime_binding_backup_metadata(root, project_root_identity)
        _require_runtime_project_root_identity(root, project_root_identity)
        backup = backup_path.relative_to(root).as_posix()
        if (
            before_state_sha != proposal["state_sha256"]
            or sha256_file(backup_path / "state.json") != before_state_sha
            or not _backup_runtime_binding_files(root, backup, proposal["entries"])
        ):
            raise CwError("Runtime binding backup does not match the exact proposal", ErrorCode.INTEGRITY_ERROR)
        applied_at = utc_now()
        receipt = _runtime_receipt_payload(
            proposal, grant.as_evidence(), backup, _backup_digest(root, backup), applied_at,
        )
        transaction = {
            "schema_version": SCHEMA_VERSION,
            "kind": "runtime_binding_transaction",
            "proposal_id": identifier,
            "proposal_sha256": proposal_sha256,
            "project_root_identity": project_root_identity,
            "workflow_sha256": proposal["workflow_sha256"],
            "state_sha256": before_state_sha,
            "backup": backup,
            "backup_sha256": receipt["backup_sha256"],
            "entries": [
                {
                    **{key: item[key] for key in ("path", "before_sha256", "after_sha256", "before_mode", "after_mode")},
                    "after_content_base64": base64.b64encode(target_bytes[item["path"]]).decode("ascii"),
                }
                for item in proposal["entries"]
            ],
            "receipt": receipt,
        }
        transaction["transaction_sha256"] = _digest(transaction)
        _atomic_protected_metadata_json_new(root, project_root_identity, TRANSACTION, transaction)
        transaction_attachment, transaction_file_identity = _runtime_binding_transaction_attachment(
            root, project_root_identity, transaction["transaction_sha256"],
        )
        if failure_injector:
            failure_injector("after_transaction")
        _require_runtime_project_root_identity(root, project_root_identity)
        _require_runtime_binding_transaction_attached(
            root, project_root_identity, transaction_attachment, transaction_file_identity,
            transaction["transaction_sha256"],
        )
        for item in transaction["entries"]:
            _require_runtime_project_root_identity(root, project_root_identity)
            _require_runtime_binding_transaction_attached(
                root, project_root_identity, transaction_attachment, transaction_file_identity,
                transaction["transaction_sha256"],
            )
            content = base64.b64decode(item["after_content_base64"], validate=True)
            _write_runtime_binding_file(
                root, item["path"], item["before_sha256"], content, item["after_mode"], project_root_identity,
            )
            if failure_injector:
                failure_injector(f"after_file:{item['path']}")
            _require_runtime_project_root_identity(root, project_root_identity)
            _require_runtime_binding_transaction_attached(
                root, project_root_identity, transaction_attachment, transaction_file_identity,
                transaction["transaction_sha256"],
            )
        if (
            not _runtime_binding_identities_match(proposal)
            or
            sha256_file(root / ".cw/state.json") != proposal["state_sha256"]
            or workflow_hash(root / ".codex/workflow/phases.yaml") != proposal["workflow_sha256"]
        ):
            raise CwError(
                "Runtime, workflow, or state changed during runtime binding; the protected transaction requires recovery",
                ErrorCode.TRANSACTION_RECOVERY_REQUIRED,
            )
        _require_runtime_binding_transaction_attached(
            root, project_root_identity, transaction_attachment, transaction_file_identity,
            transaction["transaction_sha256"],
        )
        receipt_relative = f"{RUNTIME_BINDING_RECEIPTS}/{identifier}.json"
        receipt_path = root / receipt_relative
        _atomic_protected_metadata_json_new(root, project_root_identity, receipt_relative, receipt)
        if _validate_runtime_binding_receipt(root, identifier) != receipt:
            raise CwError("Runtime binding receipt is not reachable at its protected path", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
        if failure_injector:
            failure_injector("after_receipt")
        _require_runtime_binding_transaction_attached(
            root, project_root_identity, transaction_attachment, transaction_file_identity,
            transaction["transaction_sha256"],
        )
        _unlink_protected_metadata_transaction(
            root, project_root_identity, transaction,
            expected_attachment=transaction_attachment, expected_file_identity=transaction_file_identity,
        )
        return {
            "status": "APPLIED", "proposal_id": identifier, "proposal_sha256": proposal_sha256,
            "receipt": receipt_path.relative_to(root).as_posix(), "receipt_sha256": receipt["receipt_sha256"],
            "backup": backup, "idempotent_replay": False, "gate_created": False,
            "readiness_granted": False, "acceptance_granted": False, "completion_granted": False,
        }


def _proposal_path(root: Path, identifier: str) -> Path:
    if not isinstance(identifier, str) or PROPOSAL_ID.fullmatch(identifier) is None:
        raise CwError("Protected metadata proposal identity is invalid", ErrorCode.USAGE_ERROR, exit_code=2)
    directory = safe_directory(root / PROPOSALS, PROPOSALS)
    return safe_file(directory / f"{identifier}.json", f"{PROPOSALS}/{identifier}.json", required=True)


def _validate_proposal(root: Path, identifier: str) -> dict[str, Any]:
    payload = load_json(_proposal_path(root, identifier))
    if (
        not isinstance(payload, dict)
        or set(payload) != _PROPOSAL_FIELDS
        or payload.get("schema_version") != SCHEMA_VERSION
        or payload.get("kind") != "protected_metadata_reconciliation_proposal"
        or payload.get("proposal_id") != identifier
        or payload.get("proposal_id") != "pmr-" + str(payload.get("proposal_sha256", "")).removeprefix("sha256:")
        or not isinstance(payload.get("proposal_sha256"), str)
        or SHA256.fullmatch(payload["proposal_sha256"]) is None
        or payload["proposal_sha256"] != _digest(payload, omit=("proposal_id", "proposal_sha256"))
        or not isinstance(payload.get("entries"), list)
        or [item.get("path") for item in payload["entries"] if isinstance(item, dict)] != list(PROTECTED_PATHS)
        or not isinstance(payload.get("repository_root_fingerprint"), str)
        or HEX_ID.fullmatch(payload["repository_root_fingerprint"]) is None
        or any(
            not isinstance(payload.get(key), str) or SHA256.fullmatch(payload[key]) is None
            for key in ("workflow_sha256", "state_sha256", "plan_revision_sha256")
        )
        or not isinstance(payload.get("plan_revision_id"), str)
        or re.fullmatch(r"pr-[0-9a-f]{64}", payload["plan_revision_id"]) is None
        or any(
            not isinstance(item, dict)
            or item.get("classification") != "current_core_generator_equivalent"
            or item.get("historical_writer") != "not_attested"
            or set(item) != {"path", "classification", "historical_writer", "generator_version", "expected_sha256", "observed_sha256"}
            or item.get("expected_sha256") != item.get("observed_sha256")
            or any(not isinstance(item.get(key), str) or SHA256.fullmatch(item[key]) is None for key in ("expected_sha256", "observed_sha256"))
            for item in payload["entries"][:-1]
        )
        or not isinstance(payload["entries"][-1], dict)
        or payload["entries"][-1].get("classification") != "active_governed_workflow"
        or set(payload["entries"][-1]) != {
            "path", "classification", "historical_writer", "plan_revision_id", "plan_revision_sha256", "observed_sha256",
            "matching_governed_backups", "history_events_verified", "plan_revisions_verified",
        }
        or payload["entries"][-1].get("historical_writer") != "governed_revision_and_audited_backup"
        or not isinstance(payload["entries"][-1].get("matching_governed_backups"), list)
        or any(
            not isinstance(value, str) or re.fullmatch(r"\.cw/backups/[A-Za-z0-9._-]+", value) is None
            for value in payload["entries"][-1]["matching_governed_backups"]
        )
        or any(
            isinstance(payload["entries"][-1].get(key), bool)
            or not isinstance(payload["entries"][-1].get(key), int)
            or payload["entries"][-1][key] < 0
            for key in ("history_events_verified", "plan_revisions_verified")
        )
        or any(
            not isinstance(payload["entries"][-1].get(key), str) or SHA256.fullmatch(payload["entries"][-1][key]) is None
            for key in ("plan_revision_sha256", "observed_sha256")
        )
        or not isinstance(payload.get("reason"), str)
        or not payload["reason"].strip()
    ):
        raise CwError("Protected metadata proposal integrity check failed", ErrorCode.INTEGRITY_ERROR)
    return payload


def _receipt_path(root: Path, identifier: str) -> Path:
    if PROPOSAL_ID.fullmatch(identifier) is None:
        raise CwError("Protected metadata receipt identity is invalid", ErrorCode.INTEGRITY_ERROR)
    directory = safe_directory(root / RECEIPTS, RECEIPTS)
    return safe_file(directory / f"{identifier}.json", f"{RECEIPTS}/{identifier}.json")


def _backup_protected_hashes(root: Path, backup: str, entries: list[dict[str, Any]]) -> bool:
    if not isinstance(backup, str) or re.fullmatch(r"\.cw/backups/[A-Za-z0-9._-]+", backup) is None:
        return False
    directory = root / backup
    if directory.is_symlink() or not directory.is_dir():
        return False
    for item in entries:
        relative = str(item.get("path", ""))
        archived = directory / "protected-codex" / relative.removeprefix(".codex/")
        if archived.is_symlink() or not archived.is_file() or sha256_file(archived) != item.get("observed_sha256"):
            return False
    return True


def _backup_digest(root: Path, backup: str) -> str:
    if not isinstance(backup, str) or re.fullmatch(r"\.cw/backups/[A-Za-z0-9._-]+", backup) is None:
        raise CwError("Protected metadata backup reference is invalid", ErrorCode.INTEGRITY_ERROR)
    directory = root / backup
    if directory.is_symlink() or not directory.is_dir():
        raise CwError("Protected metadata backup is unsafe", ErrorCode.INTEGRITY_ERROR)
    validate_tree(directory, "Protected metadata backup")
    records: list[tuple[str, str | None]] = []
    for path in sorted(directory.rglob("*")):
        relative = path.relative_to(directory).as_posix()
        records.append((f"{relative}/", None) if path.is_dir() else (relative, sha256_file(path)))
    return sha256_bytes(_canonical(records))


def _receipt_digest(receipt: dict[str, Any]) -> str:
    return _digest(receipt, omit=("receipt_sha256",))


def _validate_receipt(root: Path, identifier: str, expected_sha: str | None = None) -> dict[str, Any]:
    path = _receipt_path(root, identifier)
    payload = load_json(path)
    if not isinstance(payload, dict) or set(payload) != _RECEIPT_FIELDS or payload.get("kind") != "protected_metadata_reconciliation_receipt":
        raise CwError("Protected metadata reconciliation receipt is invalid", ErrorCode.INTEGRITY_ERROR)
    if (
        payload.get("proposal_id") != identifier
        or payload.get("receipt_sha256") != _receipt_digest(payload)
        or (expected_sha is not None and payload.get("receipt_sha256") != expected_sha)
        or payload.get("readiness_granted") is not False
        or payload.get("gate_created") is not False
        or payload.get("acceptance_granted") is not False
        or payload.get("completion_granted") is not False
        or not isinstance(payload.get("entries"), list)
        or [item.get("path") for item in payload["entries"] if isinstance(item, dict)] != list(PROTECTED_PATHS)
        or payload.get("backup_sha256") != _backup_digest(root, str(payload.get("backup", "")))
        or payload.get("backup_state_sha256") != payload.get("before_state_sha256")
        or sha256_file(root / str(payload.get("backup", "")) / "state.json") != payload.get("before_state_sha256")
        or not _backup_protected_hashes(root, str(payload.get("backup", "")), payload["entries"])
        or not isinstance(payload.get("authorization"), dict)
        or set(payload["authorization"]) != {
            "action", "resource_id", "operation_id", "actor_id", "actor_origin", "issued_at", "expires_at", "authorization_nonce",
        }
        or payload["authorization"].get("action") != AUTHORIZATION_ACTION
        or payload["authorization"].get("operation_id") != identifier
        or payload["authorization"].get("resource_id") != payload.get("proposal_sha256")
        or payload["authorization"].get("actor_origin") not in {"human_cli", "chatgpt_app", "codex_plugin"}
        or not isinstance(payload["authorization"].get("authorization_nonce"), str)
        or re.fullmatch(r"[0-9a-f]{32}", payload["authorization"]["authorization_nonce"]) is None
    ):
        raise CwError("Protected metadata reconciliation receipt does not match its backup", ErrorCode.INTEGRITY_ERROR)
    proposal = _validate_proposal(root, identifier)
    if payload.get("proposal_sha256") != proposal.get("proposal_sha256") or payload.get("entries") != proposal.get("entries"):
        raise CwError("Protected metadata receipt does not match its proposal", ErrorCode.INTEGRITY_ERROR)
    return payload


def validate_protected_metadata_event(root: Path, event: dict[str, Any]) -> dict[str, Any]:
    if set(event) != _EVENT_FIELDS:
        raise CwError("Protected metadata history event fields are invalid", ErrorCode.INTEGRITY_ERROR)
    identifier = event.get("proposal_id")
    proposal = _validate_proposal(root, identifier)
    receipt_reference = event.get("receipt")
    expected_reference = f"{RECEIPTS}/{identifier}.json"
    if receipt_reference != expected_reference:
        raise CwError("Protected metadata history receipt path is invalid", ErrorCode.INTEGRITY_ERROR)
    receipt = _validate_receipt(root, identifier, event.get("receipt_sha256"))
    if (
        event.get("action") != "protected_metadata_reconciled"
        or event.get("proposal_sha256") != proposal["proposal_sha256"]
        or event.get("phase") != proposal["phase"]
        or event.get("workflow_sha256") != proposal["workflow_sha256"]
        or event.get("plan_revision_id") != proposal["plan_revision_id"]
        or event.get("metadata_sha256") != receipt.get("metadata_sha256")
        or event.get("timestamp") != receipt.get("applied_at")
        or event.get("operation_id") != identifier
        or event.get("actor_id") != receipt.get("authorization", {}).get("actor_id")
        or event.get("actor_origin") != receipt.get("authorization", {}).get("actor_origin")
        or event.get("authorization_nonce") != receipt.get("authorization", {}).get("authorization_nonce")
        or event.get("event_id") != "pmre-" + sha256_bytes(_canonical({"proposal_id": identifier})).removeprefix("sha256:")
        or receipt.get("authorization", {}).get("action") != AUTHORIZATION_ACTION
        or receipt.get("authorization", {}).get("resource_id") != proposal["proposal_sha256"]
    ):
        raise CwError("Protected metadata history does not match its receipt", ErrorCode.INTEGRITY_ERROR)
    return receipt


def candidate_metadata_evidence(
    root: Path,
    identifier: str,
    workflow: Any,
    state: dict[str, Any],
    phase: Any,
) -> dict[str, Any]:
    event = next((
        item for item in reversed(state.get("history", []))
        if isinstance(item, dict)
        and item.get("action") == "protected_metadata_reconciled"
        and item.get("proposal_id") == identifier
    ), None)
    if not isinstance(event, dict):
        raise CwError("Protected metadata reconciliation is not present in workflow history", ErrorCode.INTEGRITY_ERROR)
    receipt = validate_protected_metadata_event(root, event)
    revision_id, revision_sha = active_revision(root, state, workflow)
    project = _project_identity_readonly(root, workflow)
    if (
        receipt.get("project_id") != project["project_id"]
        or receipt.get("repository_root_fingerprint") != project["repository_root_fingerprint"]
        or receipt.get("workflow_id") != workflow.id
        or receipt.get("phase") != phase.id
        or state.get("current_phase") != phase.id
        or receipt.get("workflow_sha256") != workflow_hash(root / ".codex/workflow/phases.yaml")
        or receipt.get("plan_revision_id") != revision_id
        or receipt.get("plan_revision_sha256") != revision_sha
    ):
        raise CwError("Protected metadata reconciliation is stale for this workflow revision", ErrorCode.OPERATION_CONFLICT)
    for item in receipt["entries"]:
        _, observed = _read_protected_file(root, str(item["path"]))
        if observed != item.get("observed_sha256"):
            raise CwError("Protected metadata changed after reconciliation", ErrorCode.OPERATION_CONFLICT, details=str(item["path"]))
    return {
        "reconciliation_id": identifier,
        "receipt_sha256": receipt["receipt_sha256"],
        "metadata_sha256": receipt["metadata_sha256"],
        "entries": [
            {
                "path": item["path"],
                "classification": item["classification"],
                "historical_writer": item["historical_writer"],
                "observed_sha256": item["observed_sha256"],
            }
            for item in receipt["entries"]
        ],
        "authority_effect": "inventory_only",
    }


def _project_identity_readonly(root: Path, workflow: Any) -> dict[str, str]:
    from .artifact_adoption import _project_identity

    return _project_identity(root, workflow)


def _check_quiescent(root: Path, workflow: Any, state: dict[str, Any]) -> None:
    from .artifact_adoption import _check_eligibility

    phase = workflow.phase(str(state.get("current_phase")))
    _check_eligibility(root, workflow, state, phase)
    for relative in (TRANSACTION, ".cw/runtime/plan-rebaseline-transaction.json", ".cw/runtime/plan-amend-transaction.json"):
        path = root / relative
        if path.exists() or path.is_symlink():
            raise CwError("Protected metadata reconciliation requires pending transactions to be recovered", ErrorCode.TRANSACTION_RECOVERY_REQUIRED, details=relative)


def prepare_protected_metadata_reconciliation(root: Path, reason: str) -> dict[str, Any]:
    workflow = load_workflow(root)
    state = load_state(root)
    _check_quiescent(root, workflow, state)
    return {**_make_proposal(root, reason), "status": "DRY_RUN", "approval_required": True, "automatic_approval": False}


def create_protected_metadata_reconciliation_proposal(root: Path, reason: str) -> dict[str, Any]:
    from .locking import operation_lock

    with operation_lock(root, "protected-metadata-propose"):
        workflow = load_workflow(root)
        state = load_state(root)
        _check_quiescent(root, workflow, state)
        proposal = _make_proposal(root, reason)
        directory = safe_directory(root / PROPOSALS, PROPOSALS, create=True)
        path = directory / f"{proposal['proposal_id']}.json"
        if path.exists() or path.is_symlink():
            if _validate_proposal(root, proposal["proposal_id"]) != proposal:
                raise CwError("Protected metadata proposal identity collision", ErrorCode.INTEGRITY_ERROR)
        else:
            atomic_json_new(path, proposal)
        return {**proposal, "status": "PENDING", "approval_required": True, "automatic_approval": False, "proposal_reference": path.relative_to(root).as_posix()}


def show_protected_metadata_reconciliation_proposal(root: Path, identifier: str) -> dict[str, Any]:
    proposal = _validate_proposal(root, identifier)
    state = load_state(root)
    applied = next((event for event in reversed(state.get("history", [])) if isinstance(event, dict) and event.get("action") == "protected_metadata_reconciled" and event.get("proposal_id") == identifier), None)
    if applied is not None:
        receipt = validate_protected_metadata_event(root, applied)
        return {**proposal, "status": "APPLIED", "receipt": applied["receipt"], "receipt_sha256": receipt["receipt_sha256"], "approval_required": False}
    try:
        current = _make_proposal(root, proposal["reason"], created_at=proposal.get("created_at"))
        status = "PENDING" if current == proposal else "STALE"
        reasons = [] if status == "PENDING" else ["protected metadata, workflow, state, identity, or plan revision changed"]
    except CwError as exc:
        status, reasons = "STALE", [exc.message]
    return {**proposal, "status": status, "stale_reasons": reasons, "approval_required": status == "PENDING", "automatic_approval": False}


def apply_protected_metadata_reconciliation(
    root: Path, identifier: str, proposal_sha256: str, authorization: OperationContext,
    *, failure_injector: FailureInjector | None = None,
) -> dict[str, Any]:
    from .locking import operation_lock

    proposal = _validate_proposal(root, identifier)
    grant = validate_authorization(authorization.authorization, action=AUTHORIZATION_ACTION, resource_id=proposal_sha256)
    if (
        proposal.get("proposal_sha256") != proposal_sha256
        or authorization.requested_capability != AUTHORIZATION_ACTION
        or authorization.operation_id != identifier
        or grant.operation_id != identifier
        or authorization.actor != grant.actor
    ):
        raise CwError("Protected metadata authorization does not match the exact proposal", ErrorCode.AUTHORIZATION_REQUIRED)
    with operation_lock(root, "protected-metadata-apply"):
        grant = validate_authorization(authorization.authorization, action=AUTHORIZATION_ACTION, resource_id=proposal_sha256)
        if (root / TRANSACTION).exists() or (root / TRANSACTION).is_symlink():
            raise CwError("Protected metadata transaction requires recovery", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
        state = load_state(root)
        replay = next((event for event in reversed(state.get("history", [])) if isinstance(event, dict) and event.get("action") == "protected_metadata_reconciled" and event.get("proposal_id") == identifier), None)
        if replay is not None:
            receipt = validate_protected_metadata_event(root, replay)
            return {"status": "APPLIED", "proposal_id": identifier, "proposal_sha256": proposal_sha256, "receipt": replay["receipt"], "receipt_sha256": receipt["receipt_sha256"], "idempotent_replay": True, "gate_created": False, "acceptance_granted": False}
        current = _make_proposal(root, proposal["reason"], created_at=proposal.get("created_at"))
        if current != proposal:
            raise CwError("Protected metadata proposal became stale", ErrorCode.OPERATION_CONFLICT)
        workflow = load_workflow(root)
        _check_quiescent(root, workflow, state)
        before_state_sha = sha256_file(root / ".cw/state.json")
        backup_path = backup_metadata(root)
        backup = backup_path.relative_to(root).as_posix()
        if sha256_file(backup_path / "state.json") != before_state_sha or not _backup_protected_hashes(root, backup, proposal["entries"]):
            raise CwError("Protected metadata backup does not match the proposed files", ErrorCode.INTEGRITY_ERROR)
        applied_at = utc_now()
        metadata_sha256 = sha256_bytes(_canonical(proposal["entries"]))
        receipt: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "kind": "protected_metadata_reconciliation_receipt",
            "proposal_id": identifier,
            "proposal_sha256": proposal_sha256,
            "project_id": proposal["project_id"],
            "repository_root_fingerprint": proposal["repository_root_fingerprint"],
            "workflow_id": proposal["workflow_id"],
            "phase": proposal["phase"],
            "workflow_sha256": proposal["workflow_sha256"],
            "plan_revision_id": proposal["plan_revision_id"],
            "plan_revision_sha256": proposal["plan_revision_sha256"],
            "metadata_sha256": metadata_sha256,
            "entries": proposal["entries"],
            "backup": backup,
            "backup_sha256": _backup_digest(root, backup),
            "backup_state_sha256": sha256_file(backup_path / "state.json"),
            "before_state_sha256": before_state_sha,
            "authorization": grant.as_evidence(),
            "applied_at": applied_at,
            "cw_version": __version__,
            "readiness_granted": False,
            "gate_created": False,
            "acceptance_granted": False,
            "completion_granted": False,
        }
        receipt["receipt_sha256"] = _receipt_digest(receipt)
        receipt_reference = f"{RECEIPTS}/{identifier}.json"
        event = {
            "timestamp": applied_at,
            "phase": proposal["phase"],
            "action": "protected_metadata_reconciled",
            "event_id": "pmre-" + sha256_bytes(_canonical({"proposal_id": identifier})).removeprefix("sha256:"),
            "proposal_id": identifier,
            "proposal_sha256": proposal_sha256,
            "receipt": receipt_reference,
            "receipt_sha256": receipt["receipt_sha256"],
            "metadata_sha256": metadata_sha256,
            "workflow_sha256": proposal["workflow_sha256"],
            "plan_revision_id": proposal["plan_revision_id"],
            "operation_id": identifier,
            "actor_id": grant.actor.actor_id,
            "actor_origin": grant.actor.origin.value,
            "authorization_nonce": grant.nonce,
        }
        after = copy.deepcopy(state)
        after.setdefault("history", []).append(event)
        after["updated_at"] = applied_at
        state_bytes = (json.dumps(after, indent=2, ensure_ascii=False, sort_keys=False) + "\n").encode("utf-8")
        transaction = {
            "schema_version": SCHEMA_VERSION,
            "kind": "protected_metadata_reconciliation_transaction",
            "proposal_id": identifier,
            "proposal_sha256": proposal_sha256,
            "previous_state_sha256": before_state_sha,
            "resulting_state_sha256": sha256_bytes(state_bytes),
            "backup": backup,
            "receipt": receipt,
            "resulting_state": after,
        }
        transaction["transaction_sha256"] = _digest(transaction)
        atomic_json_new(root / TRANSACTION, transaction)
        if failure_injector:
            failure_injector("after_transaction")
        atomic_write_bytes(root / ".cw/state.json", state_bytes)
        if failure_injector:
            failure_injector("after_state")
        receipt_path = _receipt_path(root, identifier)
        safe_directory(receipt_path.parent, RECEIPTS, create=True)
        atomic_json_new(receipt_path, receipt)
        if failure_injector:
            failure_injector("after_receipt")
        (root / TRANSACTION).unlink()
        fsync_directory((root / TRANSACTION).parent)
        return {"status": "APPLIED", "proposal_id": identifier, "proposal_sha256": proposal_sha256, "receipt": receipt_reference, "receipt_sha256": receipt["receipt_sha256"], "backup": backup, "idempotent_replay": False, "gate_created": False, "acceptance_granted": False}


def recover_protected_metadata_reconciliation(root: Path) -> dict[str, Any] | None:
    from .locking import operation_lock

    expected_root_identity = _runtime_project_root_identity(root)
    initial_path = root / TRANSACTION
    if initial_path.exists() or initial_path.is_symlink():
        safe_file(initial_path, TRANSACTION, required=True)
        initial_transaction = load_json(initial_path)
        if isinstance(initial_transaction, dict) and initial_transaction.get("kind") == "runtime_binding_transaction":
            if not _runtime_binding_dirfd_available():
                raise CwError(
                    "Runtime binding recovery is unavailable without descriptor-relative no-follow operations",
                    ErrorCode.TRANSACTION_RECOVERY_REQUIRED,
                )
            recorded_identity = initial_transaction.get("project_root_identity")
            if not _valid_runtime_project_root_identity(recorded_identity):
                raise CwError("Runtime binding transaction project root identity is invalid", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
            _require_runtime_project_root_identity(root, recorded_identity)
            expected_root_identity = recorded_identity
    expected_lock_identity = (
        (expected_root_identity["device"], expected_root_identity["inode"])
        if _runtime_binding_dirfd_available() else None
    )
    with operation_lock(root, "protected-metadata-recover", expected_root_identity=expected_lock_identity):
        _require_runtime_project_root_identity(root, expected_root_identity)
        path = root / TRANSACTION
        if not path.exists() and not path.is_symlink():
            return None
        safe_file(path, TRANSACTION, required=True)
        transaction = load_json(path)
        if not isinstance(transaction, dict):
            raise CwError("Protected metadata transaction is invalid", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
        _require_runtime_project_root_identity(root, expected_root_identity)
        if transaction.get("kind") == "runtime_binding_transaction":
            return _recover_runtime_binding_transaction(root, path, transaction)
        root_pinned_recovery = _runtime_binding_dirfd_available()
        identifier = transaction.get("proposal_id")
        if (
            transaction.get("kind") != "protected_metadata_reconciliation_transaction"
            or set(transaction) != {
                "schema_version", "kind", "proposal_id", "proposal_sha256", "previous_state_sha256",
                "resulting_state_sha256", "backup", "receipt", "resulting_state", "transaction_sha256",
            }
            or transaction.get("transaction_sha256") != _digest(transaction, omit=("transaction_sha256",))
            or PROPOSAL_ID.fullmatch(str(identifier or "")) is None
            or not isinstance(transaction.get("receipt"), dict)
            or transaction["receipt"].get("proposal_id") != identifier
        ):
            raise CwError("Protected metadata transaction integrity failed", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
        proposal = _validate_proposal(root, str(identifier))
        receipt_data = transaction["receipt"]
        if (
            transaction.get("proposal_sha256") != proposal.get("proposal_sha256")
            or receipt_data.get("proposal_sha256") != proposal.get("proposal_sha256")
            or receipt_data.get("entries") != proposal.get("entries")
            or receipt_data.get("receipt_sha256") != _receipt_digest(receipt_data)
            or receipt_data.get("backup_sha256") != _backup_digest(root, str(receipt_data.get("backup", "")))
            or not _backup_protected_hashes(root, str(receipt_data.get("backup", "")), proposal["entries"])
        ):
            raise CwError("Protected metadata transaction does not match its proposal or backup", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
        current_state_sha = sha256_file(root / ".cw/state.json")
        if current_state_sha == transaction.get("previous_state_sha256"):
            if root_pinned_recovery:
                _unlink_protected_metadata_transaction(root, expected_root_identity, transaction)
            else:
                path.unlink()
                fsync_directory(path.parent)
            return {"recovered": True, "committed": False, "proposal_id": identifier}
        if current_state_sha != transaction.get("resulting_state_sha256"):
            raise CwError("Protected metadata transaction state matches neither CAS value", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
        state = load_state(root)
        expected = transaction.get("resulting_state")
        if state != expected:
            raise CwError("Protected metadata transaction history changed", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
        receipt = transaction["receipt"]
        event = next((item for item in reversed(state.get("history", [])) if isinstance(item, dict) and item.get("proposal_id") == identifier and item.get("action") == "protected_metadata_reconciled"), None)
        if not isinstance(event, dict) or event.get("receipt_sha256") != receipt.get("receipt_sha256"):
            raise CwError("Protected metadata transaction receipt does not match history", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
        receipt_path = _receipt_path(root, str(identifier))
        if receipt_path.exists() or receipt_path.is_symlink():
            if _validate_receipt(root, str(identifier)) != receipt:
                raise CwError("Protected metadata receipt conflicts with transaction", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
        else:
            if root_pinned_recovery:
                _atomic_protected_metadata_json_new(root, expected_root_identity, receipt_path.relative_to(root).as_posix(), receipt)
            else:
                safe_directory(receipt_path.parent, RECEIPTS, create=True)
                atomic_json_new(receipt_path, receipt)
        if root_pinned_recovery:
            _unlink_protected_metadata_transaction(root, expected_root_identity, transaction)
        else:
            path.unlink()
            fsync_directory(path.parent)
        return {"recovered": True, "committed": True, "proposal_id": identifier, "receipt": receipt_path.relative_to(root).as_posix()}


def _recover_runtime_binding_transaction(
    root: Path,
    transaction_path: Path,
    transaction: dict[str, Any],
) -> dict[str, Any]:
    expected_fields = {
        "schema_version", "kind", "proposal_id", "proposal_sha256", "project_root_identity", "workflow_sha256", "state_sha256",
        "backup", "backup_sha256", "entries", "receipt", "transaction_sha256",
    }
    identifier = transaction.get("proposal_id")
    if (
        set(transaction) != expected_fields
        or transaction.get("schema_version") != SCHEMA_VERSION
        or transaction.get("kind") != "runtime_binding_transaction"
        or not _valid_runtime_project_root_identity(transaction.get("project_root_identity"))
        or not isinstance(identifier, str)
        or RUNTIME_BINDING_ID.fullmatch(identifier) is None
        or transaction.get("transaction_sha256") != _digest(transaction, omit=("transaction_sha256",))
        or not isinstance(transaction.get("receipt"), dict)
        or not isinstance(transaction.get("entries"), list)
        or [item.get("path") for item in transaction["entries"] if isinstance(item, dict)] != list(RUNTIME_BINDING_PATHS)
    ):
        raise CwError("Runtime binding transaction integrity failed", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
    _require_runtime_project_root_identity(root, transaction["project_root_identity"])
    transaction_attachment, transaction_file_identity = _runtime_binding_transaction_attachment(
        root, transaction["project_root_identity"], transaction["transaction_sha256"],
    )

    def require_transaction_attached() -> None:
        _require_runtime_binding_transaction_attached(
            root, transaction["project_root_identity"], transaction_attachment,
            transaction_file_identity, transaction["transaction_sha256"],
        )

    proposal = _validate_runtime_binding_proposal(root, identifier)
    receipt = transaction["receipt"]
    if (
        transaction.get("proposal_sha256") != proposal.get("proposal_sha256")
        or transaction.get("project_root_identity") != proposal.get("project_root_identity")
        or transaction.get("workflow_sha256") != proposal.get("workflow_sha256")
        or transaction.get("state_sha256") != proposal.get("state_sha256")
        or receipt.get("proposal_id") != identifier
        or receipt.get("proposal_sha256") != proposal.get("proposal_sha256")
        or receipt.get("receipt_sha256") != _digest(receipt, omit=("receipt_sha256",))
        or transaction.get("backup") != receipt.get("backup")
        or transaction.get("backup_sha256") != receipt.get("backup_sha256")
        or transaction.get("backup_sha256") != _backup_digest(root, str(transaction.get("backup", "")))
        or not isinstance(receipt.get("entries"), list)
        or not _backup_runtime_binding_files(root, str(transaction.get("backup", "")), receipt.get("entries", []))
    ):
        raise CwError("Runtime binding transaction does not match its proposal or backup", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
    expected_entries = [
        {key: item[key] for key in ("path", "before_sha256", "after_sha256", "before_mode", "after_mode")}
        for item in proposal["entries"]
    ]
    actual_entries: list[dict[str, Any]] = []
    target_bytes: dict[str, bytes] = {}
    for item in transaction["entries"]:
        if (
            not isinstance(item, dict)
            or set(item) != {
                "path", "before_sha256", "after_sha256", "before_mode", "after_mode", "after_content_base64",
            }
            or not isinstance(item.get("after_content_base64"), str)
        ):
            raise CwError("Runtime binding transaction file entry is invalid", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
        try:
            content = base64.b64decode(item["after_content_base64"], validate=True)
        except (ValueError, TypeError) as exc:
            raise CwError("Runtime binding transaction content is invalid", ErrorCode.TRANSACTION_RECOVERY_REQUIRED) from exc
        if sha256_bytes(content) != item.get("after_sha256"):
            raise CwError("Runtime binding transaction content hash is invalid", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
        target_bytes[item["path"]] = content
        actual_entries.append({key: item[key] for key in ("path", "before_sha256", "after_sha256", "before_mode", "after_mode")})
    if actual_entries != expected_entries or receipt.get("entries") != expected_entries:
        raise CwError("Runtime binding transaction entries do not match the authorized proposal", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)

    try:
        current_state_sha = sha256_file(root / ".cw/state.json")
        current_workflow_sha = workflow_hash(root / ".codex/workflow/phases.yaml")
    except CwError as exc:
        raise CwError("Runtime binding recovery cannot verify workflow CAS", ErrorCode.TRANSACTION_RECOVERY_REQUIRED) from exc
    current: dict[str, tuple[bytes, str, int]] = {
        relative: _read_runtime_binding_file(root, relative)
        for relative in RUNTIME_BINDING_PATHS
    }
    for item in actual_entries:
        if current[item["path"]][1] not in {item["before_sha256"], item["after_sha256"]}:
            raise CwError(
                "Runtime binding recovery found a controller file outside both transaction hashes",
                ErrorCode.TRANSACTION_RECOVERY_REQUIRED,
                details=item["path"],
            )

    receipt_path = _runtime_binding_receipt_path(root, identifier)
    if receipt_path.exists() or receipt_path.is_symlink():
        existing_receipt = _validate_runtime_binding_receipt(root, identifier)
        if existing_receipt != receipt:
            raise CwError("Runtime binding receipt conflicts with its transaction", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
        if any(
            current[item["path"]][1:] != (item["after_sha256"], item["after_mode"])
            for item in actual_entries
        ):
            raise CwError(
                "Committed runtime binding was modified before transaction cleanup",
                ErrorCode.TRANSACTION_RECOVERY_REQUIRED,
            )
        require_transaction_attached()
        _unlink_protected_metadata_transaction(
            root, transaction["project_root_identity"], transaction,
            expected_attachment=transaction_attachment, expected_file_identity=transaction_file_identity,
        )
        return {
            "recovered": True,
            "committed": True,
            "proposal_id": identifier,
            "receipt": receipt_path.relative_to(root).as_posix(),
            "reason": "verified_receipt_is_commit_record",
        }

    runtime_matches = _runtime_binding_identities_match(proposal)
    if (
        current_state_sha != transaction["state_sha256"]
        or current_workflow_sha != transaction["workflow_sha256"]
        or not runtime_matches
    ):
        _rollback_runtime_binding_files(
            root, str(transaction["backup"]), actual_entries, transaction["project_root_identity"],
            transaction_guard=require_transaction_attached,
        )
        _unlink_protected_metadata_transaction(
            root, transaction["project_root_identity"], transaction,
            expected_attachment=transaction_attachment, expected_file_identity=transaction_file_identity,
        )
        reason = (
            "target_runtime_changed" if not runtime_matches
            else "workflow_or_state_cas_changed"
        )
        return {"recovered": True, "committed": False, "proposal_id": identifier, "reason": reason}

    if all(current[item["path"]][1] == item["before_sha256"] for item in actual_entries):
        require_transaction_attached()
        _unlink_protected_metadata_transaction(
            root, transaction["project_root_identity"], transaction,
            expected_attachment=transaction_attachment, expected_file_identity=transaction_file_identity,
        )
        return {"recovered": True, "committed": False, "proposal_id": identifier}
    for item in actual_entries:
        relative = item["path"]
        if current[relative][1] == item["before_sha256"]:
            require_transaction_attached()
            _write_runtime_binding_file(
                root, relative, item["before_sha256"], target_bytes[relative], item["after_mode"],
                transaction["project_root_identity"],
            )
            require_transaction_attached()

    try:
        final_state_sha = sha256_file(root / ".cw/state.json")
        final_workflow_sha = workflow_hash(root / ".codex/workflow/phases.yaml")
    except CwError as exc:
        raise CwError("Runtime binding recovery cannot verify final workflow CAS", ErrorCode.TRANSACTION_RECOVERY_REQUIRED) from exc
    runtime_matches = _runtime_binding_identities_match(proposal)
    if (
        final_state_sha != transaction["state_sha256"]
        or final_workflow_sha != transaction["workflow_sha256"]
        or not runtime_matches
    ):
        _rollback_runtime_binding_files(
            root, str(transaction["backup"]), actual_entries, transaction["project_root_identity"],
            transaction_guard=require_transaction_attached,
        )
        _unlink_protected_metadata_transaction(
            root, transaction["project_root_identity"], transaction,
            expected_attachment=transaction_attachment, expected_file_identity=transaction_file_identity,
        )
        return {
            "recovered": True,
            "committed": False,
            "proposal_id": identifier,
            "reason": (
                "target_runtime_changed_during_recovery" if not runtime_matches
                else "workflow_or_state_cas_changed_during_recovery"
            ),
        }

    receipt_relative = f"{RUNTIME_BINDING_RECEIPTS}/{identifier}.json"
    receipt_path = root / receipt_relative
    if receipt_path.exists() or receipt_path.is_symlink():
        if _validate_runtime_binding_receipt(root, identifier) != receipt:
            raise CwError("Runtime binding receipt conflicts with its transaction", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
    else:
        require_transaction_attached()
        _atomic_protected_metadata_json_new(root, transaction["project_root_identity"], receipt_relative, receipt)
    if _validate_runtime_binding_receipt(root, identifier) != receipt:
        raise CwError("Runtime binding recovery receipt is not reachable at its protected path", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
    require_transaction_attached()
    for item in actual_entries:
        if _read_runtime_binding_file(root, item["path"])[1] != item["after_sha256"]:
            raise CwError("Runtime binding recovery did not verify the committed files", ErrorCode.TRANSACTION_RECOVERY_REQUIRED, details=item["path"])
    _unlink_protected_metadata_transaction(
        root, transaction["project_root_identity"], transaction,
        expected_attachment=transaction_attachment, expected_file_identity=transaction_file_identity,
    )
    return {"recovered": True, "committed": True, "proposal_id": identifier, "receipt": receipt_path.relative_to(root).as_posix()}


def ensure_no_pending_protected_metadata_reconciliation(root: Path) -> None:
    path = root / TRANSACTION
    if path.exists() or path.is_symlink():
        raise CwError(
            "An interrupted protected metadata reconciliation requires recovery",
            ErrorCode.TRANSACTION_RECOVERY_REQUIRED,
            "Run: cw repair --reconcile-protected-metadata --recover",
            details=TRANSACTION,
        )
