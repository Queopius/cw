from __future__ import annotations

import json
import os
import secrets
import stat
from pathlib import Path
from typing import Any

from .diagnostics import record_diagnostic, redact
from .errors import CwError, ErrorCode
from .models import Phase, ValidationResult, Workflow
from .schema import SCHEMA_VERSION
from .session import create_session, load_session, readiness_path, session_path
from .utils import (
    atomic_json,
    atomic_write_bytes,
    atomic_write_bytes_new,
    load_json,
    safe_project_path,
    sha256_bytes,
    sha256_file,
    utc_now,
)

RETRYABLE_OPERATIONS: dict[ErrorCode, str] = {
    ErrorCode.VERIFICATION_INFRASTRUCTURE_ERROR: "verification",
    ErrorCode.VERIFICATION_TIMEOUT: "verification",
    ErrorCode.REVIEWER_INFRASTRUCTURE_ERROR: "review",
    ErrorCode.REVIEWER_INVALID_OUTPUT: "review",
    ErrorCode.REVIEWER_NETWORK_ERROR: "review",
    ErrorCode.REVIEWER_PROCESS_ERROR: "review",
    ErrorCode.REVIEW_TIMEOUT: "review",
    ErrorCode.IMPLEMENTER_PROCESS_ERROR: "implementation",
    ErrorCode.EXECUTION_INTERRUPTED: "implementation",
    ErrorCode.PLANNER_NETWORK_ERROR: "planning",
    ErrorCode.PLANNER_TRANSPORT_ERROR: "planning",
    ErrorCode.PLANNER_PROCESS_ERROR: "planning",
    ErrorCode.PLAN_TIMEOUT: "planning",
    ErrorCode.CODEX_NOT_FOUND: "codex",
}


def retry_failure_is_retryable(error_code: ErrorCode, operation: str) -> bool:
    """Classify a retry failure that may become safe after its blocker clears."""
    return error_code in RETRYABLE_OPERATIONS or (
        error_code is ErrorCode.LOCKED and operation == "verification"
    )


def infrastructure_error_metadata(
    error: CwError,
    *,
    operation: str,
    phase: str | None,
    occurred_at: str | None = None,
    legacy: bool = False,
) -> dict[str, Any]:
    return {
        "error_code": error.code.value,
        "retryable": True,
        "operation": operation,
        "phase": phase,
        "occurred_at": occurred_at or utc_now(),
        "legacy": legacy,
    }


def mark_infrastructure_error(
    state: dict[str, Any],
    error: CwError,
    *,
    operation: str,
    phase: str | None,
) -> dict[str, Any]:
    metadata = infrastructure_error_metadata(error, operation=operation, phase=phase)
    state["infrastructure_error"] = metadata
    return metadata


def _explicit_code(text: str) -> ErrorCode | None:
    prefix = text.strip().split(":", 1)[0]
    try:
        return ErrorCode(prefix)
    except ValueError:
        return None


def classify_legacy_infrastructure_error(
    value: Any,
    *,
    phase: str | None,
    operation: str | None = None,
    occurred_at: str | None = None,
) -> dict[str, Any] | None:
    if isinstance(value, dict):
        text = json.dumps(value, ensure_ascii=False, sort_keys=True)
    elif isinstance(value, str):
        text = value
    else:
        return None
    if not text.strip():
        return None
    lowered = text.lower()
    code = _explicit_code(text)
    inferred_operation = operation
    if code in RETRYABLE_OPERATIONS:
        inferred_operation = inferred_operation or RETRYABLE_OPERATIONS[code]
    elif code is ErrorCode.SCHEMA_VALIDATION_ERROR and (
        inferred_operation == "review" or "reviewer" in lowered or "response schema" in lowered
    ):
        inferred_operation = "review"
    elif "timeout" in lowered or "timed out" in lowered:
        code = ErrorCode.REVIEW_TIMEOUT
        inferred_operation = inferred_operation or "review"
    elif any(signature in lowered for signature in (
        "websocket", "transport error", "https transport", "network unavailable", "connection reset",
    )):
        code = ErrorCode.REVIEWER_NETWORK_ERROR
        inferred_operation = inferred_operation or "review"
    elif any(signature in lowered for signature in (
        "invalid response schema", "reviewer result schema", "response schema is invalid",
    )):
        code = ErrorCode.SCHEMA_VALIDATION_ERROR
        inferred_operation = inferred_operation or "review"
    elif any(signature in lowered for signature in (
        "reviewer smoke test failed", "operation not permitted", "reviewer process crash",
        "reviewer process failed", "process crash",
    )):
        code = ErrorCode.REVIEWER_PROCESS_ERROR
        inferred_operation = inferred_operation or "review"
    else:
        return None
    if inferred_operation is None:
        return None
    error = CwError(text.strip().splitlines()[0], code or ErrorCode.WORKFLOW_ERROR)
    return infrastructure_error_metadata(
        error,
        operation=inferred_operation,
        phase=phase,
        occurred_at=occurred_at,
        legacy=True,
    )


def retryable_infrastructure_error(state: dict[str, Any]) -> dict[str, Any] | None:
    metadata = state.get("infrastructure_error")
    if isinstance(metadata, dict):
        required = {"error_code", "retryable", "operation", "phase", "occurred_at"}
        if (
            required.issubset(metadata)
            and metadata.get("retryable") is True
            and isinstance(metadata.get("error_code"), str)
            and isinstance(metadata.get("operation"), str)
        ):
            return metadata
    return classify_legacy_infrastructure_error(
        state.get("last_error"), phase=state.get("current_phase"),
    )


def readiness_is_valid(root: Path, workflow: Workflow, phase: Phase) -> bool:
    try:
        validate_readiness(root, workflow, phase)
        return True
    except CwError:
        return False


def validate_readiness(root: Path, workflow: Workflow, phase: Phase) -> dict[str, Any]:
    """Validate the authoritative readiness boundary before exposing it."""
    from cw.checks.deterministic import load_readiness

    manifest = load_readiness(root, phase)
    artifacts = manifest.get("artifacts")
    if (
        not isinstance(artifacts, list)
        or len(artifacts) != len(set(artifacts))
        or set(artifacts) != set(phase.artifacts)
    ):
        raise CwError(
            "Readiness artifact inventory does not match the approved phase",
            ErrorCode.SCHEMA_VALIDATION_ERROR,
            details=f"expected={phase.artifacts}; received={artifacts}",
        )
    if manifest.get("schema_version") == 2:
        receipt = manifest.get("verification_receipt")
        if receipt is not None:
            if not isinstance(receipt, dict) or set(receipt) != {
                "reference", "sha256", "digest", "receipt_id",
            }:
                raise CwError("Readiness verification receipt reference is invalid", ErrorCode.SCHEMA_VALIDATION_ERROR)
            from cw.checks.verification import validate_verification_receipt

            validate_verification_receipt(root, workflow, phase, receipt["reference"], receipt["sha256"])
        return manifest
    session = load_session(root, workflow, phase)
    if session is None or manifest["session_id"] != session["session_id"]:
        raise CwError(
            "Readiness manifest does not belong to the active implementer session",
            ErrorCode.SCHEMA_VALIDATION_ERROR,
        )
    receipt = manifest.get("verification_receipt")
    if receipt is not None:
        if not isinstance(receipt, dict) or set(receipt) != {
            "reference", "sha256", "digest", "receipt_id",
        }:
            raise CwError(
                "Readiness verification receipt reference is invalid",
                ErrorCode.SCHEMA_VALIDATION_ERROR,
            )
        from cw.checks.verification import validate_verification_receipt

        validate_verification_receipt(root, workflow, phase, receipt["reference"], receipt["sha256"])
    return manifest


def regenerate_readiness(
    root: Path,
    workflow: Workflow,
    phase: Phase,
    validation: ValidationResult,
) -> dict[str, Any]:
    if not validation.passed:
        raise CwError("Implemented work is not ready for recovery", ErrorCode.INVALID_STATE)
    session = create_session(root, workflow, phase)
    checks = [
        {"command": check["command"], "exit_code": check["exit_code"]}
        for check in validation.checks
        if check.get("name") == "Required command"
    ]
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "session_id": session["session_id"],
        "phase": phase.id,
        "status": "READY_FOR_REVIEW",
        "artifacts": list(phase.artifacts),
        "checks_executed": checks,
    }
    if validation.receipt is not None:
        manifest["verification_receipt"] = validation.receipt
    atomic_json(readiness_path(root), manifest)
    return manifest


def derive_readiness_from_plan(
    root: Path,
    workflow: Workflow,
    phase: Phase,
    adopted_candidate: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Create session-bound readiness from Core-verified plan artifacts.

    This does not run validation commands or approve the phase. The independent
    validation and review stages remain mandatory before a gate can exist.
    """
    session = load_session(root, workflow, phase)
    if session is None:
        raise CwError(
            "Readiness cannot be derived without an active implementation session",
            ErrorCode.INVALID_STATE,
        )
    for artifact in phase.artifacts:
        path = safe_project_path(root, artifact, must_exist=True)
        metadata = path.lstat()
        if not stat.S_ISREG(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode):
            raise CwError(
                f"Required artifact is not a regular project file: {artifact}",
                ErrorCode.INVALID_STATE,
            )
    manifest = {
        "schema_version": 1,
        "session_id": session["session_id"],
        "phase": phase.id,
        "status": "READY_FOR_REVIEW",
        "artifacts": list(phase.artifacts),
        "checks_executed": [],
    }
    if adopted_candidate is not None:
        from cw.core.artifact_adoption import (
            _adoption_content_reference_ids,
            active_candidate,
            build_candidate_inventory,
            candidate_context,
        )

        from .state import load_state

        state = load_state(root)
        receipt = active_candidate(root, workflow, state, phase)
        if receipt is None or receipt.get("receipt_sha256") != adopted_candidate.get("receipt_sha256"):
            raise CwError("Adopted candidate changed before readiness was recorded", ErrorCode.OPERATION_CONFLICT)
        inventory = build_candidate_inventory(
            root, workflow, state, phase,
            content_reference_ids=_adoption_content_reference_ids(root, receipt),
        )
        manifest["schema_version"] = 2
        manifest["candidate_context"] = candidate_context(receipt, inventory["inventory_sha256"])
    atomic_json(readiness_path(root), manifest)
    return manifest


def archive_readiness_inputs_for_recovery(
    root: Path, workflow: Workflow, phase: Phase,
) -> tuple[dict[str, Any], dict[Path, bytes]]:
    """Preserve stale readiness/session files before an authorized retry replaces them."""
    identity = f"rr-{secrets.token_hex(12)}"
    inputs: dict[Path, bytes] = {}
    for path in (readiness_path(root), session_path(root)):
        if not path.exists() and not path.is_symlink():
            continue
        if path.is_symlink():
            raise CwError("Readiness recovery refuses symlink metadata", ErrorCode.INTEGRITY_ERROR)
        metadata = path.lstat()
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > 1_048_576:
            raise CwError("Readiness recovery metadata is not a bounded regular file", ErrorCode.INTEGRITY_ERROR)
        content = path.read_bytes()
        if path == session_path(root):
            try:
                session = json.loads(content.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                session = None
            owner_pid = session.get("owner_pid") if isinstance(session, dict) else None
            if isinstance(owner_pid, int) and not isinstance(owner_pid, bool):
                from .platform import process_is_alive
                if process_is_alive(owner_pid):
                    raise CwError("Readiness recovery cannot replace a live implementer session", ErrorCode.LOCKED)
        inputs[path] = content
    history_root = root / ".cw" / "readiness-history"
    if history_root.is_symlink():
        raise CwError("Readiness recovery history path is unsafe", ErrorCode.INTEGRITY_ERROR)
    history_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not history_root.is_dir():
        raise CwError("Readiness recovery history path is not a directory", ErrorCode.INTEGRITY_ERROR)
    directory = history_root / identity
    directory.mkdir(mode=0o700)
    archived: dict[str, dict[str, str]] = {}
    for path, content in inputs.items():
        reference = f".cw/readiness-history/{identity}/{path.name}"
        archive_path = root / reference
        descriptor = os.open(archive_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
        except BaseException:
            archive_path.unlink(missing_ok=True)
            raise
        archived[path.name] = {"reference": reference, "sha256": sha256_bytes(content)}
    try:
        for path in inputs:
            path.unlink()
    except BaseException as exc:
        # All original bytes were durably archived before deletion. If an
        # interruption or filesystem error lands partway through this loop,
        # restore only missing inputs and never overwrite a replacement.
        try:
            for path, content in inputs.items():
                if path.exists() or path.is_symlink():
                    metadata = path.lstat()
                    if (
                        not stat.S_ISREG(metadata.st_mode)
                        or path.is_symlink()
                        or path.read_bytes() != content
                    ):
                        raise CwError(
                            "Readiness recovery input changed during archival",
                            ErrorCode.INTEGRITY_ERROR,
                        )
                else:
                    atomic_write_bytes_new(path, content)
        except BaseException as restore_error:
            raise CwError(
                "Readiness recovery could not restore its archived inputs",
                ErrorCode.INTEGRITY_ERROR,
                "Stop and inspect the preserved readiness-history archive.",
                details=(
                    f"archive_error={redact(str(exc)) or 'unknown'}; "
                    f"restore_error={redact(str(restore_error)) or 'unknown'}"
                ),
            ) from restore_error
        raise
    return {
        "recovery_id": identity,
        "workflow": workflow.id,
        "phase": phase.id,
        "workflow_sha256": sha256_file(root / ".codex" / "workflow" / "phases.yaml"),
        "state_sha256_before": sha256_file(root / ".cw" / "state.json"),
        "archived_inputs": archived,
        "created_at": utc_now(),
    }, inputs


def restore_readiness_inputs_after_failed_recovery(root: Path, original: dict[Path, bytes]) -> None:
    for path in (readiness_path(root), session_path(root)):
        path.unlink(missing_ok=True)
        if path in original:
            atomic_write_bytes(path, original[path])


def recover_orphan_revision_readiness(
    root: Path,
    workflow: Workflow,
    state: dict[str, Any],
) -> bool:
    """Rebind completed revision work to a fresh authenticated session.

    This deliberately narrow repair applies only after a retained semantic
    REVISE decision and a protected-path stop. It never approves the phase and
    never trusts commands from the orphan manifest.
    """
    if (
        state.get("status") != "ERROR"
        or not str(state.get("last_error") or "").startswith(f"{ErrorCode.PROTECTED_PATH_MODIFIED.value}:")
        or session_path(root).exists()
        or not readiness_path(root).is_file()
    ):
        return False
    phase_id = state.get("current_phase")
    try:
        phase = workflow.phase(str(phase_id))
    except KeyError:
        return False
    if (root / ".cw" / "gates" / f"{phase.id}.approved.json").exists():
        return False

    from cw.checks.deterministic import inspect_completed_work, load_readiness

    from .reviews import validate_reviewer_result

    try:
        orphan = load_readiness(root, phase)
    except CwError:
        return False
    if orphan.get("schema_version") == 2:
        # Candidate readiness is bound to an immutable adoption receipt, not a
        # session. The legacy orphan-session repair path must not replace it.
        return False
    if set(orphan.get("artifacts", [])) != set(phase.artifacts):
        return False

    revisions: list[tuple[int, str, Path]] = []
    for path in sorted((root / ".cw" / "reviews").glob(f"{phase.id}-*.json")):
        try:
            review = load_json(path)
            if (
                not isinstance(review, dict)
                or review.get("workflow") != workflow.id
                or review.get("phase") != phase.id
                or review.get("kind") != "semantic_review"
                or review.get("decision") != "REVISE"
            ):
                continue
            decision, _, _, _ = validate_reviewer_result(phase, review, root=root)
            attempt = review.get("attempt")
            created_at = review.get("created_at")
            if decision.value != "REVISE" or not isinstance(attempt, int) or attempt < 1 or not isinstance(created_at, str):
                continue
            revisions.append((attempt, created_at, path))
        except (CwError, TypeError, ValueError):
            continue
    if not revisions:
        return False

    validation = inspect_completed_work(root, workflow, phase)
    if not validation.passed:
        return False
    attempt, _, review_path = max(revisions, key=lambda item: (item[0], item[1], item[2].name))
    readiness_path(root).unlink()
    regenerate_readiness(root, workflow, phase, validation)
    state.update({
        "status": "READY_FOR_REVIEW",
        "attempt": max(int(state.get("attempt", 0)), attempt),
        "last_review": review_path.relative_to(root).as_posix(),
        "last_error": None,
        "infrastructure_error": None,
    })
    state.setdefault("history", []).append({
        "timestamp": utc_now(),
        "phase": phase.id,
        "action": "readiness_resume_started",
        "operation": "repair",
    })
    return True


def _legacy_review_error(data: dict[str, Any]) -> Any | None:
    if data.get("reviewer_result") is None and data.get("system_error") not in (None, "", {}):
        return data["system_error"]
    return None


def _timestamp(data: dict[str, Any]) -> str:
    for key in ("created_at", "timestamp", "reviewed_at", "completed_at"):
        value = data.get(key)
        if isinstance(value, str) and value:
            return value
    system_error = data.get("system_error")
    if isinstance(system_error, dict):
        for key in ("timestamp", "created_at"):
            value = system_error.get(key)
            if isinstance(value, str) and value:
                return value
    return "unknown"


def migrate_legacy_reviewer_error(
    root: Path,
    workflow: Workflow,
    state: dict[str, Any],
) -> dict[str, Any] | None:
    if state.get("status") != "ERROR" or not state.get("current_phase"):
        return None
    phase_id = str(state["current_phase"])
    if phase_id not in {phase.id for phase in workflow.phases}:
        return None
    migrated: list[tuple[Path, dict[str, Any], dict[str, Any]]] = []
    semantic_attempts: list[int] = []
    for path in sorted((root / ".cw" / "reviews").glob(f"{phase_id}-*.json")):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            data = load_json(path)
        except CwError:
            continue
        if not isinstance(data, dict):
            continue
        if data.get("kind") == "semantic_review":
            attempt = data.get("attempt")
            if isinstance(attempt, int) and not isinstance(attempt, bool) and attempt > 0:
                semantic_attempts.append(attempt)
            continue
        system_error = _legacy_review_error(data)
        if system_error is None:
            continue
        created_at = _timestamp(data)
        metadata = classify_legacy_infrastructure_error(
            system_error,
            phase=phase_id,
            operation="review",
            occurred_at=created_at,
        )
        if metadata is None:
            metadata = classify_legacy_infrastructure_error(
                state.get("last_error"),
                phase=phase_id,
                operation="review",
                occurred_at=created_at,
            )
        if metadata is None:
            continue
        attempt = data.get("attempt")
        normalized = {
            "schema_version": SCHEMA_VERSION,
            "workflow": workflow.id,
            "phase": phase_id,
            "attempt": attempt if isinstance(attempt, int) and attempt > 0 else int(state.get("attempt", 0)) or 1,
            "kind": "infrastructure_error",
            "error_code": metadata["error_code"],
            "error": redact(str(system_error)) or "Legacy reviewer infrastructure failure",
            "details": redact(str(state.get("last_error") or "")) or None,
            "created_at": created_at,
        }
        migrated.append((path, normalized, metadata))
    if not migrated:
        return None

    for path, normalized, _ in migrated:
        atomic_json(path, normalized)
    metadata = migrated[-1][2]
    current_attempt = state.get("attempt", 0)
    if isinstance(current_attempt, bool) or not isinstance(current_attempt, int):
        current_attempt = 0
    # Legacy prototypes counted reviewer transport invocations as semantic
    # attempts. Remove each migrated infrastructure-only record while retaining
    # any semantic reviews that are already represented on disk.
    corrected_attempt = max(0, current_attempt - len(migrated))
    state["attempt"] = max(len(semantic_attempts), corrected_attempt)
    state["infrastructure_error"] = metadata
    state.setdefault("history", []).append({
        "timestamp": utc_now(),
        "phase": phase_id,
        "action": "infrastructure_error_migrated",
        "operation": "review",
        "error_code": metadata["error_code"],
        "review": migrated[-1][0].relative_to(root).as_posix(),
    })
    record_diagnostic(
        root,
        CwError(
            "Migrated legacy reviewer infrastructure failure",
            ErrorCode(metadata["error_code"]),
            "Run: cw retry",
            details=str(state.get("last_error") or migrated[-1][1]["error"]),
        ),
        source="repair-migration",
    )
    return metadata
