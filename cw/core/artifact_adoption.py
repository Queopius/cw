from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import stat
import subprocess
from collections.abc import Callable
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from cw import __version__
from cw.checks.review_evidence import MAX_ARTIFACT_BYTES, MAX_BUNDLE_ARTIFACT_BYTES
from cw.core.authorization import OperationContext, validate_authorization
from cw.core.completion import contract_hash
from cw.core.errors import CwError, ErrorCode
from cw.core.gates import gate_path
from cw.core.initialize import backup_metadata
from cw.core.layout import safe_directory, safe_file
from cw.core.locking import operation_lock
from cw.core.models import Phase, Workflow, WorkflowState
from cw.core.revisions import active_revision
from cw.core.schema import SCHEMA_VERSION
from cw.core.session import load_session, readiness_path, session_path
from cw.core.state import load_state, validate_state
from cw.core.utils import (
    atomic_json_new,
    atomic_write_bytes,
    load_json,
    sha256_bytes,
    sha256_file,
    utc_now,
)
from cw.core.workflow import _is_reviewed_path, workflow_hash
from cw.execution.changes import _bounded_git_status

ADOPTION_PROPOSALS = ".cw/adoption-proposals"
ADOPTIONS = ".cw/adoptions"
ADOPTION_TRANSACTION = ".cw/runtime/candidate-adoption-transaction.json"
ADOPTION_AUTHORIZATION = "candidate.adoption.apply"
MAX_INVENTORY_ENTRIES = 20_000
MAX_STATUS_BYTES = 2 * 1024 * 1024
MAX_GIT_INDEX_BYTES = 64 * 1024 * 1024
MAX_BACKUP_STATE_BYTES = 16 * 1024 * 1024
SHA256 = re.compile(r"sha256:[0-9a-f]{64}")
ADOPTION_ID = re.compile(r"ca-[0-9a-f]{64}")


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _proposal_digest(payload: dict[str, Any]) -> str:
    body = {
        key: value for key, value in payload.items()
        if key not in {"proposal_id", "proposal_sha256"}
    }
    return sha256_bytes(_canonical(body))


def _receipt_digest(payload: dict[str, Any]) -> str:
    body = {key: value for key, value in payload.items() if key != "receipt_sha256"}
    return sha256_bytes(_canonical(body))


def _secure_json(root: Path, reference: str, *, maximum_bytes: int = 16 * 1024 * 1024) -> Any:
    """Read bounded metadata through no-follow descriptors and verify stable identity."""
    posix = PurePosixPath(reference)
    windows = PureWindowsPath(reference)
    if (
        not reference or "\x00" in reference or "\\" in reference or posix.is_absolute()
        or windows.is_absolute() or windows.drive or ".." in posix.parts or not posix.parts
    ):
        raise CwError("Candidate metadata path is unsafe", ErrorCode.PROJECT_SCOPE_VIOLATION, details=reference)
    parts = posix.parts
    if os.open not in os.supports_dir_fd or not hasattr(os, "O_NOFOLLOW"):
        raise CwError("Candidate metadata cannot be opened safely on this platform", ErrorCode.PROJECT_SCOPE_VIOLATION)
    directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | os.O_NOFOLLOW
    opened: list[int] = []
    try:
        current = os.open(root, directory_flags)
        opened.append(current)
        for component in parts[:-1]:
            current = os.open(component, directory_flags, dir_fd=current)
            opened.append(current)
        descriptor = os.open(parts[-1], os.O_RDONLY | getattr(os, "O_BINARY", 0) | os.O_NOFOLLOW, dir_fd=current)
        opened.append(descriptor)
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > maximum_bytes:
            raise CwError("Candidate metadata is unsafe or exceeds its size limit", ErrorCode.INTEGRITY_ERROR, details=reference)
        chunks: list[bytes] = []
        total = 0
        while True:
            block = os.read(descriptor, min(65_536, maximum_bytes - total + 1))
            if not block:
                break
            total += len(block)
            if total > maximum_bytes:
                raise CwError("Candidate metadata exceeds its size limit", ErrorCode.INTEGRITY_ERROR, details=reference)
            chunks.append(block)
        after = os.fstat(descriptor)
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
            after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns,
        ) or total != after.st_size:
            raise CwError("Candidate metadata changed while it was read", ErrorCode.OPERATION_CONFLICT, details=reference)
        try:
            return json.loads(b"".join(chunks).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise CwError("Candidate metadata JSON is invalid", ErrorCode.INTEGRITY_ERROR, details=reference) from exc
    except OSError as exc:
        raise CwError("Candidate metadata cannot be opened safely", ErrorCode.PROJECT_SCOPE_VIOLATION, details=reference) from exc
    finally:
        for descriptor in reversed(opened):
            try:
                os.close(descriptor)
            except OSError:
                pass


def _secure_metadata_sha256(root: Path, reference: str, *, maximum_bytes: int) -> str:
    """Hash a bounded CW metadata file without following any path component."""
    posix = PurePosixPath(reference)
    windows = PureWindowsPath(reference)
    if (
        not reference or "\x00" in reference or "\\" in reference
        or posix.is_absolute() or windows.is_absolute() or windows.drive
        or ".." in posix.parts or not posix.parts
    ):
        raise CwError("CW metadata path is unsafe", ErrorCode.PROJECT_SCOPE_VIOLATION, details=reference)
    if os.open not in os.supports_dir_fd or not hasattr(os, "O_NOFOLLOW"):
        raise CwError("CW metadata cannot be hashed safely on this platform", ErrorCode.PROJECT_SCOPE_VIOLATION)
    directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | os.O_NOFOLLOW
    opened: list[int] = []
    try:
        current = os.open(root, directory_flags)
        opened.append(current)
        for component in posix.parts[:-1]:
            current = os.open(component, directory_flags, dir_fd=current)
            opened.append(current)
        descriptor = os.open(posix.parts[-1], os.O_RDONLY | getattr(os, "O_BINARY", 0) | os.O_NOFOLLOW, dir_fd=current)
        opened.append(descriptor)
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > maximum_bytes:
            raise CwError("CW metadata is unsafe or exceeds its size limit", ErrorCode.INTEGRITY_ERROR, details=reference)
        digest = hashlib.sha256()
        total = 0
        while True:
            block = os.read(descriptor, min(65_536, maximum_bytes - total + 1))
            if not block:
                break
            total += len(block)
            if total > maximum_bytes:
                raise CwError("CW metadata exceeds its size limit", ErrorCode.INTEGRITY_ERROR, details=reference)
            digest.update(block)
        after = os.fstat(descriptor)
        if (
            total != after.st_size
            or (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns)
            != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)
        ):
            raise CwError("CW metadata changed while it was hashed", ErrorCode.OPERATION_CONFLICT, details=reference)
        return f"sha256:{digest.hexdigest()}"
    except OSError as exc:
        raise CwError("CW metadata cannot be opened safely", ErrorCode.PROJECT_SCOPE_VIOLATION, details=reference) from exc
    finally:
        for descriptor in reversed(opened):
            try:
                os.close(descriptor)
            except OSError:
                pass


def _backup_state_sha256(root: Path, backup: str) -> str:
    prefix = ".cw/backups/"
    name = backup.removeprefix(prefix) if backup.startswith(prefix) else ""
    if not name or "/" in name or name in {".", ".."}:
        raise CwError("Candidate adoption backup path is invalid", ErrorCode.INTEGRITY_ERROR)
    return _secure_metadata_sha256(
        root, f"{prefix}{name}/state.json", maximum_bytes=MAX_BACKUP_STATE_BYTES,
    )


def _safe_relative(value: str, *, label: str) -> str:
    posix = PurePosixPath(value)
    windows = PureWindowsPath(value)
    if (
        not value or "\x00" in value or "\\" in value
        or posix.is_absolute() or windows.is_absolute() or windows.drive
        or ".." in posix.parts or not posix.parts
        or posix.parts[0] in {".git", ".cw"}
    ):
        raise CwError(f"{label} contains an unsafe path", ErrorCode.PROJECT_SCOPE_VIOLATION, details=value)
    return posix.as_posix()


def _secure_hash(root: Path, reference: str) -> tuple[str, int, int]:
    """Hash a single-link regular file through no-follow directory descriptors."""
    parts = PurePosixPath(_safe_relative(reference, label="Candidate inventory")).parts
    if os.open not in os.supports_dir_fd or not hasattr(os, "O_NOFOLLOW"):
        raise CwError(
            "Candidate inventory cannot guarantee no-follow path traversal on this platform",
            ErrorCode.PROJECT_SCOPE_VIOLATION,
            "Use a platform with descriptor-relative no-follow file access.",
        )
    directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | os.O_NOFOLLOW
    file_flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | os.O_NOFOLLOW
    try:
        descriptor = os.open(root, directory_flags)
    except OSError as exc:
        raise CwError("Candidate project root cannot be opened safely", ErrorCode.PROJECT_SCOPE_VIOLATION) from exc
    opened: list[int] = [descriptor]
    try:
        for component in parts[:-1]:
            descriptor = os.open(component, directory_flags, dir_fd=descriptor)
            opened.append(descriptor)
        file_descriptor = os.open(parts[-1], file_flags, dir_fd=descriptor)
        opened.append(file_descriptor)
        before = os.fstat(file_descriptor)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise CwError(
                "Candidate path is not a single-link regular file",
                ErrorCode.PROJECT_SCOPE_VIOLATION,
                details=reference,
            )
        if before.st_size > MAX_ARTIFACT_BYTES:
            raise CwError(
                "Candidate file exceeds the semantic review size limit",
                ErrorCode.REVIEW_EVIDENCE_UNAVAILABLE,
                details=reference,
            )
        digest = hashlib.sha256()
        total = 0
        while True:
            block = os.read(file_descriptor, min(65_536, MAX_ARTIFACT_BYTES - total + 1))
            if not block:
                break
            total += len(block)
            if total > MAX_ARTIFACT_BYTES:
                raise CwError("Candidate file exceeds the semantic review size limit", ErrorCode.REVIEW_EVIDENCE_UNAVAILABLE, details=reference)
            digest.update(block)
        after = os.fstat(file_descriptor)
        if (
            (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns)
            != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)
            or total != after.st_size
        ):
            raise CwError("Candidate file changed while it was inventoried", ErrorCode.OPERATION_CONFLICT, details=reference)
        return f"sha256:{digest.hexdigest()}", total, stat.S_IMODE(after.st_mode)
    except OSError as exc:
        raise CwError("Candidate file cannot be inspected safely", ErrorCode.PROJECT_SCOPE_VIOLATION, details=reference) from exc
    finally:
        for item in reversed(opened):
            try:
                os.close(item)
            except OSError:
                pass


def _status_entries(root: Path) -> tuple[dict[str, str], bytes]:
    raw = _bounded_git_status(root, include_ignored=True)
    if raw is None or len(raw) > MAX_STATUS_BYTES:
        raise CwError("Git candidate status is unavailable or exceeds its limit", ErrorCode.PROJECT_SCOPE_VIOLATION)
    entries: dict[str, str] = {}
    records = raw.split(b"\0")
    index = 0
    while index < len(records):
        record = records[index]
        index += 1
        if not record:
            continue
        if len(record) < 4 or record[2:3] != b" ":
            raise CwError("Git candidate status is malformed", ErrorCode.INTEGRITY_ERROR)
        status = record[:2].decode("ascii", errors="strict")
        value = os.fsdecode(record[3:]).rstrip("/")
        if value == ".cw" or value.startswith(".cw/"):
            continue
        try:
            value.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise CwError("Git candidate path is not valid UTF-8", ErrorCode.PROJECT_SCOPE_VIOLATION) from exc
        value = _safe_relative(value, label="Git status")
        entries[value] = status
        if "R" in status or "C" in status:
            if index >= len(records) or not records[index]:
                raise CwError("Git rename status is incomplete", ErrorCode.INTEGRITY_ERROR)
            previous = _safe_relative(os.fsdecode(records[index]).rstrip("/"), label="Git status")
            entries[previous] = status
            index += 1
    # Hash only the normalized candidate-relevant status map. Git can also
    # report ignored .cw internals (including the proposal being created); CW
    # metadata is expressly outside the candidate inventory and must not make
    # the exact proposal stale merely because its own durable record exists.
    normalized = _canonical([
        {"path": path, "index_and_worktree": entries[path]}
        for path in sorted(entries)
    ])
    return entries, normalized


def _git_identity(root: Path) -> dict[str, Any]:
    environment = dict(os.environ)
    for key in tuple(environment):
        if key.startswith("GIT_"):
            environment.pop(key, None)

    def run(arguments: list[str]) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                ["git", "-C", str(root), *arguments], cwd=root, env=environment,
                stdin=subprocess.DEVNULL, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=5, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise CwError("Git candidate identity cannot be verified", ErrorCode.PROJECT_SCOPE_VIOLATION) from exc

    top = run(["rev-parse", "--show-toplevel"])
    if top.returncode or Path(top.stdout.strip()).resolve(strict=True) != root.resolve(strict=True):
        raise CwError("Candidate is not the Git worktree root", ErrorCode.PROJECT_SCOPE_VIOLATION)
    head_result = run(["rev-parse", "--verify", "HEAD"])
    head = head_result.stdout.strip() if head_result.returncode == 0 else None
    if head is not None and not re.fullmatch(r"[0-9a-f]{40,64}", head):
        raise CwError("Git candidate HEAD identity is invalid", ErrorCode.INTEGRITY_ERROR)
    branch_result = run(["symbolic-ref", "--short", "-q", "HEAD"])
    branch = branch_result.stdout.strip() if branch_result.returncode == 0 else None
    return {
        "head": head,
        "branch": branch,
        "detached": branch is None,
        "index_sha256": _git_index_sha256(root, environment),
    }


def _git_index_sha256(root: Path, environment: dict[str, str] | None = None) -> str:
    env = dict(os.environ) if environment is None else dict(environment)
    for key in tuple(env):
        if key.startswith("GIT_"):
            env.pop(key, None)
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--git-path", "index"],
            cwd=root, env=env, stdin=subprocess.DEVNULL, capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=5, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CwError("Candidate Git index identity cannot be verified", ErrorCode.PROJECT_SCOPE_VIOLATION) from exc
    if result.returncode != 0 or not result.stdout.strip():
        raise CwError("Candidate Git index identity cannot be verified", ErrorCode.PROJECT_SCOPE_VIOLATION)
    index = Path(result.stdout.strip())
    if not index.is_absolute():
        index = root / index
    try:
        canonical_parent = index.parent.resolve(strict=True)
        index = canonical_parent / index.name
        before_path = index.lstat()
        if stat.S_ISLNK(before_path.st_mode) or not stat.S_ISREG(before_path.st_mode):
            raise CwError("Candidate Git index path is unsafe", ErrorCode.PROJECT_SCOPE_VIOLATION)
        if before_path.st_size > MAX_GIT_INDEX_BYTES:
            raise CwError("Candidate Git index exceeds its inventory size limit", ErrorCode.PROJECT_SCOPE_VIOLATION)
        descriptor = os.open(index, os.O_RDONLY | getattr(os, "O_BINARY", 0) | os.O_NOFOLLOW)
    except CwError:
        raise
    except OSError as exc:
        raise CwError("Candidate Git index cannot be opened safely", ErrorCode.PROJECT_SCOPE_VIOLATION) from exc
    try:
        before = os.fstat(descriptor)
        if (before.st_dev, before.st_ino) != (before_path.st_dev, before_path.st_ino):
            raise CwError("Candidate Git index changed while it was opened", ErrorCode.OPERATION_CONFLICT)
        digest = hashlib.sha256()
        total = 0
        while True:
            block = os.read(descriptor, min(65_536, MAX_GIT_INDEX_BYTES - total + 1))
            if not block:
                break
            total += len(block)
            if total > MAX_GIT_INDEX_BYTES:
                raise CwError("Candidate Git index exceeds its inventory size limit", ErrorCode.PROJECT_SCOPE_VIOLATION)
            digest.update(block)
        after = os.fstat(descriptor)
        if (
            total != after.st_size
            or (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns)
            != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)
        ):
            raise CwError("Candidate Git index changed during inventory", ErrorCode.OPERATION_CONFLICT)
        return f"sha256:{digest.hexdigest()}"
    except OSError as exc:
        raise CwError("Candidate Git index cannot be read safely", ErrorCode.PROJECT_SCOPE_VIOLATION) from exc
    finally:
        os.close(descriptor)


def _scope_matches(reference: str, phase: Phase) -> bool:
    return _is_reviewed_path(reference, phase.review_paths)


def diagnose_project_scope(
    root: Path,
    workflow: Workflow,
    state: dict[str, Any],
    phase: Phase,
    *,
    content_reference_id: str | None = None,
    protected_metadata_reconciliation_id: str | None = None,
) -> dict[str, Any]:
    """Explain current candidate paths outside one phase's exact approved scope.

    This read-only diagnostic reports byte identity and the available governed
    follow-up. It does not create an inventory receipt, proposal, gate, or
    evidence record.
    """
    if root.is_symlink() or root.resolve(strict=True) != root:
        raise CwError("Scope diagnostics require the canonical project root", ErrorCode.PROJECT_SCOPE_VIOLATION)
    if workflow.id != workflow.repository or phase.id not in {item.id for item in workflow.phases}:
        raise CwError("Scope diagnostic identity does not match the active workflow", ErrorCode.WORKFLOW_PROJECT_MISMATCH)
    validate_state(root, state, workflow)
    if phase.id != state.get("current_phase"):
        raise CwError("Scope diagnostics require the exact active phase", ErrorCode.INVALID_STATE)
    if not isinstance(content_reference_id, (str, type(None))):
        raise CwError("Scope diagnostic content reference identity is invalid", ErrorCode.USAGE_ERROR, exit_code=2)

    status, status_raw = _status_entries(root)
    project_identity = _project_identity(root, workflow)
    git_identity = _git_identity(root)
    status_sha = sha256_bytes(status_raw)
    hierarchical_roots: tuple[str, ...] = ()
    content_reference: dict[str, Any] | None = None
    if content_reference_id is not None:
        _, content_reference = _verified_content_reference(root, workflow, phase, content_reference_id)
        hierarchical_roots = (str(content_reference["vendor_path"]),)
    residual_paths = sum(
        not any(path == value or path.startswith(value + "/") for value in hierarchical_roots)
        for path in status
    )
    if residual_paths > MAX_INVENTORY_ENTRIES:
        raise CwError(
            "Scope diagnostic exceeds the candidate path inventory limit after verified hierarchical references",
            ErrorCode.PROJECT_SCOPE_VIOLATION,
            details=(
                f"observed={residual_paths} total={len(status)} "
                f"hierarchically_verified={len(status) - residual_paths} limit={MAX_INVENTORY_ENTRIES}"
            ),
        )

    protected_paths: set[str] = set()
    from .initialize import managed_codex_assets
    from .protected_metadata_reconciliation import PROTECTED_PATHS

    protected_project_paths = set(PROTECTED_PATHS)
    generated_protected = managed_codex_assets()
    if protected_metadata_reconciliation_id is not None:
        from .protected_metadata_reconciliation import candidate_metadata_evidence

        protected = candidate_metadata_evidence(
            root, protected_metadata_reconciliation_id, workflow, state, phase,
        )
        protected_paths = {str(item["path"]) for item in protected["entries"]}

    artifact_owners: dict[str, list[str]] = {}
    for candidate_phase in workflow.phases:
        for artifact in candidate_phase.artifacts:
            artifact_owners.setdefault(artifact, []).append(candidate_phase.id)
    rows: list[dict[str, Any]] = []
    expected_hashes: dict[str, tuple[str | None, str | None]] = {}
    for path in sorted(status):
        status_value = status[path]
        if status_value == "!!" or path in phase.artifacts or _scope_matches(path, phase):
            continue
        if any(path == value or path.startswith(value + "/") for value in hierarchical_roots):
            continue
        if path in protected_paths:
            continue

        candidate = root.joinpath(*PurePosixPath(path).parts)
        kind = "unknown"
        observed_sha: str | None = None
        rejection_reason: str | None = None
        try:
            metadata = candidate.lstat()
            if stat.S_ISLNK(metadata.st_mode):
                kind = "symlink"
                rejection_reason = "symbolic_link_not_followed"
            elif stat.S_ISDIR(metadata.st_mode):
                kind = "directory"
                rejection_reason = "directory_status_is_not_a_file_artifact"
            elif stat.S_ISREG(metadata.st_mode):
                kind = "regular_file"
                try:
                    observed_sha, _, _ = _secure_hash(root, path)
                except CwError as exc:
                    rejection_reason = f"observed_content_unavailable:{exc.code.value}"
            else:
                kind = "special_file"
                rejection_reason = "special_file_not_reviewable"
        except FileNotFoundError:
            kind = "missing"
            rejection_reason = "path_is_deleted_or_missing"
        except OSError:
            kind = "unavailable"
            rejection_reason = "path_could_not_be_inspected_safely"

        owners = artifact_owners.get(path, [])
        expected_sha: str | None = None
        expected_source: str | None = None
        for owner in owners:
            cached = expected_hashes.get(path)
            if cached is None or cached[0] is None:
                gate_file = gate_path(root, owner)
                if gate_file.exists() and not gate_file.is_symlink():
                    try:
                        from .gates import validate_gate

                        gate = validate_gate(root, workflow, owner)
                        recorded = gate.get("artifact_hashes", {}).get(path)
                        if isinstance(recorded, str) and SHA256.fullmatch(recorded):
                            expected_hashes[path] = (recorded, f"verified_gate:{owner}")
                    except CwError:
                        expected_hashes[path] = (None, f"gate_unavailable:{owner}")
                else:
                    expected_hashes[path] = (None, None)
            found = expected_hashes.get(path)
            if found and found[0]:
                expected_sha, expected_source = found
                break

        if path in protected_project_paths:
            resource_type = "protected_cw_metadata"
            if path in generated_protected:
                expected_sha = sha256_bytes(generated_protected[path])
                expected_source = "current_core_generator"
            elif path == ".codex/workflow/phases.yaml":
                expected_sha = state.get("workflow_sha256")
                expected_source = "state_workflow_binding"
            treatment = "Inspect protected-metadata reconciliation eligibility; ordinary plan amendment cannot authorize this path."
        elif owners:
            resource_type = "artifact_owned_by_other_phase"
            treatment = "Use the governed cross-phase review-reference amendment if this phase needs read-only review access."
        else:
            resource_type = "ordinary_project_path"
            treatment = "Preserve the file; include it only through a justified, explicitly authorized plan amendment."
        if rejection_reason is None:
            rejection_reason = "path_has_no_artifact_ownership_or_review_rule_in_this_phase"
        rows.append({
            "path": path,
            "resource_type": resource_type,
            "scope_rule": {
                "phase": phase.id,
                "declared_artifact": False,
            "declared_review_paths": list(phase.review_paths),
                "matching_review_paths": [],
            "scope_result": "no_matching_artifact_or_review_rule",
                "hierarchical_reference_id": content_reference_id,
            },
            "observed_state": {"git_status": status_value, "kind": kind},
            "provenance": {
                "source": "local_git_worktree_status",
                "authorship_verified": False,
                "known_artifact_owners": owners,
                "expected_hash_source": expected_source,
            },
            "expected_sha256": expected_sha,
            "observed_sha256": observed_sha,
            "rejection_reason": rejection_reason,
            "possible_treatment": treatment,
        })

    final_status, final_raw = _status_entries(root)
    if final_status != status or sha256_bytes(final_raw) != status_sha or _git_identity(root) != git_identity:
        raise CwError("Project scope changed during diagnostic inspection", ErrorCode.OPERATION_CONFLICT)
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": "cw_project_scope_diagnostic",
        "project_id": workflow.id,
        "repository_root_fingerprint": project_identity["repository_root_fingerprint"],
        "workflow_sha256": workflow_hash(root / ".codex/workflow/phases.yaml"),
        "phase": phase.id,
        "git": {**git_identity, "status_sha256": status_sha},
        "discrepancy_count": len(rows),
        "discrepancies": rows,
        "content_reference": content_reference,
        "authority_effect": "diagnostic_only",
        "evidence_status": "not_a_governance_receipt_or_acceptance_evidence",
        "persisted": False,
        "readiness_granted": False,
        "gate_created": False,
        "acceptance_granted": False,
        "completion_granted": False,
    }


def _scope_may_include_directory(reference: str, phase: Phase) -> bool:
    if not reference:
        return bool(phase.review_paths)
    for pattern in phase.review_paths:
        normalized = pattern.removeprefix("./").rstrip("/")
        if not normalized:
            return True
        if _is_reviewed_path(reference, (normalized,)):
            return True
        if normalized.startswith(reference + "/"):
            return True
        prefix = re.split(r"[*?\[]", normalized, maxsplit=1)[0].rstrip("/")
        if prefix and (prefix == reference or prefix.startswith(reference + "/") or reference.startswith(prefix + "/")):
            return True
    return False


def _candidate_path_status(reference: str, status: dict[str, str]) -> str:
    direct = status.get(reference)
    if direct is not None:
        return direct
    parts = PurePosixPath(reference).parts
    for length in range(len(parts) - 1, 0, -1):
        inherited = status.get(PurePosixPath(*parts[:length]).as_posix())
        if inherited == "!!":
            return inherited
    return "clean"


def _review_scope_files(
    root: Path, phase: Phase, *, hierarchical_roots: tuple[str, ...] = (),
) -> tuple[set[str], int]:
    found: set[str] = set()
    inspected = 0
    if not phase.review_paths:
        return found, inspected
    if os.open not in os.supports_dir_fd or os.listdir not in os.supports_fd or not hasattr(os, "O_NOFOLLOW"):
        raise CwError(
            "Candidate review scope cannot be traversed with no-follow descriptors on this platform",
            ErrorCode.PROJECT_SCOPE_VIOLATION,
        )
    root_fd = os.open(root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | os.O_NOFOLLOW)

    def walk(directory_fd: int, parent: str) -> None:
        nonlocal inspected
        try:
            names = sorted(os.listdir(directory_fd))
        except OSError as exc:
            raise CwError("Candidate review scope cannot be enumerated", ErrorCode.PROJECT_SCOPE_VIOLATION, details=parent or ".") from exc
        for name in names:
            inspected += 1
            if inspected > MAX_INVENTORY_ENTRIES:
                raise CwError("Candidate review scope exceeds the bounded inventory limit", ErrorCode.PROJECT_SCOPE_VIOLATION)
            reference = f"{parent}/{name}" if parent else name
            # Repository and CW metadata are deliberately outside the candidate
            # artifact inventory. Inspect their directory entry without
            # following it first so a replaced symlink cannot make the
            # exclusion an escape hatch. A worktree may represent .git as a
            # regular file; .cw must remain a directory.
            if not parent and name in {".git", ".cw"}:
                try:
                    metadata = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                except OSError as exc:
                    raise CwError("Candidate metadata path changed during inventory", ErrorCode.OPERATION_CONFLICT, details=name) from exc
                if stat.S_ISLNK(metadata.st_mode) or (name == ".cw" and not stat.S_ISDIR(metadata.st_mode)):
                    raise CwError("Candidate metadata path is unsafe", ErrorCode.PROJECT_SCOPE_VIOLATION, details=name)
                continue
            try:
                reference.encode("utf-8")
            except UnicodeEncodeError as exc:
                raise CwError("Candidate path is not valid UTF-8", ErrorCode.PROJECT_SCOPE_VIOLATION) from exc
            _safe_relative(reference, label="Review scope")
            try:
                metadata = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            except OSError as exc:
                raise CwError("Candidate review path changed during inventory", ErrorCode.OPERATION_CONFLICT, details=reference) from exc
            if stat.S_ISLNK(metadata.st_mode):
                if _scope_matches(reference, phase) or _scope_may_include_directory(reference, phase):
                    raise CwError("Review scope contains a symbolic link", ErrorCode.PROJECT_SCOPE_VIOLATION, details=reference)
                continue
            if stat.S_ISDIR(metadata.st_mode):
                if name == ".git" and _scope_may_include_directory(reference, phase):
                    raise CwError(
                        "Review scope contains nested Git metadata",
                        ErrorCode.PROJECT_SCOPE_VIOLATION,
                        details=reference,
                    )
                if name == ".git":
                    continue
                if not _scope_may_include_directory(reference, phase):
                    continue
                try:
                    child = os.open(
                        name,
                        os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | os.O_NOFOLLOW,
                        dir_fd=directory_fd,
                    )
                except OSError as exc:
                    raise CwError("Review scope directory changed during inventory", ErrorCode.OPERATION_CONFLICT, details=reference) from exc
                try:
                    opened = os.fstat(child)
                    if (opened.st_dev, opened.st_ino) != (metadata.st_dev, metadata.st_ino):
                        raise CwError("Review scope directory changed during inventory", ErrorCode.OPERATION_CONFLICT, details=reference)
                    # A governed hierarchical reference accounts for every
                    # descendant itself. Do not materialize those paths in the
                    # flat adoption inventory; the closed adapter still walks
                    # the complete subtree and fails closed on any gap.
                    if reference not in hierarchical_roots:
                        walk(child, reference)
                finally:
                    os.close(child)
            elif stat.S_ISREG(metadata.st_mode) and _scope_matches(reference, phase):
                found.add(reference)
            elif _scope_matches(reference, phase):
                raise CwError("Review scope contains a non-regular file", ErrorCode.PROJECT_SCOPE_VIOLATION, details=reference)

    try:
        walk(root_fd, "")
    finally:
        os.close(root_fd)
    return found, inspected


def _content_reference_ids(inventory: dict[str, Any]) -> tuple[str, ...]:
    """Return the explicitly selected, digest-bound hierarchical reference IDs.

    Absence is the legacy inventory contract. This preserves existing adoption
    hashes and workflow behavior when no reference was selected.
    """
    values = inventory.get("content_references", [])
    if not isinstance(values, list) or len(values) > 1:
        raise CwError("Candidate content reference inventory is invalid", ErrorCode.INTEGRITY_ERROR)
    result: list[str] = []
    for item in values:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("reference_id"), str)
            or not re.fullmatch(r"gcr-[0-9a-f]{64}", item["reference_id"])
        ):
            raise CwError("Candidate content reference identity is invalid", ErrorCode.INTEGRITY_ERROR)
        result.append(item["reference_id"])
    return tuple(result)


def _protected_metadata_reconciliation_id(inventory: dict[str, Any]) -> str | None:
    value = inventory.get("protected_metadata_reconciliation")
    if value is None:
        return None
    if not isinstance(value, dict) or not isinstance(value.get("reconciliation_id"), str):
        raise CwError("Candidate protected metadata reconciliation identity is invalid", ErrorCode.INTEGRITY_ERROR)
    return value["reconciliation_id"]


def _adoption_content_reference_ids(root: Path, receipt: dict[str, Any]) -> tuple[str, ...]:
    proposal = _validate_inventory_shape(root, receipt)
    return _content_reference_ids(proposal["inventory"])


def _adoption_metadata_reconciliation_id(root: Path, receipt: dict[str, Any]) -> str | None:
    proposal = _validate_inventory_shape(root, receipt)
    return _protected_metadata_reconciliation_id(proposal["inventory"])


def _load_current_content_reference(
    root: Path,
    workflow: Workflow,
    phase: Phase,
    reference_id: str,
) -> dict[str, Any]:
    from cw.core.governed_content_references import (
        load_current_governed_content_reference,
    )

    revision_id, revision_sha256 = active_revision(root, load_state(root), workflow)
    scope = {
        "artifacts": sorted(set(phase.artifacts)),
        "review_paths": sorted(set(phase.review_paths)),
    }
    reference = load_current_governed_content_reference(
        root,
        reference_id,
        project_id=workflow.id,
        phase_id=phase.id,
        workflow_sha256=workflow_hash(root / ".codex/workflow/phases.yaml"),
        plan_revision_id=revision_id,
        plan_revision_sha256=revision_sha256,
        completion_contract_sha256=contract_hash(workflow.completion_target) if workflow.completion_target else None,
        scope=scope,
    )
    vendor_path = str(reference["reference_document"]["vendor_path"])
    for artifact in phase.artifacts:
        if artifact == vendor_path or artifact.startswith(vendor_path + "/") or vendor_path.startswith(artifact.rstrip("/") + "/"):
            raise CwError("Hierarchical content reference overlaps a declared artifact", ErrorCode.PROJECT_SCOPE_VIOLATION, details=vendor_path)
    return reference


def _verified_content_reference(
    root: Path,
    workflow: Workflow,
    phase: Phase,
    reference_id: str,
    *,
    file_digest_sink: Callable[[str, str], None] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Verify one exact, current Cargo reference without granting trust or authority."""
    from cw.checks.cargo_vendor_inventory import verify_cargo_vendor_snapshot
    from cw.core.content_inventory import InventoryReferenceEntry

    reference = _load_current_content_reference(root, workflow, phase, reference_id)
    document = reference["reference_document"]
    vendor_path = str(document["vendor_path"])
    from cw.core.review_content_policy import (
        hierarchical_rule_for_reference,
        review_content_policy_sha256,
    )

    hierarchical_rule = hierarchical_rule_for_reference(
        phase.review_content_policy, vendor_path=vendor_path, reference_kind="cargo-vendor",
    )
    entries = [
        InventoryReferenceEntry(**item) for item in reference["expected_entries"]
    ]
    evidence = verify_cargo_vendor_snapshot(
        root,
        reference=document,
        expected_reference_sha256=str(document.get("reference_sha256", "")),
        expected_entries=entries,
        file_digest_sink=file_digest_sink,
    )
    if evidence.get("status") != "COMPLETE":
        diagnostic = ", ".join(str(item) for item in evidence.get("diagnostics", []))[:1024]
        raise CwError(
            "Governed Cargo content reference does not match the candidate",
            ErrorCode.REVIEW_EVIDENCE_UNAVAILABLE,
            "Inspect the current reference and candidate; unknown, unsupported, or incomplete evidence blocks adoption.",
            details=diagnostic or str(evidence.get("status", "UNKNOWN")),
        )
    tree = evidence.get("vendor_inventory")
    if not isinstance(tree, dict) or tree.get("status") != "COMPLETE":
        raise CwError("Governed hierarchical content inventory is incomplete", ErrorCode.REVIEW_EVIDENCE_UNAVAILABLE)
    file_entries = [item for item in entries if item.kind == "file"]
    review_bytes = sum(item.size_bytes for item in file_entries)
    if hierarchical_rule is None and any(item.size_bytes > MAX_ARTIFACT_BYTES for item in file_entries):
        raise CwError("Referenced file exceeds the semantic review per-file limit", ErrorCode.REVIEW_EVIDENCE_UNAVAILABLE)
    summary = {
        "reference_id": reference_id,
        "reference_record_sha256": reference["record_sha256"],
        "reference_receipt_sha256": reference["receipt"]["receipt_sha256"],
        "reference_sha256": reference["reference_sha256"],
        "reference_manifest_sha256": f"sha256:{document['vendor_manifest_sha256']}",
        "vendor_path": vendor_path,
        "inventory_status": evidence["status"],
        "root_sha256": f"sha256:{tree['root']['sha256']}",
        "entry_count": tree["observed"]["entry_count"],
        "file_count": tree["observed"]["file_count"],
        "directory_count": tree["observed"]["directory_count"],
        "review_file_bytes": review_bytes,
        "comparison": tree["comparison"],
        "authorization": "EXACT_GOVERNED_REFERENCE",
        "authenticity": evidence["trust"]["authenticity"],
        "provenance": evidence["trust"]["provenance"],
        "offline_closure": evidence["trust"]["offline_closure"],
        "authority_effect": "none",
    }
    if phase.review_content_policy is not None:
        summary["review_representation"] = (
            "governed-hierarchical" if hierarchical_rule is not None else "individual"
        )
        summary["reference_kind"] = "cargo-vendor"
        summary["review_content_policy_sha256"] = review_content_policy_sha256(
            phase.review_content_policy,
        )
    return reference, summary


def _project_identity(root: Path, workflow: Workflow) -> dict[str, str]:
    project = _secure_json(root, ".cw/project.json")
    if not isinstance(project, dict) or project.get("project_id") != workflow.id:
        raise CwError("Candidate project identity does not match the workflow", ErrorCode.WORKFLOW_PROJECT_MISMATCH)
    fingerprint = project.get("repository_root_fingerprint")
    if not isinstance(fingerprint, str) or not re.fullmatch(r"[0-9a-f]{64}", fingerprint):
        raise CwError("Candidate repository identity is unavailable", ErrorCode.WORKFLOW_PROJECT_MISMATCH)
    environment = dict(os.environ)
    for key in tuple(environment):
        if key.startswith("GIT_"):
            environment.pop(key, None)
    try:
        identity = subprocess.run(
            ["git", "-C", str(root), "config", "--local", "--get", "cw.repository-id"],
            cwd=root, env=environment, stdin=subprocess.DEVNULL, capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=5, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CwError("Candidate repository identity cannot be verified", ErrorCode.WORKFLOW_PROJECT_MISMATCH) from exc
    repository_id = identity.stdout.strip()
    expected = hashlib.sha256(f"cw-repository\0{repository_id}".encode()).hexdigest()
    if identity.returncode != 0 or not repository_id or expected != fingerprint:
        raise CwError("Candidate repository identity does not match its Git repository", ErrorCode.WORKFLOW_PROJECT_MISMATCH)
    return {"project_id": workflow.id, "repository_root_fingerprint": fingerprint}


def build_candidate_inventory(
    root: Path,
    workflow: Workflow,
    state: dict[str, Any],
    phase: Phase,
    *,
    content_reference_ids: tuple[str, ...] = (),
    protected_metadata_reconciliation_id: str | None = None,
    content_file_digest_sink: Callable[[str, str], None] | None = None,
) -> dict[str, Any]:
    """Build a bounded candidate inventory; hashes identify bytes, not authorship."""
    if not isinstance(content_reference_ids, tuple) or len(content_reference_ids) > 1:
        raise CwError("Candidate adoption accepts at most one exact hierarchical content reference", ErrorCode.USAGE_ERROR)
    canonical_root = root.resolve(strict=True)
    if canonical_root != root or root.is_symlink():
        raise CwError("Candidate project root must be canonical and non-linked", ErrorCode.PROJECT_SCOPE_VIOLATION)
    workflow_path = root / ".codex/workflow/phases.yaml"
    workflow_sha = workflow_hash(workflow_path)
    revision_id, revision_sha = active_revision(root, state, workflow)
    project_identity = _project_identity(root, workflow)
    git_identity = _git_identity(root)
    status, status_bytes = _status_entries(root)
    status_digest = sha256_bytes(status_bytes)
    protected_metadata_evidence = None
    if protected_metadata_reconciliation_id is not None:
        from .protected_metadata_reconciliation import candidate_metadata_evidence

        protected_metadata_evidence = candidate_metadata_evidence(
            root, protected_metadata_reconciliation_id, workflow, state, phase,
        )
    for value in (*phase.artifacts, *phase.review_paths):
        _safe_relative(value.rstrip("/"), label="Approved phase scope")
    reference_summaries: list[dict[str, Any]] = []
    hierarchical_roots: tuple[str, ...] = ()
    referenced_file_bytes = 0
    referenced_file_count = 0
    from cw.core.review_content_policy import (
        has_hierarchical_rules,
        validate_review_content_policy,
    )

    try:
        validate_review_content_policy(phase.review_content_policy, phase.review_paths)
    except ValueError as exc:
        raise CwError(
            "Approved review content policy is invalid",
            ErrorCode.REVIEW_EVIDENCE_UNAVAILABLE,
            details=str(exc),
        ) from exc

    hierarchical_rule_count = sum(
        rule["mode"] == "governed-hierarchical"
        for rule in (phase.review_content_policy or {}).get("rules", [])
    )
    if hierarchical_rule_count > 1:
        raise CwError(
            "This candidate inventory supports one governed hierarchical reference per phase",
            ErrorCode.REVIEW_EVIDENCE_UNAVAILABLE,
        )

    if has_hierarchical_rules(phase.review_content_policy) and not content_reference_ids:
        raise CwError(
            "The approved review content policy requires its exact governed reference",
            ErrorCode.REVIEW_EVIDENCE_UNAVAILABLE,
        )
    if content_reference_ids:
        _, summary = _verified_content_reference(
            root, workflow, phase, content_reference_ids[0],
            file_digest_sink=content_file_digest_sink,
        )
        reference_summaries.append(summary)
        hierarchical_roots = (str(summary["vendor_path"]),)
        referenced_file_bytes = int(summary["review_file_bytes"])
        referenced_file_count = int(summary["file_count"])
        if has_hierarchical_rules(phase.review_content_policy) and summary.get("review_representation") != "governed-hierarchical":
            raise CwError(
                "Selected governed reference does not satisfy the approved review content policy",
                ErrorCode.REVIEW_EVIDENCE_UNAVAILABLE,
            )
    scoped_files, inspected_entries = _review_scope_files(
        root, phase, hierarchical_roots=hierarchical_roots,
    )
    file_paths = scoped_files | set(phase.artifacts)
    status_paths = sorted(path for path in status if not path.startswith(".cw/"))
    outside_scope = [
        path for path in status_paths
        if status[path] != "!!"
        and path not in phase.artifacts
        and not _scope_matches(path, phase)
        and not any(path == value or path.startswith(value + "/") for value in hierarchical_roots)
        and not (
            protected_metadata_evidence is not None
            and path in {item["path"] for item in protected_metadata_evidence["entries"]}
        )
    ]
    if outside_scope:
        raise CwError(
            "Candidate has changed files outside the approved phase scope",
            ErrorCode.PROJECT_SCOPE_VIOLATION,
            "Use the governed plan amendment before adopting additional work.",
            details=f"{len(outside_scope)} changed paths remain outside approved scope; sample (up to 40): "
            + ", ".join(outside_scope[:40]),
        )
    flat_status_paths = [
        path for path in status_paths
        if not any(path == value or path.startswith(value + "/") for value in hierarchical_roots)
    ]
    records: list[dict[str, Any]] = []
    total_bytes = 0
    for reference in sorted(file_paths | {path for path in flat_status_paths if _scope_matches(path, phase)}):
        if reference in status and status[reference] == "!!":
            # Ignored files remain visible and are included when they match the
            # reviewed scope; ignore rules are never used as a security filter.
            pass
        candidate = root.joinpath(*PurePosixPath(reference).parts)
        try:
            metadata = candidate.lstat()
        except FileNotFoundError:
            if reference in phase.artifacts or status.get(reference, "").find("D") >= 0:
                records.append({
                    "path": reference, "kind": "missing", "status": status.get(reference, "missing"),
                    "sha256": None, "size_bytes": 0, "mode": None,
                    "declared_artifact": reference in phase.artifacts,
                })
                continue
            raise CwError("Candidate path disappeared during inventory", ErrorCode.OPERATION_CONFLICT, details=reference)
        except OSError as exc:
            raise CwError("Candidate path cannot be inspected", ErrorCode.PROJECT_SCOPE_VIOLATION, details=reference) from exc
        if stat.S_ISLNK(metadata.st_mode):
            raise CwError("Candidate inventory refuses symbolic links", ErrorCode.PROJECT_SCOPE_VIOLATION, details=reference)
        if stat.S_ISDIR(metadata.st_mode) and reference not in phase.artifacts:
            # Git may report one ignored directory instead of each ignored
            # descendant. The descriptor walk inventories matching files;
            # directory status entries are not candidate artifacts.
            continue
        if not stat.S_ISREG(metadata.st_mode):
            raise CwError("Candidate inventory requires regular files", ErrorCode.PROJECT_SCOPE_VIOLATION, details=reference)
        digest, size, mode = _secure_hash(root, reference)
        total_bytes += size
        if total_bytes > MAX_BUNDLE_ARTIFACT_BYTES:
            raise CwError("Candidate inventory exceeds the semantic review bundle limit", ErrorCode.REVIEW_EVIDENCE_UNAVAILABLE)
        records.append({
            "path": reference,
            "kind": "declared_artifact" if reference in phase.artifacts else "review_scope_file",
            "status": _candidate_path_status(reference, status),
            "sha256": digest,
            "size_bytes": size,
            "mode": mode,
            "declared_artifact": reference in phase.artifacts,
        })
        if len(records) > MAX_INVENTORY_ENTRIES:
            raise CwError("Candidate file inventory exceeds its entry limit", ErrorCode.PROJECT_SCOPE_VIOLATION)
    hierarchical_semantic_bytes = (
        0
        if reference_summaries and reference_summaries[0].get("review_representation") == "governed-hierarchical"
        else referenced_file_bytes
    )
    if total_bytes + hierarchical_semantic_bytes > MAX_BUNDLE_ARTIFACT_BYTES:
        raise CwError(
            "Candidate exceeds the semantic review content budget, including hierarchical references",
            ErrorCode.REVIEW_EVIDENCE_UNAVAILABLE,
        )
    if hierarchical_roots:
        final_status, final_status_bytes = _status_entries(root)
        if sha256_bytes(final_status_bytes) != status_digest or final_status != status:
            raise CwError("Candidate Git status changed during hierarchical inventory", ErrorCode.OPERATION_CONFLICT)
    if _git_index_sha256(root) != git_identity["index_sha256"]:
        raise CwError("Candidate Git index changed during inventory", ErrorCode.OPERATION_CONFLICT)
    present_artifacts = {item["path"] for item in records if item["declared_artifact"] and item["sha256"] is not None}
    missing_artifacts = sorted(set(phase.artifacts) - present_artifacts)
    completion_sha = contract_hash(workflow.completion_target) if workflow.completion_target else None
    inventory = {
        "schema_version": SCHEMA_VERSION,
        "kind": "cw_artifact_candidate_inventory",
        "project": project_identity,
        "workflow_id": workflow.id,
        "workflow_sha256": workflow_sha,
        "phase": phase.id,
        "plan_revision_id": revision_id,
        "plan_revision_sha256": revision_sha,
        "completion_contract_sha256": completion_sha,
        "declared_artifacts": list(phase.artifacts),
        "review_paths": list(phase.review_paths),
        "git": {
            **git_identity,
            "status_sha256": status_digest,
            "status_entries": [
                {"path": path, "index_and_worktree": status[path]}
                for path in sorted(status)
            ],
        },
        "files": records,
        "missing_artifacts": missing_artifacts,
        "additional_review_files": [item["path"] for item in records if not item["declared_artifact"]],
        "out_of_scope_changes": [],
        "limits": {
            "max_entries": MAX_INVENTORY_ENTRIES,
            "max_file_bytes": MAX_ARTIFACT_BYTES,
            "max_total_review_bytes": MAX_BUNDLE_ARTIFACT_BYTES,
            "directory_entries_inspected": inspected_entries,
            "git_status_bytes": len(status_bytes),
        },
        "provenance": {
            "source": "local_git_worktree",
            "authorship_verified": False,
            "hash_claim": "content byte identity only",
        },
    }
    if phase.review_content_policy is not None:
        from cw.core.review_content_policy import review_content_policy_sha256

        inventory["review_content_policy"] = phase.review_content_policy
        inventory["review_content_policy_sha256"] = review_content_policy_sha256(
            phase.review_content_policy,
        )
    if reference_summaries:
        inventory["content_references"] = reference_summaries
        inventory["limits"].update({
            "max_hierarchical_reference_entries": 100_000,
            "hierarchical_entries_inspected": sum(
                int(item["entry_count"]) for item in reference_summaries
            ),
            "hierarchical_review_files": referenced_file_count,
            "hierarchical_review_bytes": referenced_file_bytes,
            "max_semantic_review_bytes": MAX_BUNDLE_ARTIFACT_BYTES,
        })
        if phase.review_content_policy is not None:
            inventory["limits"]["hierarchical_semantic_content_bytes"] = hierarchical_semantic_bytes
    if protected_metadata_evidence is not None:
        inventory["protected_metadata_reconciliation"] = protected_metadata_evidence
    return {**inventory, "inventory_sha256": sha256_bytes(_canonical(inventory))}


def _check_eligibility(root: Path, workflow: Workflow, state: dict[str, Any], phase: Phase) -> None:
    validate_state(root, state, workflow)
    if workflow.status != "APPROVED":
        raise CwError("Artifact adoption requires an approved plan", ErrorCode.INVALID_STATE)
    if state.get("current_phase") != phase.id:
        raise CwError("Artifact adoption must target the current phase", ErrorCode.INVALID_STATE)
    try:
        status = WorkflowState(str(state.get("status")))
    except ValueError as exc:
        raise CwError("Workflow state is invalid for candidate adoption", ErrorCode.INVALID_STATE) from exc
    if status not in {
        WorkflowState.READY,
        WorkflowState.IN_PROGRESS,
        WorkflowState.REVISION_REQUIRED,
        WorkflowState.ERROR,
    }:
        raise CwError("Workflow state is not eligible for candidate adoption", ErrorCode.INVALID_STATE)
    if status is WorkflowState.ERROR and state.get("infrastructure_error") is not None:
        raise CwError(
            "Candidate adoption cannot reconcile an unresolved infrastructure operation",
            ErrorCode.INVALID_STATE,
            "Reconcile the operation through its supported recovery path first.",
        )
    for path, label in (
        (session_path(root), "Implementer session"),
        (readiness_path(root), "Readiness"),
        (root / ".cw/runtime/active-run.json", "Active run"),
        (root / ".cw/runtime/plan-amend-transaction.json", "Plan amendment transaction"),
        (root / ".cw/runtime/plan-rebaseline-transaction.json", "Plan rebaseline transaction"),
        (root / ".cw/runtime/rebaseline-recovery-transaction.json", "Rebaseline recovery transaction"),
        (root / ".cw/runtime/session-disposition-transaction.json", "Session disposition transaction"),
        (root / ".cw/runtime/protected-metadata-reconciliation-transaction.json", "Protected metadata reconciliation transaction"),
        (root / ADOPTION_TRANSACTION, "Candidate adoption transaction"),
    ):
        if path.exists() or path.is_symlink():
            raise CwError(f"Candidate adoption is blocked by {label}", ErrorCode.LOCKED, details=path.relative_to(root).as_posix())
    if gate_path(root, phase.id).exists() or gate_path(root, phase.id).is_symlink():
        raise CwError("A gated phase cannot adopt another candidate", ErrorCode.INVALID_GATE)
    if not isinstance(state.get("history"), list):
        raise CwError("Workflow history is invalid", ErrorCode.INVALID_STATE)


def _make_proposal(
    root: Path,
    workflow: Workflow,
    state: dict[str, Any],
    phase: Phase,
    inventory: dict[str, Any],
    reason: str,
    operator: str,
    *,
    created_at: str | None = None,
) -> dict[str, Any]:
    if not reason.strip() or len(reason.encode("utf-8")) > 4096:
        raise CwError("Candidate adoption requires a bounded reason", ErrorCode.USAGE_ERROR, exit_code=2)
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", operator):
        raise CwError("Candidate adoption operator identity is invalid", ErrorCode.AUTHORIZATION_REQUIRED)
    workflow_sha = workflow_hash(root / ".codex/workflow/phases.yaml")
    state_sha = sha256_file(root / ".cw/state.json")
    missing = list(inventory["missing_artifacts"])
    compatibility = "PARTIAL" if missing else "COMPATIBLE"
    body: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "kind": "artifact_candidate_adoption_proposal",
        "proposal_id": "",
        "proposal_sha256": "",
        "project_id": workflow.id,
        "phase": phase.id,
        "expected_status": state.get("status"),
        "expected_workflow_sha256": workflow_sha,
        "expected_state_sha256": state_sha,
        "plan_revision_id": inventory["plan_revision_id"],
        "plan_revision_sha256": inventory["plan_revision_sha256"],
        "completion_contract_sha256": inventory["completion_contract_sha256"],
        "inventory": inventory,
        "inventory_sha256": inventory["inventory_sha256"],
        "compatibility": compatibility,
        "missing_artifacts": missing,
        "continuation": "validate" if not missing else "focused_implementation",
        "evidence_policy": {
            "reused": [],
            "historical_evidence_preserved": True,
            "historical_readiness_review_and_gates_transferred": False,
            "reason": "Existing readiness and verification receipts do not prove the current candidate and environment together; deterministic validation and independent review are required.",
        },
        "authorization_required": True,
        "adoption_is_quality_approval": False,
        "gate_created": False,
        "reason": reason.strip(),
        "operator": operator,
        "created_at": created_at or utc_now(),
    }
    # Proposal identity is derived from all semantic fields and excludes both
    # identity fields to avoid a circular digest.
    body["proposal_sha256"] = _proposal_digest(body)
    body["proposal_id"] = "ca-" + body["proposal_sha256"].removeprefix("sha256:")
    return body


def _proposal_path(root: Path, proposal_id: str) -> Path:
    if ADOPTION_ID.fullmatch(proposal_id) is None:
        raise CwError("Candidate adoption proposal ID is invalid", ErrorCode.INTEGRITY_ERROR)
    directory = safe_directory(root / ADOPTION_PROPOSALS, ADOPTION_PROPOSALS)
    path = directory / f"{proposal_id}.json"
    safe_file(path, f"{ADOPTION_PROPOSALS}/{proposal_id}.json", required=True)
    return path


def _validate_proposal(root: Path, proposal_id: str) -> dict[str, Any]:
    path = _proposal_path(root, proposal_id)
    payload = _secure_json(root, path.relative_to(root).as_posix())
    required = {
        "schema_version", "kind", "proposal_id", "proposal_sha256", "project_id", "phase",
        "expected_status", "expected_workflow_sha256", "expected_state_sha256",
        "plan_revision_id", "plan_revision_sha256", "completion_contract_sha256",
        "inventory", "inventory_sha256", "compatibility", "missing_artifacts", "continuation",
        "evidence_policy", "authorization_required", "adoption_is_quality_approval", "gate_created",
        "reason", "operator", "created_at",
    }
    if (
        not isinstance(payload, dict) or set(payload) != required
        or isinstance(payload.get("schema_version"), bool)
        or payload.get("schema_version") != SCHEMA_VERSION
        or payload.get("kind") != "artifact_candidate_adoption_proposal"
        or payload.get("proposal_id") != proposal_id
        or payload.get("proposal_sha256") != _proposal_digest(payload)
        or proposal_id != "ca-" + payload["proposal_sha256"].removeprefix("sha256:")
        or not isinstance(payload.get("inventory"), dict)
        or payload["inventory"].get("inventory_sha256") != payload.get("inventory_sha256")
        or payload.get("compatibility") not in {"COMPATIBLE", "PARTIAL"}
        or not isinstance(payload.get("missing_artifacts"), list)
        or payload.get("continuation") != ("focused_implementation" if payload["missing_artifacts"] else "validate")
        or payload.get("adoption_is_quality_approval") is not False
        or payload.get("gate_created") is not False
        or payload.get("authorization_required") is not True
        or not isinstance(payload.get("reason"), str) or not payload["reason"].strip()
        or len(payload["reason"].encode("utf-8")) > 4096
        or not isinstance(payload.get("operator"), str)
        or re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", payload["operator"]) is None
        or not isinstance(payload.get("created_at"), str) or not payload["created_at"]
    ):
        raise CwError("Candidate adoption proposal integrity check failed", ErrorCode.INTEGRITY_ERROR)
    body = {key: value for key, value in payload["inventory"].items() if key != "inventory_sha256"}
    if sha256_bytes(_canonical(body)) != payload["inventory_sha256"]:
        raise CwError("Candidate adoption inventory integrity check failed", ErrorCode.INTEGRITY_ERROR)
    inventory = payload["inventory"]
    metadata_reconciliation = inventory.get("protected_metadata_reconciliation")
    if metadata_reconciliation is not None:
        metadata_paths = (
            ".codex/hooks.json",
            ".codex/hooks/phase_gate.py",
            ".codex/prompts/reviewer.md",
            ".codex/schemas/phase-review.schema.json",
            ".codex/schemas/ready-for-review.schema.json",
            ".codex/workflow/phases.yaml",
        )
        if (
            not isinstance(metadata_reconciliation, dict)
            or set(metadata_reconciliation) != {
                "reconciliation_id", "receipt_sha256", "metadata_sha256", "entries", "authority_effect",
            }
            or not isinstance(metadata_reconciliation.get("reconciliation_id"), str)
            or re.fullmatch(r"pmr-[0-9a-f]{64}", metadata_reconciliation["reconciliation_id"]) is None
            or any(
                not isinstance(metadata_reconciliation.get(key), str)
                or SHA256.fullmatch(metadata_reconciliation[key]) is None
                for key in ("receipt_sha256", "metadata_sha256")
            )
            or metadata_reconciliation.get("authority_effect") != "inventory_only"
            or not isinstance(metadata_reconciliation.get("entries"), list)
            or [item.get("path") for item in metadata_reconciliation["entries"] if isinstance(item, dict)] != list(metadata_paths)
            or not all(isinstance(item, dict) for item in metadata_reconciliation["entries"])
            or any(
                set(item) != {"path", "classification", "historical_writer", "observed_sha256"}
                or item.get("classification") != (
                    "active_governed_workflow" if item.get("path") == ".codex/workflow/phases.yaml"
                    else "current_core_generator_equivalent"
                )
                or item.get("historical_writer") != (
                    "governed_revision_and_audited_backup" if item.get("path") == ".codex/workflow/phases.yaml"
                    else "not_attested"
                )
                or not isinstance(item.get("observed_sha256"), str)
                or SHA256.fullmatch(item["observed_sha256"]) is None
                for item in metadata_reconciliation["entries"]
            )
        ):
            raise CwError("Candidate protected metadata reconciliation evidence is invalid", ErrorCode.INTEGRITY_ERROR)
    review_policy = inventory.get("review_content_policy")
    if review_policy is not None:
        from cw.core.review_content_policy import (
            has_hierarchical_rules,
            review_content_policy_sha256,
            validate_review_content_policy,
        )

        review_paths = inventory.get("review_paths")
        if not isinstance(review_paths, list) or not all(isinstance(item, str) for item in review_paths):
            raise CwError("Candidate adoption review scope is invalid", ErrorCode.INTEGRITY_ERROR)
        try:
            validate_review_content_policy(review_policy, tuple(review_paths))
        except (TypeError, ValueError) as exc:
            raise CwError(
                "Candidate adoption review content policy is invalid",
                ErrorCode.INTEGRITY_ERROR,
            ) from exc
        hierarchical_count = sum(
            rule["mode"] == "governed-hierarchical" for rule in review_policy["rules"]
        )
        if hierarchical_count > 1 or (has_hierarchical_rules(review_policy) and not inventory.get("content_references")):
            raise CwError("Candidate adoption is missing its authorized hierarchical reference", ErrorCode.INTEGRITY_ERROR)
        expected_policy_hash = review_content_policy_sha256(review_policy)
        if inventory.get("review_content_policy_sha256") != expected_policy_hash:
            raise CwError("Candidate adoption review content policy identity is invalid", ErrorCode.INTEGRITY_ERROR)
    else:
        expected_policy_hash = None
        if "review_content_policy_sha256" in inventory:
            raise CwError("Candidate adoption has a policy digest without its policy", ErrorCode.INTEGRITY_ERROR)
    if "content_references" in inventory:
        reference_ids = _content_reference_ids(inventory)
        expected_reference_fields = {
            "reference_id", "reference_record_sha256", "reference_receipt_sha256",
            "reference_sha256", "reference_manifest_sha256", "vendor_path",
            "inventory_status", "root_sha256", "entry_count", "file_count",
            "directory_count", "review_file_bytes", "comparison", "authorization",
            "authenticity", "provenance", "offline_closure", "authority_effect",
        }
        if review_policy is not None:
            from cw.core.review_content_policy import hierarchical_rule_for_reference

            expected_reference_fields |= {
                "reference_kind", "review_representation", "review_content_policy_sha256",
            }
        if len(reference_ids) != len(inventory["content_references"]) or any(
            set(item) != expected_reference_fields
            or item.get("inventory_status") != "COMPLETE"
            or item.get("authorization") != "EXACT_GOVERNED_REFERENCE"
            or item.get("authority_effect") != "none"
            or not isinstance(item.get("vendor_path"), str)
            or not isinstance(item.get("comparison"), dict)
            or any(
                isinstance(item.get(key), bool) or not isinstance(item.get(key), int) or item[key] < 0
                for key in ("entry_count", "file_count", "directory_count", "review_file_bytes")
            )
            or item.get("authenticity") != "NOT_ASSESSED"
            or item.get("provenance") != "NOT_ASSESSED"
            or item.get("offline_closure") != "UNKNOWN"
            or (
                expected_policy_hash is not None
                and (
                    item.get("reference_kind") != "cargo-vendor"
                    or item.get("review_content_policy_sha256") != expected_policy_hash
                    or item.get("review_representation") != (
                        "governed-hierarchical"
                        if hierarchical_rule_for_reference(
                            review_policy,
                            vendor_path=str(item.get("vendor_path", "")),
                            reference_kind="cargo-vendor",
                        ) is not None
                        else "individual"
                    )
                )
            )
            or any(
                not isinstance(item.get(key), str) or SHA256.fullmatch(item[key]) is None
                for key in (
                    "reference_record_sha256", "reference_receipt_sha256", "reference_sha256",
                    "reference_manifest_sha256", "root_sha256",
                )
            )
            for item in inventory["content_references"]
        ):
            raise CwError("Candidate hierarchical content reference evidence is invalid", ErrorCode.INTEGRITY_ERROR)
    if review_policy is not None:
        from cw.core.review_content_policy import has_hierarchical_rules

        if has_hierarchical_rules(review_policy):
            references = inventory.get("content_references")
            hierarchical_count = sum(
                rule["mode"] == "governed-hierarchical" for rule in review_policy["rules"]
            )
            if (
                not isinstance(references, list)
                or len(references) != hierarchical_count
                or any(
                    not isinstance(item, dict)
                    or item.get("review_representation") != "governed-hierarchical"
                    for item in references
                )
            ):
                raise CwError(
                    "Candidate adoption does not bind every authorized hierarchical review path",
                    ErrorCode.INTEGRITY_ERROR,
                )
    if (
        inventory.get("kind") != "cw_artifact_candidate_inventory"
        or inventory.get("workflow_id") != payload["project_id"]
        or inventory.get("phase") != payload["phase"]
        or inventory.get("plan_revision_id") != payload["plan_revision_id"]
        or inventory.get("plan_revision_sha256") != payload["plan_revision_sha256"]
        or inventory.get("completion_contract_sha256") != payload["completion_contract_sha256"]
        or not isinstance(inventory.get("files"), list)
        or not isinstance(inventory.get("declared_artifacts"), list)
        or not isinstance(inventory.get("review_paths"), list)
        or payload["missing_artifacts"] != inventory.get("missing_artifacts")
        or payload["compatibility"] != ("PARTIAL" if payload["missing_artifacts"] else "COMPATIBLE")
        or not all(isinstance(value, str) and SHA256.fullmatch(value) for value in (
            payload.get("expected_workflow_sha256"), payload.get("expected_state_sha256"),
            payload.get("plan_revision_sha256"), payload.get("inventory_sha256"),
        ))
        or (payload.get("completion_contract_sha256") is not None and (
            not isinstance(payload["completion_contract_sha256"], str)
            or SHA256.fullmatch(payload["completion_contract_sha256"]) is None
        ))
    ):
        raise CwError("Candidate adoption proposal contract is invalid", ErrorCode.INTEGRITY_ERROR)
    return payload


def _current_preflight(root: Path, workflow: Workflow, phase: Phase) -> None:
    from cw.core.preflight import require_preflight

    require_preflight(root, workflow, operation="validate", phase_id=phase.id)


def _current_inventory_for_proposal(root: Path, proposal: dict[str, Any]) -> tuple[Workflow, dict[str, Any], Phase, dict[str, Any]]:
    from cw.core.workflow import load_workflow

    workflow = load_workflow(root)
    state = load_state(root)
    validate_state(root, state, workflow)
    try:
        phase = workflow.phase(str(proposal["phase"]))
    except KeyError as exc:
        raise CwError("Candidate proposal phase no longer exists", ErrorCode.OPERATION_CONFLICT) from exc
    _check_eligibility(root, workflow, state, phase)
    if (
        workflow_hash(root / ".codex/workflow/phases.yaml") != proposal["expected_workflow_sha256"]
        or sha256_file(root / ".cw/state.json") != proposal["expected_state_sha256"]
        or workflow.id != proposal["project_id"]
        or state.get("status") != proposal["expected_status"]
    ):
        raise CwError("Workflow or state changed since the candidate proposal", ErrorCode.OPERATION_CONFLICT)
    inventory = build_candidate_inventory(
        root, workflow, state, phase,
        content_reference_ids=_content_reference_ids(proposal["inventory"]),
        protected_metadata_reconciliation_id=_protected_metadata_reconciliation_id(proposal["inventory"]),
    )
    if (
        inventory["inventory_sha256"] != proposal["inventory_sha256"]
        or inventory["plan_revision_id"] != proposal["plan_revision_id"]
        or inventory["plan_revision_sha256"] != proposal["plan_revision_sha256"]
        or inventory["completion_contract_sha256"] != proposal["completion_contract_sha256"]
    ):
        raise CwError("Candidate content or authorized plan changed since proposal", ErrorCode.OPERATION_CONFLICT)
    return workflow, state, phase, inventory


def prepare_candidate_adoption(
    root: Path, workflow: Workflow, state: dict[str, Any], phase: Phase,
    reason: str, *, operator: str = "local-operator", content_reference_id: str | None = None,
    protected_metadata_reconciliation_id: str | None = None,
) -> dict[str, Any]:
    _check_eligibility(root, workflow, state, phase)
    reference_ids = () if content_reference_id is None else (content_reference_id,)
    inventory = build_candidate_inventory(
        root, workflow, state, phase, content_reference_ids=reference_ids,
        protected_metadata_reconciliation_id=protected_metadata_reconciliation_id,
    )
    return _make_proposal(root, workflow, state, phase, inventory, reason, operator)


def create_candidate_adoption_proposal(
    root: Path, workflow: Workflow, state: dict[str, Any], phase: Phase,
    reason: str, *, operator: str = "local-operator", content_reference_id: str | None = None,
    protected_metadata_reconciliation_id: str | None = None,
) -> dict[str, Any]:
    expected_state_sha = sha256_file(root / ".cw/state.json")
    expected_workflow_sha = workflow_hash(root / ".codex/workflow/phases.yaml")
    with operation_lock(root, "candidate-adoption-propose"):
        from cw.core.workflow import load_workflow

        current_state = load_state(root)
        current_workflow = load_workflow(root)
        validate_state(root, current_state, current_workflow)
        if (
            sha256_file(root / ".cw/state.json") != expected_state_sha
            or workflow_hash(root / ".codex/workflow/phases.yaml") != expected_workflow_sha
        ):
            raise CwError("Workflow state changed during proposal creation", ErrorCode.OPERATION_CONFLICT)
        current_phase = current_workflow.phase(phase.id)
        proposal = prepare_candidate_adoption(
            root, current_workflow, current_state, current_phase, reason,
            operator=operator, content_reference_id=content_reference_id,
            protected_metadata_reconciliation_id=protected_metadata_reconciliation_id,
        )
        directory = safe_directory(root / ADOPTION_PROPOSALS, ADOPTION_PROPOSALS, create=True)
        path = directory / f"{proposal['proposal_id']}.json"
        if path.exists() or path.is_symlink():
            existing = _validate_proposal(root, proposal["proposal_id"])
            if existing != proposal:
                raise CwError("Candidate adoption proposal identity collision", ErrorCode.INTEGRITY_ERROR)
        else:
            atomic_json_new(path, proposal)
        return _public_proposal(proposal) | {
            "proposal_reference": path.relative_to(root).as_posix(), "persisted": True,
        }


def _public_proposal(proposal: dict[str, Any]) -> dict[str, Any]:
    return {
        **proposal,
        "status": "PENDING",
        "approval_required": True,
        "automatic_approval": False,
        "next_action": "Inspect this exact candidate inventory and authorize its proposal SHA-256 to adopt it.",
    }


def show_candidate_adoption_proposal(root: Path, proposal_id: str) -> dict[str, Any]:
    proposal = _validate_proposal(root, proposal_id)
    stale_reasons: list[str] = []
    try:
        _, _, _, inventory = _current_inventory_for_proposal(root, proposal)
        if inventory["inventory_sha256"] != proposal["inventory_sha256"]:
            stale_reasons.append("candidate inventory changed")
    except CwError as exc:
        stale_reasons.append(exc.message)
    result = _public_proposal(proposal)
    result.update({
        "current_workflow_sha256": workflow_hash(root / ".codex/workflow/phases.yaml"),
        "current_state_sha256": sha256_file(root / ".cw/state.json"),
        "stale_reasons": stale_reasons,
        "status": "STALE" if stale_reasons else "PENDING",
    })
    return result


def _state_bytes(payload: dict[str, Any]) -> bytes:
    return (json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=False) + "\n").encode("utf-8")


def _receipt_path(root: Path, adoption_id: str) -> Path:
    directory = safe_directory(root / ADOPTIONS, ADOPTIONS)
    path = directory / f"{adoption_id}.json"
    safe_file(path, f"{ADOPTIONS}/{adoption_id}.json")
    return path


def _make_receipt(
    proposal: dict[str, Any], authorization_evidence: dict[str, str], backup: str,
    backup_sha256: str, previous_state_sha256: str, applied_at: str,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "kind": "artifact_candidate_adoption_receipt",
        "adoption_id": proposal["proposal_id"],
        "proposal_id": proposal["proposal_id"],
        "proposal_sha256": proposal["proposal_sha256"],
        "project_id": proposal["project_id"],
        "phase": proposal["phase"],
        "plan_revision_id": proposal["plan_revision_id"],
        "plan_revision_sha256": proposal["plan_revision_sha256"],
        "completion_contract_sha256": proposal["completion_contract_sha256"],
        "inventory_sha256": proposal["inventory_sha256"],
        "compatibility": proposal["compatibility"],
        "continuation": proposal["continuation"],
        "authorization": authorization_evidence,
        "backup": backup,
        "backup_state_sha256": backup_sha256,
        "previous_state_sha256": previous_state_sha256,
        "applied_at": applied_at,
        "gate_created": False,
        "receipt_sha256": "",
    }
    payload["receipt_sha256"] = _receipt_digest(payload)
    return payload


def _post_adoption_state(state: dict[str, Any], proposal: dict[str, Any], receipt_reference: str, receipt_sha256: str, applied_at: str) -> dict[str, Any]:
    result = copy.deepcopy(state)
    event = {
        "timestamp": applied_at,
        "phase": proposal["phase"],
        "action": "artifact_candidate_adopted",
        "proposal_id": proposal["proposal_id"],
        "proposal_sha256": proposal["proposal_sha256"],
        "receipt": receipt_reference,
        "receipt_sha256": receipt_sha256,
        "inventory_sha256": proposal["inventory_sha256"],
        "plan_revision_id": proposal["plan_revision_id"],
        "completion_contract_sha256": proposal["completion_contract_sha256"],
        "continuation": proposal["continuation"],
    }
    result.setdefault("history", []).append(event)
    original = result.get("created_with_cw_version") or result.get("cw_version")
    result["created_with_cw_version"] = original if isinstance(original, str) and original else __version__
    result["cw_version"] = __version__
    result["updated_at"] = applied_at
    return result


def _validate_transaction(root: Path, transaction: dict[str, Any]) -> None:
    required = {
        "schema_version", "kind", "proposal_id", "proposal_sha256", "previous_state_sha256",
        "resulting_state_sha256", "backup", "backup_state_sha256", "receipt", "receipt_sha256",
        "authorization", "transaction_sha256",
    }
    body = {key: value for key, value in transaction.items() if key != "transaction_sha256"}
    if (
        set(transaction) != required
        or transaction.get("schema_version") != SCHEMA_VERSION
        or transaction.get("kind") != "candidate_adoption_transaction"
        or transaction.get("transaction_sha256") != sha256_bytes(_canonical(body))
        or not isinstance(transaction.get("previous_state_sha256"), str)
        or not isinstance(transaction.get("resulting_state_sha256"), str)
        or not isinstance(transaction.get("receipt"), dict)
    ):
        raise CwError("Candidate adoption transaction is invalid", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
    backup = transaction.get("backup")
    if not isinstance(backup, str) or re.fullmatch(r"\.cw/backups/[A-Za-z0-9._-]+", backup) is None:
        raise CwError("Candidate adoption transaction backup is invalid", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
    try:
        backup_digest = _backup_state_sha256(root, backup)
    except CwError as exc:
        raise CwError("Candidate adoption transaction backup integrity failed", ErrorCode.TRANSACTION_RECOVERY_REQUIRED) from exc
    if backup_digest != transaction.get("backup_state_sha256"):
        raise CwError("Candidate adoption transaction backup integrity failed", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
    receipt = transaction["receipt"]
    proposal = _validate_proposal(root, str(transaction.get("proposal_id")))
    if (
        transaction.get("proposal_id") != receipt.get("proposal_id")
        or transaction.get("proposal_sha256") != receipt.get("proposal_sha256")
        or transaction.get("authorization") != receipt.get("authorization")
        or set(receipt) != {
            "schema_version", "kind", "adoption_id", "proposal_id", "proposal_sha256", "project_id", "phase",
            "plan_revision_id", "plan_revision_sha256", "completion_contract_sha256", "inventory_sha256",
            "compatibility", "continuation", "authorization", "backup", "backup_state_sha256",
            "previous_state_sha256", "applied_at", "gate_created", "receipt_sha256",
        }
        or receipt.get("receipt_sha256") != _receipt_digest(receipt)
        or receipt.get("receipt_sha256") != transaction.get("receipt_sha256")
        or receipt.get("previous_state_sha256") != transaction.get("previous_state_sha256")
        or receipt.get("backup") != backup
        or receipt.get("backup_state_sha256") != transaction.get("backup_state_sha256")
        or receipt.get("proposal_sha256") != proposal.get("proposal_sha256")
        or receipt.get("inventory_sha256") != proposal.get("inventory_sha256")
        or any(SHA256.fullmatch(str(transaction.get(key, ""))) is None for key in (
            "previous_state_sha256", "resulting_state_sha256", "backup_state_sha256", "receipt_sha256",
        ))
    ):
        raise CwError("Candidate adoption transaction receipt is invalid", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)


def recover_candidate_adoption_transaction(root: Path) -> dict[str, Any] | None:
    path = root / ADOPTION_TRANSACTION
    if not path.exists() and not path.is_symlink():
        return None
    safe_file(path, ADOPTION_TRANSACTION, required=True)
    transaction = _secure_json(root, ADOPTION_TRANSACTION, maximum_bytes=4 * 1024 * 1024)
    if not isinstance(transaction, dict):
        raise CwError("Candidate adoption transaction is invalid", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
    _validate_transaction(root, transaction)
    current_state_sha = sha256_file(root / ".cw/state.json")
    if current_state_sha == transaction["previous_state_sha256"]:
        receipt_path = _receipt_path(root, str(transaction["proposal_id"]))
        if receipt_path.exists() or receipt_path.is_symlink():
            raise CwError("Aborted candidate adoption has an unexpected receipt", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
        path.unlink()
        return {"recovered": True, "committed": False, "proposal_id": transaction["proposal_id"]}
    if current_state_sha != transaction["resulting_state_sha256"]:
        raise CwError(
            "Candidate adoption transaction cannot be reconciled with the current state",
            ErrorCode.TRANSACTION_RECOVERY_REQUIRED,
            details="State matches neither the recorded before nor after CAS.",
        )
    state = load_state(root)
    event = next((
        item for item in reversed(state.get("history", []))
        if isinstance(item, dict) and item.get("action") == "artifact_candidate_adopted"
        and item.get("proposal_id") == transaction["proposal_id"]
    ), None)
    receipt = transaction["receipt"]
    if (
        not isinstance(event, dict)
        or event.get("proposal_sha256") != transaction["proposal_sha256"]
        or event.get("receipt_sha256") != receipt["receipt_sha256"]
    ):
        raise CwError("Candidate adoption transaction state event is inconsistent", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
    receipt_path = _receipt_path(root, str(receipt["adoption_id"]))
    if receipt_path.exists() or receipt_path.is_symlink():
        existing = _secure_json(root, receipt_path.relative_to(root).as_posix(), maximum_bytes=1024 * 1024)
        if existing != receipt:
            raise CwError("Candidate adoption receipt conflicts with its transaction", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
    else:
        safe_directory(receipt_path.parent, ADOPTIONS, create=True)
        atomic_json_new(receipt_path, receipt)
    path.unlink()
    return {"recovered": True, "committed": True, "proposal_id": transaction["proposal_id"], "receipt": receipt_path.relative_to(root).as_posix()}


def ensure_no_pending_candidate_adoption(root: Path) -> None:
    path = root / ADOPTION_TRANSACTION
    if path.exists() or path.is_symlink():
        raise CwError(
            "An interrupted candidate adoption requires recovery before other workflow operations",
            ErrorCode.TRANSACTION_RECOVERY_REQUIRED,
            "Run: cw candidate recover",
        )


def _validate_receipt(root: Path, adoption_id: str) -> dict[str, Any]:
    path = _receipt_path(root, adoption_id)
    safe_file(path, path.relative_to(root).as_posix(), required=True)
    receipt = _secure_json(root, path.relative_to(root).as_posix(), maximum_bytes=1024 * 1024)
    required = {
        "schema_version", "kind", "adoption_id", "proposal_id", "proposal_sha256", "project_id", "phase",
        "plan_revision_id", "plan_revision_sha256", "completion_contract_sha256", "inventory_sha256",
        "compatibility", "continuation", "authorization", "backup", "backup_state_sha256",
        "previous_state_sha256", "applied_at", "gate_created", "receipt_sha256",
    }
    proposal = _validate_proposal(root, adoption_id)
    authorization = receipt.get("authorization") if isinstance(receipt, dict) else None
    backup = receipt.get("backup") if isinstance(receipt, dict) else None
    try:
        backup_digest = _backup_state_sha256(root, backup) if isinstance(backup, str) else None
    except CwError:
        backup_digest = None
    if (
        not isinstance(receipt, dict) or set(receipt) != required
        or receipt.get("schema_version") != SCHEMA_VERSION
        or receipt.get("kind") != "artifact_candidate_adoption_receipt"
        or receipt.get("adoption_id") != adoption_id or receipt.get("proposal_id") != adoption_id
        or receipt.get("proposal_sha256") != proposal["proposal_sha256"]
        or receipt.get("inventory_sha256") != proposal["inventory_sha256"]
        or receipt.get("project_id") != proposal["project_id"] or receipt.get("phase") != proposal["phase"]
        or receipt.get("plan_revision_id") != proposal["plan_revision_id"]
        or receipt.get("plan_revision_sha256") != proposal["plan_revision_sha256"]
        or receipt.get("completion_contract_sha256") != proposal["completion_contract_sha256"]
        or receipt.get("compatibility") != proposal["compatibility"]
        or receipt.get("continuation") != proposal["continuation"]
        or receipt.get("gate_created") is not False
        or receipt.get("receipt_sha256") != _receipt_digest(receipt)
        or not isinstance(authorization, dict)
        or authorization.get("action") != ADOPTION_AUTHORIZATION
        or authorization.get("resource_id") != proposal["proposal_sha256"]
        or authorization.get("operation_id") != adoption_id
        or authorization.get("actor_origin") not in {"human_cli", "chatgpt_app", "codex_plugin"}
        or not isinstance(authorization.get("actor_id"), str)
        or not isinstance(authorization.get("issued_at"), str)
        or not isinstance(authorization.get("expires_at"), str)
        or not isinstance(authorization.get("authorization_nonce"), str)
        or not isinstance(backup, str)
        or re.fullmatch(r"\.cw/backups/[A-Za-z0-9._-]+", backup) is None
        or backup_digest != receipt.get("backup_state_sha256")
        or not isinstance(receipt.get("previous_state_sha256"), str)
        or SHA256.fullmatch(receipt["previous_state_sha256"]) is None
    ):
        raise CwError("Candidate adoption receipt integrity check failed", ErrorCode.INTEGRITY_ERROR)
    return receipt


def validate_adoption_event(root: Path, event: dict[str, Any]) -> dict[str, Any]:
    adoption_id = event.get("proposal_id")
    if not isinstance(adoption_id, str) or ADOPTION_ID.fullmatch(adoption_id) is None:
        raise CwError("Candidate adoption history identity is invalid", ErrorCode.INVALID_STATE)
    receipt = _validate_receipt(root, adoption_id)
    receipt_reference = _receipt_path(root, adoption_id).relative_to(root).as_posix()
    if (
        event.get("receipt") != receipt_reference
        or event.get("receipt_sha256") != receipt["receipt_sha256"]
        or event.get("proposal_sha256") != receipt["proposal_sha256"]
        or event.get("inventory_sha256") != receipt["inventory_sha256"]
        or event.get("plan_revision_id") != receipt["plan_revision_id"]
        or event.get("completion_contract_sha256") != receipt["completion_contract_sha256"]
        or event.get("phase") != receipt["phase"]
        or event.get("continuation") != receipt["continuation"]
    ):
        raise CwError("Candidate adoption event does not match its receipt", ErrorCode.INTEGRITY_ERROR)
    return receipt


def apply_candidate_adoption(
    root: Path, proposal_id: str, proposal_sha256: str,
    authorization: OperationContext,
) -> dict[str, Any]:
    proposal = _validate_proposal(root, proposal_id)
    if proposal.get("proposal_sha256") != proposal_sha256:
        raise CwError("Candidate proposal SHA-256 does not match", ErrorCode.AUTHORIZATION_REQUIRED)
    if authorization is None:
        raise CwError("Explicit human authorization is required", ErrorCode.AUTHORIZATION_REQUIRED)
    grant = validate_authorization(
        authorization.authorization, action=ADOPTION_AUTHORIZATION,
        resource_id=proposal_sha256,
    )
    if (
        authorization.requested_capability != ADOPTION_AUTHORIZATION
        or authorization.operation_id != proposal_id
        or grant.operation_id != proposal_id
        or authorization.actor != grant.actor
    ):
        raise CwError("Authorization is not bound to this exact candidate proposal", ErrorCode.AUTHORIZATION_REQUIRED)
    with operation_lock(root, "candidate-adoption-apply"):
        grant = validate_authorization(
            authorization.authorization, action=ADOPTION_AUTHORIZATION,
            resource_id=proposal_sha256,
        )
        recovered = recover_candidate_adoption_transaction(root)
        state = load_state(root)
        from cw.core.workflow import load_workflow

        workflow = load_workflow(root)
        validate_state(root, state, workflow)
        replay_event = next((
            item for item in reversed(state.get("history", []))
            if isinstance(item, dict) and item.get("action") == "artifact_candidate_adopted"
            and item.get("proposal_id") == proposal_id
        ), None)
        if replay_event is not None:
            receipt = validate_adoption_event(root, replay_event)
            return {
                "adopted": True, "idempotent_replay": True,
                "proposal_id": proposal_id, "proposal_sha256": proposal_sha256,
                "receipt": replay_event["receipt"], "receipt_sha256": receipt["receipt_sha256"],
                "inventory_sha256": receipt["inventory_sha256"],
                "next_action": "Run cw validate; candidate adoption does not approve quality or create a gate.",
            }
        if recovered and recovered.get("committed"):
            raise CwError("Recovered adoption is committed; inspect workflow history before retrying", ErrorCode.OPERATION_CONFLICT)
        workflow, state, phase, _inventory = _current_inventory_for_proposal(root, proposal)
        _current_preflight(root, workflow, phase)
        # A second snapshot immediately before the backup/journal closes the
        # proposal-to-apply window; CW's lock is cooperative, so later
        # validation repeats the content check rather than claiming external
        # writers are excluded.
        if build_candidate_inventory(
            root, workflow, state, phase,
            content_reference_ids=_content_reference_ids(proposal["inventory"]),
            protected_metadata_reconciliation_id=_protected_metadata_reconciliation_id(proposal["inventory"]),
        )["inventory_sha256"] != proposal_sha256_to_inventory(proposal):
            raise CwError("Candidate changed immediately before application", ErrorCode.OPERATION_CONFLICT)
        previous_state_sha = sha256_file(root / ".cw/state.json")
        if previous_state_sha != proposal["expected_state_sha256"]:
            raise CwError("Workflow state changed before candidate adoption", ErrorCode.OPERATION_CONFLICT)
        backup = backup_metadata(root)
        backup_relative = backup.relative_to(root).as_posix()
        backup_state_sha = sha256_file(backup / "state.json")
        if backup_state_sha != previous_state_sha:
            raise CwError("Candidate adoption backup does not match the expected state", ErrorCode.INTEGRITY_ERROR)
        applied_at = utc_now()
        state_after = _post_adoption_state(state, proposal, f"{ADOPTIONS}/{proposal_id}.json", "", applied_at)
        original = state_after.get("created_with_cw_version") or state_after.get("cw_version")
        state_after["created_with_cw_version"] = original if isinstance(original, str) and original else __version__
        state_after["cw_version"] = __version__
        state_after["updated_at"] = applied_at
        authorization_evidence = grant.as_evidence()
        receipt_reference = f"{ADOPTIONS}/{proposal_id}.json"
        receipt = _make_receipt(
            proposal, authorization_evidence, backup_relative, backup_state_sha,
            previous_state_sha, applied_at,
        )
        state_after["history"][-1]["receipt_sha256"] = receipt["receipt_sha256"]
        state_bytes = _state_bytes(state_after)
        resulting_state_sha = sha256_bytes(state_bytes)
        receipt_path = root / receipt_reference
        safe_directory(receipt_path.parent, ADOPTIONS, create=True)
        if sha256_file(root / ".cw/state.json") != previous_state_sha:
            raise CwError("Workflow state changed during candidate adoption", ErrorCode.OPERATION_CONFLICT)
        transaction: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "kind": "candidate_adoption_transaction",
            "proposal_id": proposal_id,
            "proposal_sha256": proposal_sha256,
            "previous_state_sha256": previous_state_sha,
            "resulting_state_sha256": resulting_state_sha,
            "backup": backup_relative,
            "backup_state_sha256": backup_state_sha,
            "receipt": receipt,
            "receipt_sha256": receipt["receipt_sha256"],
            "authorization": authorization_evidence,
        }
        transaction["transaction_sha256"] = sha256_bytes(_canonical(transaction))
        transaction_path = root / ADOPTION_TRANSACTION
        atomic_json_new(transaction_path, transaction)
        # Write state atomically after the durable transaction. A crash before
        # this replace aborts on recovery; a crash after it completes the
        # receipt from the journal, never reconstructing historical activity.
        atomic_write_bytes(root / ".cw/state.json", state_bytes)
        atomic_json_new(receipt_path, receipt)
        transaction_path.unlink()
        return {
            "adopted": True, "idempotent_replay": False,
            "proposal_id": proposal_id, "proposal_sha256": proposal_sha256,
            "receipt": receipt_reference, "receipt_sha256": receipt["receipt_sha256"],
            "inventory_sha256": proposal["inventory_sha256"],
            "compatibility": proposal["compatibility"],
            "continuation": proposal["continuation"],
            "gate_created": False,
            "next_action": "Run cw validate for a complete candidate; run cw start only for an explicitly partial candidate.",
        }


def proposal_sha256_to_inventory(proposal: dict[str, Any]) -> str:
    value = proposal.get("inventory_sha256")
    if not isinstance(value, str):
        raise CwError("Candidate proposal inventory identity is invalid", ErrorCode.INTEGRITY_ERROR)
    return value


def active_candidate(root: Path, workflow: Workflow, state: dict[str, Any], phase: Phase) -> dict[str, Any] | None:
    if readiness_path(root).exists() or readiness_path(root).is_symlink():
        readiness = load_json(readiness_path(root))
        if not isinstance(readiness, dict) or not isinstance(readiness.get("candidate_context"), dict):
            return None
        context = readiness["candidate_context"]
        receipt = validate_candidate_context(
            root, workflow, state, phase, context,
            session_id=readiness.get("session_id"),
        )
        return receipt
    events = [
        item for item in state.get("history", [])
        if isinstance(item, dict) and item.get("action") == "artifact_candidate_adopted"
        and item.get("phase") == phase.id
    ]
    if not events:
        return None
    receipt = validate_adoption_event(root, events[-1])
    if state.get("current_phase") != phase.id:
        raise CwError("Adopted candidate no longer targets the current phase", ErrorCode.OPERATION_CONFLICT)
    revision_id, revision_sha256 = active_revision(root, state, workflow)
    if (
        receipt["plan_revision_id"] != revision_id
        or receipt["plan_revision_sha256"] != revision_sha256
        or receipt["completion_contract_sha256"] != (contract_hash(workflow.completion_target) if workflow.completion_target else None)
    ):
        raise CwError("Adopted candidate plan or Completion Contract changed", ErrorCode.OPERATION_CONFLICT)
    inventory = build_candidate_inventory(
        root, workflow, state, phase,
        content_reference_ids=_adoption_content_reference_ids(root, receipt),
        protected_metadata_reconciliation_id=_adoption_metadata_reconciliation_id(root, receipt),
    )
    session = load_session(root, workflow, phase)
    if session is not None:
        _validate_candidate_continuation_event(state, receipt, str(session["session_id"]))
        return receipt
    if inventory["inventory_sha256"] == receipt["inventory_sha256"]:
        return receipt
    if state.get("status") in {
        WorkflowState.REVISION_REQUIRED.value,
        WorkflowState.HUMAN_REVIEW_REQUIRED.value,
    }:
        review_context = _latest_candidate_review_context(root, workflow, state, phase)
        if review_context is not None:
            validate_candidate_context(root, workflow, state, phase, review_context)
            return receipt
    raise CwError("Adopted candidate content changed after authorization", ErrorCode.OPERATION_CONFLICT)


def candidate_context(receipt: dict[str, Any], current_inventory_sha256: str | None = None) -> dict[str, str]:
    current_inventory = current_inventory_sha256 or str(receipt["inventory_sha256"])
    if SHA256.fullmatch(current_inventory) is None:
        raise CwError("Current candidate inventory identity is invalid", ErrorCode.INTEGRITY_ERROR)
    return {
        "adoption_id": str(receipt["adoption_id"]),
        "receipt_reference": f"{ADOPTIONS}/{receipt['adoption_id']}.json",
        "receipt_sha256": str(receipt["receipt_sha256"]),
        "inventory_sha256": str(receipt["inventory_sha256"]),
        "candidate_inventory_sha256": current_inventory,
    }


def candidate_context_matches_receipt(context: Any, receipt: dict[str, Any]) -> bool:
    if not isinstance(context, dict) or set(context) != {
        "adoption_id", "receipt_reference", "receipt_sha256", "inventory_sha256",
        "candidate_inventory_sha256",
    }:
        return False
    current_hash = context.get("candidate_inventory_sha256")
    return (
        isinstance(current_hash, str)
        and SHA256.fullmatch(current_hash) is not None
        and context == candidate_context(receipt, current_hash)
    )


def validate_candidate_context(
    root: Path, workflow: Workflow, state: dict[str, Any], phase: Phase,
    context: dict[str, Any], *, session_id: str | None = None,
) -> dict[str, Any]:
    receipt = validate_candidate_context_provenance(
        root, workflow, state, phase, context, session_id=session_id,
    )
    inventory = build_candidate_inventory(
        root, workflow, state, phase,
        content_reference_ids=_adoption_content_reference_ids(root, receipt),
        protected_metadata_reconciliation_id=_adoption_metadata_reconciliation_id(root, receipt),
    )
    if inventory["inventory_sha256"] != context.get("candidate_inventory_sha256"):
        raise CwError("Candidate content changed after its current inventory was recorded", ErrorCode.OPERATION_CONFLICT)
    if session_id is not None:
        session = load_session(root, workflow, phase)
        if session is None or session.get("session_id") != session_id:
            raise CwError("Candidate continuation readiness does not match the active session", ErrorCode.INTEGRITY_ERROR)
    elif context["candidate_inventory_sha256"] != receipt["inventory_sha256"]:
        reviewed = _latest_candidate_review_context(root, workflow, state, phase)
        if reviewed != context:
            raise CwError("Changed candidate has no compatible continuation review", ErrorCode.INTEGRITY_ERROR)
    return receipt


def validate_candidate_context_provenance(
    root: Path, workflow: Workflow, state: dict[str, Any], phase: Phase,
    context: dict[str, Any], *, session_id: str | None = None,
) -> dict[str, Any]:
    """Verify adoption and continuation identity without asserting current bytes.

    Amendment uses this only to preserve and supersede readiness as historical
    evidence. Acceptance paths must call ``validate_candidate_context`` instead.
    """
    if not isinstance(context, dict) or set(context) != {
        "adoption_id", "receipt_reference", "receipt_sha256", "inventory_sha256",
        "candidate_inventory_sha256",
    }:
        raise CwError("Readiness candidate context is invalid", ErrorCode.INTEGRITY_ERROR)
    if not isinstance(context.get("candidate_inventory_sha256"), str) or SHA256.fullmatch(
        context["candidate_inventory_sha256"]
    ) is None:
        raise CwError("Readiness candidate inventory identity is invalid", ErrorCode.INTEGRITY_ERROR)
    adoption_id = context.get("adoption_id")
    if not isinstance(adoption_id, str) or ADOPTION_ID.fullmatch(adoption_id) is None:
        raise CwError("Readiness adoption identity is invalid", ErrorCode.INTEGRITY_ERROR)
    event = next((
        item for item in reversed(state.get("history", []))
        if isinstance(item, dict) and item.get("action") == "artifact_candidate_adopted"
        and item.get("proposal_id") == adoption_id
    ), None)
    if not isinstance(event, dict):
        raise CwError("Readiness adoption event is missing", ErrorCode.INTEGRITY_ERROR)
    receipt = validate_adoption_event(root, event)
    reference = f"{ADOPTIONS}/{adoption_id}.json"
    if (
        context.get("receipt_reference") != reference
        or context.get("receipt_sha256") != receipt["receipt_sha256"]
        or context.get("inventory_sha256") != receipt["inventory_sha256"]
        or receipt["phase"] != phase.id
        or state.get("current_phase") != phase.id
    ):
        raise CwError("Readiness candidate context is stale or incompatible", ErrorCode.INTEGRITY_ERROR)
    workflow_sha = workflow_hash(root / ".codex/workflow/phases.yaml")
    revision_id, revision_sha = active_revision(root, state, workflow)
    if (
        receipt["plan_revision_id"] != revision_id
        or receipt["plan_revision_sha256"] != revision_sha
        or receipt["completion_contract_sha256"] != (contract_hash(workflow.completion_target) if workflow.completion_target else None)
        or receipt["project_id"] != workflow.id
        or proposal_workflow_sha(root, adoption_id) != workflow_sha
    ):
        raise CwError("Readiness candidate context plan identity changed", ErrorCode.INTEGRITY_ERROR)
    if session_id is not None:
        if not isinstance(session_id, str) or re.fullmatch(r"[0-9a-f]{32}", session_id) is None:
            raise CwError("Candidate continuation session identity is invalid", ErrorCode.INTEGRITY_ERROR)
        _validate_candidate_continuation_event(state, receipt, session_id)
    return receipt


def _validate_candidate_continuation_event(
    state: dict[str, Any], receipt: dict[str, Any], session_id: str,
) -> dict[str, Any]:
    event = next((
        item for item in reversed(state.get("history", []))
        if isinstance(item, dict)
        and item.get("action") == "candidate_continuation_started"
        and item.get("proposal_id") == receipt["proposal_id"]
        and item.get("session_id") == session_id
    ), None)
    if (
        not isinstance(event, dict)
        or event.get("receipt_sha256") != receipt["receipt_sha256"]
        or event.get("inventory_sha256") != receipt["inventory_sha256"]
        or event.get("phase") != receipt["phase"]
        or event.get("focused") is not True
        or not isinstance(event.get("run_id"), str)
        or re.fullmatch(r"run_[0-9a-f]{32}", event["run_id"]) is None
    ):
        raise CwError("Candidate continuation is not bound to its adoption receipt", ErrorCode.INTEGRITY_ERROR)
    return event


def _latest_candidate_review_context(
    root: Path, workflow: Workflow, state: dict[str, Any], phase: Phase,
) -> dict[str, Any] | None:
    reference = state.get("last_review")
    if not isinstance(reference, str) or not reference.startswith(".cw/reviews/"):
        return None
    try:
        _secure_json(root, reference, maximum_bytes=4 * 1024 * 1024)
        from cw.core.audit import _audit_review

        review = _audit_review(root / reference, workflow, state)
    except (CwError, OSError):
        return None
    if (
        review.get("phase") != phase.id
        or review.get("kind") != "semantic_review"
        or review.get("decision") not in {"REVISE", "HUMAN_REVIEW_REQUIRED"}
    ):
        return None
    evidence = review.get("validation_evidence")
    context = evidence.get("candidate_context") if isinstance(evidence, dict) else None
    return context if isinstance(context, dict) else None


def proposal_workflow_sha(root: Path, proposal_id: str) -> str:
    proposal = _validate_proposal(root, proposal_id)
    return str(proposal["expected_workflow_sha256"])


def adopted_review_changes(
    root: Path, receipt: dict[str, Any], expected_inventory_sha256: str,
) -> list[dict[str, Any]]:
    changes, _ = adopted_review_evidence(root, receipt, expected_inventory_sha256)
    return changes


def adopted_review_evidence(
    root: Path, receipt: dict[str, Any], expected_inventory_sha256: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return every reviewed file plus its exact hierarchical reference evidence."""
    proposal = _validate_inventory_shape(root, receipt)
    from cw.core.workflow import load_workflow

    workflow = load_workflow(root)
    state = load_state(root)
    phase = workflow.phase(str(receipt["phase"]))
    reference_ids = _content_reference_ids(proposal["inventory"])
    raw_reference_digests: dict[str, str] = {}
    from cw.core.review_content_policy import has_hierarchical_rules

    hierarchical_review = has_hierarchical_rules(phase.review_content_policy)
    inventory = build_candidate_inventory(
        root, workflow, state, phase,
        content_reference_ids=reference_ids,
        protected_metadata_reconciliation_id=_protected_metadata_reconciliation_id(proposal["inventory"]),
        content_file_digest_sink=(
            lambda path, digest: raw_reference_digests.__setitem__(path, digest)
        ) if reference_ids and not hierarchical_review else None,
    )
    if inventory["inventory_sha256"] != expected_inventory_sha256:
        raise CwError("Candidate changed before review evidence was assembled", ErrorCode.OPERATION_CONFLICT)
    records: list[dict[str, Any]] = []
    for item in inventory["files"]:
        if item.get("kind") == "declared_artifact":
            continue
        status = str(item.get("status", "clean"))
        if item.get("sha256") is None:
            records.append({"path": item["path"], "kind": "removed", "sha256": None})
        else:
            kind = "added" if status in {"??", "!!"} or "A" in status else "modified" if status != "clean" else "candidate"
            records.append({"path": item["path"], "kind": kind, "sha256": item["sha256"]})
    status_map = {
        item["path"]: item["index_and_worktree"]
        for item in inventory["git"]["status_entries"]
    }
    summaries = {
        item["reference_id"]: item for item in inventory.get("content_references", [])
    }
    for reference_id in reference_ids:
        reference = _load_current_content_reference(root, workflow, phase, reference_id)
        summary = summaries.get(reference_id)
        if not isinstance(summary, dict) or summary.get("reference_record_sha256") != reference.get("record_sha256"):
            raise CwError("Governed hierarchical reference changed before review", ErrorCode.OPERATION_CONFLICT)
        vendor_path = str(reference["reference_document"]["vendor_path"])
        summary = summaries.get(reference_id)
        if hierarchical_review:
            if not isinstance(summary, dict) or summary.get("review_representation") != "governed-hierarchical":
                raise CwError(
                    "Hierarchical review representation is not authorized by the active plan",
                    ErrorCode.REVIEW_EVIDENCE_UNAVAILABLE,
                )
            continue
        for item in reference["expected_entries"]:
            if item.get("kind") != "file":
                continue
            path = f"{vendor_path}/{item['path']}"
            if not _is_reviewed_path(path, phase.review_paths):
                raise CwError("Hierarchical review evidence escapes the approved scope", ErrorCode.PROJECT_SCOPE_VIOLATION)
            raw_digest = raw_reference_digests.get(str(item["path"]))
            if not isinstance(raw_digest, str) or not re.fullmatch(r"[0-9a-f]{64}", raw_digest):
                raise CwError("Hierarchical review evidence is incomplete", ErrorCode.REVIEW_EVIDENCE_UNAVAILABLE)
            status = _candidate_path_status(path, status_map)
            kind = "added" if status in {"??", "!!"} or "A" in status else "modified" if status != "clean" else "candidate"
            records.append({"path": path, "kind": kind, "sha256": f"sha256:{raw_digest}"})
    return records, list(inventory.get("content_references", []))


def _validate_inventory_shape(root: Path, receipt: dict[str, Any]) -> dict[str, Any]:
    proposal = _validate_proposal(root, str(receipt.get("proposal_id")))
    if proposal.get("proposal_sha256") != receipt.get("proposal_sha256"):
        raise CwError("Candidate adoption proposal identity changed", ErrorCode.INTEGRITY_ERROR)
    return proposal


def proposal_for_receipt(root: Path, receipt: dict[str, Any]) -> dict[str, Any]:
    return _validate_inventory_shape(root, receipt)
