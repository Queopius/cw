from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from cw.core.authorization import OperationContext, validate_authorization
from cw.core.errors import CwError, ErrorCode
from cw.core.initialize import backup_metadata
from cw.core.layout import safe_directory
from cw.core.platform import process_is_alive
from cw.core.state import load_state, save_state
from cw.core.utils import (
    atomic_json_new,
    load_json,
    safe_project_path,
    sha256_bytes,
    sha256_file,
    utc_now,
)
from cw.core.workflow import load_workflow, workflow_hash
from cw.execution.runs import load_active_run

RECONCILIATION_DIRECTORY = ".cw/retry-reconciliations"
RETRY_ID = re.compile(r"rt-[0-9a-f]{32}")
SHA256 = re.compile(r"sha256:[0-9a-f]{64}")
TERMINAL_ACTIONS = {"retry_failed", "retry_completed", "retry_reconciled"}
RETRY_RECONCILIATION_AUTHORIZATION = "retry.reconciliation.apply"


def _canonical_sha256(value: dict[str, Any]) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return sha256_bytes(raw)


def _require_current_cas(root: Path, expected_state_sha256: str, expected_workflow_sha256: str) -> None:
    if sha256_file(root / ".cw/state.json") != expected_state_sha256:
        raise CwError("Workflow state changed during retry reconciliation", ErrorCode.STALE_STATE_SHA)
    if workflow_hash(root / ".codex/workflow/phases.yaml") != expected_workflow_sha256:
        raise CwError("Workflow plan changed during retry reconciliation", ErrorCode.STALE_WORKFLOW_SHA)


def _stable_process_observation(value: Any) -> Any:
    if not isinstance(value, dict):
        return value
    return {key: item for key, item in value.items() if key != "operation_lock"}


def _open_retry_events(history: list[Any]) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    starts: dict[str, dict[str, Any]] = {}
    legacy: list[dict[str, Any]] = []
    terminal: set[str] = set()
    for index, event in enumerate(history):
        if not isinstance(event, dict):
            continue
        action = event.get("action")
        retry_id = event.get("retry_id")
        if action == "retry_started":
            if isinstance(retry_id, str) and RETRY_ID.fullmatch(retry_id):
                starts[retry_id] = {"index": index, "event": event}
            else:
                legacy.append({"index": index, "event": event})
        elif action in TERMINAL_ACTIONS and isinstance(retry_id, str):
            terminal.add(retry_id)
    return {key: value for key, value in starts.items() if key not in terminal}, legacy


def _process_snapshot(root: Path, event: dict[str, Any], *, own_lock: bool) -> dict[str, Any]:
    supervisor_pid = event.get("supervisor_pid")
    if isinstance(supervisor_pid, bool) or not isinstance(supervisor_pid, int) or supervisor_pid <= 0:
        return {"classification": "INDETERMINATE", "reason_code": "OWNER_IDENTITY_MISSING"}
    if process_is_alive(supervisor_pid):
        return {
            "classification": "ACTIVE",
            "reason_code": "RETRY_SUPERVISOR_ALIVE",
            "supervisor_pid": supervisor_pid,
        }

    lock_path = root / ".cw/locks/operation.lock"
    lock_observation: dict[str, Any] = {"status": "absent"}
    if lock_path.exists() or lock_path.is_symlink():
        if lock_path.is_symlink() or not lock_path.is_file():
            return {"classification": "INDETERMINATE", "reason_code": "UNSAFE_OPERATION_LOCK"}
        try:
            lock = load_json(lock_path)
            lock_pid = lock.get("pid") if isinstance(lock, dict) else None
            lock_operation = lock.get("operation") if isinstance(lock, dict) else None
        except CwError:
            return {"classification": "INDETERMINATE", "reason_code": "INVALID_OPERATION_LOCK"}
        if own_lock and lock_pid == os.getpid() and lock_operation == "retry-reconcile":
            lock_observation = {"status": "held_by_reconciler", "pid": lock_pid}
        elif isinstance(lock_pid, int) and not isinstance(lock_pid, bool) and process_is_alive(lock_pid):
            return {
                "classification": "ACTIVE",
                "reason_code": "OPERATION_LOCK_OWNER_ALIVE",
                "lock_operation": lock_operation,
            }
        else:
            if isinstance(lock_pid, bool) or not isinstance(lock_pid, int) or lock_pid <= 0:
                return {"classification": "INDETERMINATE", "reason_code": "OPERATION_LOCK_OWNER_UNKNOWN"}
            lock_observation = {
                "status": "stale_owner_not_alive",
                "pid": lock_pid,
                "operation": lock_operation,
            }

    try:
        active_run = load_active_run(root)
    except CwError:
        return {"classification": "INDETERMINATE", "reason_code": "ACTIVE_RUN_METADATA_INVALID"}
    if active_run is not None:
        run_pids = [active_run.get(key) for key in ("supervisor_pid", "process_pid")]
        if any(
            process_is_alive(pid)
            for pid in run_pids
            if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0
        ):
            return {
                "classification": "ACTIVE",
                "reason_code": "ACTIVE_RUN_PROCESS_ALIVE",
                "run_id": active_run.get("run_id"),
            }
        expected_roles = {event.get("operation")}
        if event.get("operation") == "verification":
            # Verification recovery deterministically hands off to the review
            # command after readiness is regenerated. The managed run still
            # carries this retry ID, phase, and supervisor identity.
            expected_roles.add("review")
        if (
            active_run.get("retry_id") != event.get("retry_id")
            or active_run.get("phase") != event.get("phase")
            or active_run.get("role") not in expected_roles
            or active_run.get("supervisor_pid") != supervisor_pid
            or active_run.get("process_pid") is None
            or isinstance(active_run.get("process_pid"), bool)
            or not isinstance(active_run.get("process_pid"), int)
            or active_run.get("process_pid") <= 0
        ):
            return {
                "classification": "INDETERMINATE",
                "reason_code": "ORPHANED_RUN_IDENTITY_INSUFFICIENT",
                "run_id": active_run.get("run_id"),
            }
        run_observation = {
            "run_id": active_run.get("run_id"),
            "role": active_run.get("role"),
            "retry_id": active_run.get("retry_id"),
            "process_pid": active_run.get("process_pid"),
            "status": active_run.get("status"),
            "process_status": "not_alive",
        }
    else:
        run_observation = {"status": "absent"}
        if event.get("operation") == "verification":
            return {
                "classification": "INDETERMINATE",
                "reason_code": "VERIFICATION_CHILD_TRACKING_UNAVAILABLE",
            }
        if event.get("process_tracking") != "cw-managed-run-v1":
            return {
                "classification": "INDETERMINATE",
                "reason_code": "MANAGED_PROCESS_TRACKING_UNAVAILABLE",
            }

    session_id = event.get("session_id")
    session_path = root / ".cw/runtime/implementer-session.json"
    session_observation: dict[str, Any] = {"status": "absent"}
    if session_path.exists() or session_path.is_symlink():
        if session_path.is_symlink() or not session_path.is_file():
            return {"classification": "INDETERMINATE", "reason_code": "UNSAFE_SESSION_METADATA"}
        try:
            session = load_json(session_path)
        except CwError:
            return {"classification": "INDETERMINATE", "reason_code": "INVALID_SESSION_METADATA"}
        if isinstance(session, dict) and session.get("session_id") == session_id:
            owner_pid = session.get("owner_pid")
            if isinstance(owner_pid, bool) or not isinstance(owner_pid, int) or owner_pid <= 0:
                return {"classification": "INDETERMINATE", "reason_code": "SESSION_OWNER_UNKNOWN"}
            if process_is_alive(owner_pid):
                return {
                    "classification": "ACTIVE",
                    "reason_code": "IMPLEMENTER_SESSION_OWNER_ALIVE",
                    "session_id": session_id,
                }
            session_observation = {
                "status": "stale_owner_not_alive",
                "session_id": session_id,
                "owner_pid": owner_pid if isinstance(owner_pid, int) else None,
            }
        else:
            return {"classification": "INDETERMINATE", "reason_code": "SESSION_IDENTITY_MISMATCH"}

    return {
        "classification": "INTERRUPTED",
        "reason_code": "OWNER_AND_MANAGED_PROCESSES_ABSENT",
        "supervisor_pid": supervisor_pid,
        "session": session_observation,
        "operation_lock": lock_observation,
        "active_run": run_observation,
    }


def _inspect_target(
    root: Path,
    retry_id: str,
    reason: str,
    *,
    expected_state_sha256: str | None = None,
    expected_workflow_sha256: str | None = None,
    own_lock: bool = False,
) -> dict[str, Any]:
    if not RETRY_ID.fullmatch(retry_id):
        raise CwError("Retry identifier is invalid", ErrorCode.USAGE_ERROR, exit_code=2)
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 1000:
        raise CwError("A concise reconciliation reason is required", ErrorCode.USAGE_ERROR, exit_code=2)
    workflow = load_workflow(root)
    state = load_state(root)
    from cw.core.audit import audit_history

    audit_history(root, workflow, state)
    state_path = root / ".cw/state.json"
    plan_path = root / ".codex/workflow/phases.yaml"
    current_state_sha = sha256_file(state_path)
    current_workflow_sha = workflow_hash(plan_path)
    if expected_state_sha256 is not None and expected_state_sha256 != current_state_sha:
        raise CwError("Workflow state changed after retry reconciliation preview", ErrorCode.STALE_STATE_SHA)
    if expected_workflow_sha256 is not None and expected_workflow_sha256 != current_workflow_sha:
        raise CwError("Workflow plan changed after retry reconciliation preview", ErrorCode.STALE_WORKFLOW_SHA)

    history = state.get("history")
    if not isinstance(history, list):
        raise CwError("Workflow history is invalid", ErrorCode.INVALID_STATE)
    open_retries, legacy = _open_retry_events(history)
    matching = open_retries.get(retry_id)
    if matching is None:
        runtime = safe_directory(root / ".cw", ".cw")
        directory = runtime / "retry-reconciliations"
        if directory.exists() or directory.is_symlink():
            safe_directory(directory, RECONCILIATION_DIRECTORY)
        existing = directory / f"{retry_id}.json"
        if existing.is_file() and not existing.is_symlink():
            receipt = load_json(existing)
            event = next((item for item in history if isinstance(item, dict)
                          and item.get("action") == "retry_reconciled"
                          and item.get("retry_id") == retry_id), None)
            if event is not None and isinstance(receipt, dict):
                return {
                    "classification": "ALREADY_RECONCILED",
                    "reason_code": "RECONCILIATION_RECEIPT_VERIFIED",
                    "retry_id": retry_id,
                    "current_state_sha256": current_state_sha,
                    "current_workflow_sha256": current_workflow_sha,
                    "receipt_reference": existing.relative_to(root).as_posix(),
                    "receipt_sha256": sha256_file(existing),
                    "idempotent_replay": True,
                }
        raise CwError("Retry is not an unresolved identified operation", ErrorCode.INVALID_STATE)
    if legacy:
        return {
            "classification": "INDETERMINATE",
            "reason_code": "LEGACY_UNRESOLVED_RETRIES_PRESENT",
            "retry_id": retry_id,
            "legacy_retry_count": len(legacy),
            "current_state_sha256": current_state_sha,
            "current_workflow_sha256": current_workflow_sha,
        }
    if len(open_retries) != 1:
        return {
            "classification": "INDETERMINATE",
            "reason_code": "MULTIPLE_UNRESOLVED_RETRIES",
            "retry_id": retry_id,
            "unresolved_retry_ids": sorted(open_retries),
            "current_state_sha256": current_state_sha,
            "current_workflow_sha256": current_workflow_sha,
        }

    start_index = matching["index"]
    start_event = matching["event"]
    infrastructure = state.get("infrastructure_error")
    if (
        start_index != len(history) - 1
        or state.get("workflow_id") != workflow.id
        or state.get("workflow_sha256") != current_workflow_sha
        or state.get("current_phase") != start_event.get("phase")
        or state.get("status") != "ERROR"
        or not isinstance(infrastructure, dict)
        or infrastructure.get("retry_id") != retry_id
        or infrastructure.get("retryable") is not True
        or infrastructure.get("retry_outcome") != "started"
        or infrastructure.get("retry_started_at") != start_event.get("timestamp")
        or infrastructure.get("retry_attempt") != start_event.get("retry_attempt")
        or infrastructure.get("retry_started_operation") != start_event.get("operation")
        or infrastructure.get("phase") != start_event.get("phase")
        or infrastructure.get("semantic_attempt") != start_event.get("semantic_attempt")
        or infrastructure.get("revision_attempt") != start_event.get("revision_attempt")
        or infrastructure.get("session_id") != start_event.get("session_id")
    ):
        return {
            "classification": "INDETERMINATE",
            "reason_code": "STATE_AND_HISTORY_DIVERGE",
            "retry_id": retry_id,
            "current_state_sha256": current_state_sha,
            "current_workflow_sha256": current_workflow_sha,
        }

    operation_state = _process_snapshot(root, start_event, own_lock=own_lock)
    report: dict[str, Any] = {
        "classification": operation_state["classification"],
        "reason_code": operation_state["reason_code"],
        "retry_id": retry_id,
        "retry_attempt": start_event.get("retry_attempt"),
        "operation": start_event.get("operation"),
        "phase": start_event.get("phase"),
        "retry_start_index": start_index,
        "retry_start_sha256": sha256_bytes(
            json.dumps(start_event, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ),
        "current_state_sha256": current_state_sha,
        "current_workflow_sha256": current_workflow_sha,
        "process_observation": operation_state,
    }
    if report["classification"] != "INTERRUPTED":
        return report
    runtime = safe_directory(root / ".cw", ".cw")
    receipt_directory = runtime / "retry-reconciliations"
    if receipt_directory.exists() or receipt_directory.is_symlink():
        safe_directory(receipt_directory, RECONCILIATION_DIRECTORY)
        prepared_path = receipt_directory / f"{retry_id}.json"
        if prepared_path.exists() or prepared_path.is_symlink():
            if prepared_path.is_symlink() or not prepared_path.is_file():
                raise CwError("Retry reconciliation receipt path is unsafe", ErrorCode.INTEGRITY_ERROR)
            prepared = validate_retry_reconciliation_receipt(
                root,
                prepared_path.relative_to(root).as_posix(),
                sha256_file(prepared_path),
                retry_id=retry_id,
                retry_attempt=int(start_event["retry_attempt"]),
                operation=str(start_event["operation"]),
                phase=start_event.get("phase"),
            )
            if (
                prepared.get("workflow_id") != workflow.id
                or prepared.get("expected_state_sha256") != current_state_sha
                or prepared.get("expected_workflow_sha256") != current_workflow_sha
                or prepared.get("retry_start_index") != start_index
                or prepared.get("retry_start_sha256") != report["retry_start_sha256"]
                or prepared.get("reason") != reason.strip()
            ):
                return {
                    **report,
                    "classification": "INDETERMINATE",
                    "reason_code": "PREPARED_RECEIPT_CONTEXT_MISMATCH",
                }
            report.update({
                "reason_code": "PREPARED_RECONCILIATION_RECOVERABLE",
                "proposal": prepared["proposal"],
                "proposal_sha256": prepared["proposal_sha256"],
                "prepared_receipt_reference": prepared_path.relative_to(root).as_posix(),
                "prepared_receipt_sha256": sha256_file(prepared_path),
                "next_action": "A previously authorized reconciliation receipt can be resumed with the exact proposal SHA-256.",
            })
            return report
    proposal = {
        "kind": "retry_reconciliation_proposal",
        "schema_version": 1,
        "workflow_id": workflow.id,
        "phase": start_event.get("phase"),
        "retry_id": retry_id,
        "retry_attempt": start_event.get("retry_attempt"),
        "operation": start_event.get("operation"),
        "retry_start_index": start_index,
        "retry_start_sha256": report["retry_start_sha256"],
        "expected_state_sha256": current_state_sha,
        "expected_workflow_sha256": current_workflow_sha,
        "process_observation": operation_state,
        "disposition": "interrupted",
        "reason": reason.strip(),
    }
    report["proposal"] = proposal
    report["proposal_sha256"] = _canonical_sha256(proposal)
    report["next_action"] = "Human authorization is required before applying reconciliation."
    return report


def preview_retry_reconciliation(
    root: Path,
    retry_id: str,
    reason: str,
    *,
    expected_state_sha256: str | None = None,
    expected_workflow_sha256: str | None = None,
) -> dict[str, Any]:
    return _inspect_target(
        root, retry_id, reason,
        expected_state_sha256=expected_state_sha256,
        expected_workflow_sha256=expected_workflow_sha256,
    )


def list_retry_reconciliation_candidates(root: Path) -> dict[str, Any]:
    workflow = load_workflow(root)
    state = load_state(root)
    history = state.get("history")
    if not isinstance(history, list):
        raise CwError("Workflow history is invalid", ErrorCode.INVALID_STATE)
    open_retries, legacy = _open_retry_events(history)
    state_sha = sha256_file(root / ".cw/state.json")
    workflow_sha = workflow_hash(root / ".codex/workflow/phases.yaml")
    candidates: list[dict[str, Any]] = []
    for retry_id, selected in open_retries.items():
        event = selected["event"]
        inspected = _inspect_target(
            root,
            retry_id,
            "Read-only retry reconciliation candidate discovery",
            expected_state_sha256=state_sha,
            expected_workflow_sha256=workflow_sha,
        )
        candidates.append({
            "retry_id": retry_id,
            "retry_attempt": event.get("retry_attempt"),
            "phase": event.get("phase"),
            "operation": event.get("operation"),
            "timestamp": event.get("timestamp"),
            "classification": inspected["classification"],
            "reason_code": inspected["reason_code"],
        })
    for selected in legacy:
        event = selected["event"]
        candidates.append({
            "retry_id": None,
            "retry_attempt": None,
            "phase": event.get("phase"),
            "operation": event.get("operation"),
            "timestamp": event.get("timestamp"),
            "classification": "INDETERMINATE",
            "reason_code": "LEGACY_RETRY_IDENTITY_MISSING",
        })
    return {
        "classification": "NO_UNRESOLVED_RETRIES" if not candidates else "CANDIDATES_FOUND",
        "current_state_sha256": state_sha,
        "current_workflow_sha256": workflow_sha,
        "candidates": candidates,
        "workflow_id": workflow.id,
        "state_status": state.get("status"),
    }


def _receipt_path(root: Path, retry_id: str) -> Path:
    runtime = safe_directory(root / ".cw", ".cw")
    directory = safe_directory(runtime / "retry-reconciliations", RECONCILIATION_DIRECTORY, create=True)
    return directory / f"{retry_id}.json"


def _existing_receipt_path(root: Path, retry_id: str) -> Path | None:
    runtime = safe_directory(root / ".cw", ".cw")
    directory = runtime / "retry-reconciliations"
    if not directory.exists() and not directory.is_symlink():
        return None
    safe_directory(directory, RECONCILIATION_DIRECTORY)
    path = directory / f"{retry_id}.json"
    return path if path.exists() or path.is_symlink() else None


def apply_retry_reconciliation(
    root: Path,
    retry_id: str,
    reason: str,
    *,
    expected_state_sha256: str,
    expected_workflow_sha256: str,
    proposal_sha256: str,
    authorization: OperationContext | None,
) -> dict[str, Any]:
    if not SHA256.fullmatch(expected_state_sha256) or not SHA256.fullmatch(expected_workflow_sha256):
        raise CwError("Exact workflow and state SHA-256 values are required", ErrorCode.USAGE_ERROR, exit_code=2)
    if not SHA256.fullmatch(proposal_sha256):
        raise CwError("Exact reconciliation proposal SHA-256 is required", ErrorCode.USAGE_ERROR, exit_code=2)
    if authorization is None:
        raise CwError("Explicit human authorization is required", ErrorCode.AUTHORIZATION_REQUIRED)
    grant = validate_authorization(
        authorization.authorization,
        action=RETRY_RECONCILIATION_AUTHORIZATION,
        resource_id=proposal_sha256,
    )
    if (
        authorization.requested_capability != RETRY_RECONCILIATION_AUTHORIZATION
        or authorization.operation_id != retry_id
        or grant.operation_id != retry_id
        or authorization.actor != grant.actor
    ):
        raise CwError("Authorization is not bound to this retry reconciliation", ErrorCode.AUTHORIZATION_REQUIRED)
    authorization_evidence = grant.as_evidence()
    authorization_sha256 = _canonical_sha256(authorization_evidence)
    completed_receipt_path = _existing_receipt_path(root, retry_id)
    if completed_receipt_path is not None:
        if completed_receipt_path.is_symlink() or not completed_receipt_path.is_file():
            raise CwError("Retry reconciliation receipt path is unsafe", ErrorCode.INTEGRITY_ERROR)
        current_state = load_state(root)
        completed_event = next((
            item for item in current_state.get("history", [])
            if isinstance(item, dict)
            and item.get("action") == "retry_reconciled"
            and item.get("retry_id") == retry_id
        ), None)
        if completed_event is not None:
            completed_receipt = load_json(completed_receipt_path)
            if not isinstance(completed_receipt, dict):
                raise CwError("Retry reconciliation receipt is invalid", ErrorCode.INTEGRITY_ERROR)
            receipt = validate_retry_reconciliation_receipt(
                root,
                completed_receipt_path.relative_to(root).as_posix(),
                sha256_file(completed_receipt_path),
                retry_id=retry_id,
                retry_attempt=int(completed_receipt.get("retry_attempt", 0)),
                operation=str(completed_receipt.get("operation", "")),
                phase=completed_receipt.get("phase"),
            )
            if (
                receipt.get("proposal_sha256") != proposal_sha256
                or receipt.get("expected_state_sha256") != expected_state_sha256
                or receipt.get("expected_workflow_sha256") != expected_workflow_sha256
                or receipt.get("reason") != reason.strip()
            ):
                raise CwError("Completed reconciliation receipt conflicts with this request", ErrorCode.OPERATION_CONFLICT)
            from cw.core.audit import audit_history

            audit_history(root, load_workflow(root), current_state)
            return {
                "classification": "ALREADY_RECONCILED",
                "retry_id": retry_id,
                "changed": False,
                "idempotent_replay": True,
                "receipt_reference": completed_receipt_path.relative_to(root).as_posix(),
                "receipt_sha256": sha256_file(completed_receipt_path),
                "authorization_sha256": receipt.get("authorization_sha256"),
                "next_action": "cw retry --json",
            }
    authorized_preview = _inspect_target(
        root,
        retry_id,
        reason,
        expected_state_sha256=expected_state_sha256,
        expected_workflow_sha256=expected_workflow_sha256,
    )
    if (
        authorized_preview.get("classification") != "INTERRUPTED"
        or authorized_preview.get("proposal_sha256") != proposal_sha256
    ):
        raise CwError("Retry reconciliation proposal is no longer current", ErrorCode.STALE_STATE_SHA)

    from cw.core.locking import operation_lock

    with operation_lock(root, "retry-reconcile"):
        existing_path = _receipt_path(root, retry_id)
        prepared_receipt: dict[str, Any] | None = None
        if existing_path.exists() or existing_path.is_symlink():
            if existing_path.is_symlink() or not existing_path.is_file():
                raise CwError("Retry reconciliation receipt path is unsafe", ErrorCode.INTEGRITY_ERROR)
            existing = load_json(existing_path)
            state = load_state(root)
            event = next((item for item in state.get("history", []) if isinstance(item, dict)
                          and item.get("action") == "retry_reconciled"
                          and item.get("retry_id") == retry_id), None)
            if (
                isinstance(existing, dict)
                and existing.get("proposal_sha256") == proposal_sha256
                and event is not None
                and event.get("receipt_sha256") == sha256_file(existing_path)
            ):
                from cw.core.audit import audit_history

                audit_history(root, load_workflow(root), state)
                return {
                    "classification": "ALREADY_RECONCILED",
                    "retry_id": retry_id,
                    "changed": False,
                    "idempotent_replay": True,
                    "receipt_reference": existing_path.relative_to(root).as_posix(),
                    "receipt_sha256": sha256_file(existing_path),
                    "authorization_sha256": existing.get("authorization_sha256"),
                    "next_action": "cw retry --json",
                }
            if isinstance(existing, dict):
                validate_retry_reconciliation_receipt(
                    root,
                    existing_path.relative_to(root).as_posix(),
                    sha256_file(existing_path),
                    retry_id=retry_id,
                    retry_attempt=int(existing.get("retry_attempt", 0)),
                    operation=str(existing.get("operation", "")),
                    phase=existing.get("phase"),
                )
                if (
                    existing.get("proposal_sha256") != proposal_sha256
                    or existing.get("expected_state_sha256") != expected_state_sha256
                    or existing.get("expected_workflow_sha256") != expected_workflow_sha256
                    or existing.get("reason") != reason.strip()
                ):
                    raise CwError("A prepared reconciliation receipt conflicts with this request", ErrorCode.OPERATION_CONFLICT)
                prepared_receipt = existing

        if prepared_receipt is not None:
            # The durable receipt is the authorization and intent record for
            # this exact operation. A retry of its interrupted state commit
            # must preserve that original authority in the terminal event.
            authorization_evidence = prepared_receipt["authorization"]
            authorization_sha256 = prepared_receipt["authorization_sha256"]

        current_preview = _inspect_target(
            root, retry_id, reason,
            expected_state_sha256=expected_state_sha256,
            expected_workflow_sha256=expected_workflow_sha256,
            own_lock=True,
        )
        if current_preview.get("classification") != "INTERRUPTED":
            raise CwError(
                "Retry reconciliation evidence is insufficient or the operation is active",
                ErrorCode.INVALID_STATE,
                details=str(current_preview.get("reason_code")),
            )
        if (
            current_preview.get("retry_start_sha256") != authorized_preview.get("retry_start_sha256")
            or current_preview.get("current_state_sha256") != authorized_preview.get("current_state_sha256")
            or current_preview.get("current_workflow_sha256") != authorized_preview.get("current_workflow_sha256")
            or _stable_process_observation(current_preview.get("process_observation"))
            != _stable_process_observation(authorized_preview.get("process_observation"))
        ):
            raise CwError("Retry process or identity changed after authorization", ErrorCode.OPERATION_CONFLICT)

        receipt_path = _receipt_path(root, retry_id)
        receipt_ref = receipt_path.relative_to(root).as_posix()
        if prepared_receipt is not None:
            receipt = prepared_receipt
            backup_reference = str(receipt["backup"])
        else:
            backup = backup_metadata(root)
            backup_reference = backup.relative_to(root).as_posix()
            backup_state = backup / "state.json"
            if not backup_state.is_file() or backup_state.is_symlink() or sha256_file(backup_state) != expected_state_sha256:
                raise CwError("Retry reconciliation backup did not preserve the expected state", ErrorCode.INTEGRITY_ERROR)
            _require_current_cas(root, expected_state_sha256, expected_workflow_sha256)
            receipt = {
                "kind": "retry_reconciliation_receipt",
                "schema_version": 1,
                "workflow_id": authorized_preview["proposal"]["workflow_id"],
                "phase": authorized_preview.get("phase"),
                "retry_id": retry_id,
                "retry_attempt": authorized_preview.get("retry_attempt"),
                "operation": authorized_preview.get("operation"),
                "disposition": "interrupted",
                "proposal_sha256": proposal_sha256,
                "expected_state_sha256": expected_state_sha256,
                "expected_workflow_sha256": expected_workflow_sha256,
                "retry_start_index": authorized_preview.get("retry_start_index"),
                "retry_start_sha256": authorized_preview.get("retry_start_sha256"),
                "process_observation": authorized_preview.get("process_observation"),
                "application_observation": current_preview.get("process_observation"),
                "proposal": authorized_preview["proposal"],
                "reason": reason.strip(),
                "authorization": authorization_evidence,
                "authorization_sha256": authorization_sha256,
                "backup": backup_reference,
                "created_at": utc_now(),
            }
            atomic_json_new(receipt_path, receipt)
        _require_current_cas(root, expected_state_sha256, expected_workflow_sha256)
        state = load_state(root)
        receipt_sha = sha256_file(receipt_path)
        event = {
            "timestamp": utc_now(),
            "phase": authorized_preview.get("phase"),
            "action": "retry_reconciled",
            "retry_id": retry_id,
            "retry_attempt": authorized_preview.get("retry_attempt"),
            "operation": authorized_preview.get("operation"),
            "disposition": "interrupted",
            "authorization_sha256": authorization_sha256,
            "receipt": receipt_ref,
            "receipt_sha256": receipt_sha,
            "reason": reason.strip(),
        }
        state["history"].append(event)
        metadata = state.get("infrastructure_error")
        if not isinstance(metadata, dict) or metadata.get("retry_id") != retry_id:
            raise CwError("Retry diagnostic changed before reconciliation commit", ErrorCode.STALE_STATE_SHA)
        metadata["retry_outcome"] = "interrupted"
        metadata["retry_reconciliation"] = receipt_ref
        metadata["retry_reconciled_at"] = event["timestamp"]
        from cw.core.audit import audit_history

        audit_history(root, load_workflow(root), state)
        save_state(root, state)
        return {
            "classification": "INTERRUPTED",
            "retry_id": retry_id,
            "changed": True,
            "idempotent_replay": False,
            "receipt_reference": receipt_ref,
            "receipt_sha256": receipt_sha,
            "authorization_sha256": authorization_sha256,
            "backup": backup_reference,
            "next_action": "cw retry --json",
        }


def validate_retry_reconciliation_receipt(
    root: Path,
    reference: str,
    expected_sha256: str,
    *,
    retry_id: str,
    retry_attempt: int,
    operation: str,
    phase: str | None,
) -> dict[str, Any]:
    if not reference.startswith(f"{RECONCILIATION_DIRECTORY}/"):
        raise CwError("Retry reconciliation receipt reference is invalid", ErrorCode.INVALID_STATE)
    path = safe_project_path(root, reference, must_exist=True)
    if path.is_symlink() or not path.is_file() or sha256_file(path) != expected_sha256:
        raise CwError("Retry reconciliation receipt integrity is invalid", ErrorCode.INTEGRITY_ERROR)
    receipt = load_json(path)
    required = {
        "kind", "schema_version", "workflow_id", "phase", "retry_id", "retry_attempt",
        "operation", "disposition", "proposal_sha256", "expected_state_sha256",
        "expected_workflow_sha256", "retry_start_index", "retry_start_sha256",
        "process_observation", "application_observation", "proposal", "reason", "authorization",
        "authorization_sha256", "backup", "created_at",
    }
    proposal_fields = {
        "kind", "schema_version", "workflow_id", "phase", "retry_id", "retry_attempt",
        "operation", "retry_start_index", "retry_start_sha256", "expected_state_sha256",
        "expected_workflow_sha256", "process_observation", "disposition", "reason",
    }
    proposal = receipt.get("proposal") if isinstance(receipt, dict) else None
    if (
        not isinstance(receipt, dict)
        or set(receipt) != required
        or receipt.get("kind") != "retry_reconciliation_receipt"
        or isinstance(receipt.get("schema_version"), bool)
        or not isinstance(receipt.get("schema_version"), int)
        or receipt.get("schema_version") != 1
        or receipt.get("retry_id") != retry_id
        or isinstance(receipt.get("retry_attempt"), bool)
        or not isinstance(receipt.get("retry_attempt"), int)
        or receipt.get("retry_attempt") < 1
        or receipt.get("retry_attempt") != retry_attempt
        or receipt.get("operation") != operation
        or receipt.get("phase") != phase
        or receipt.get("disposition") != "interrupted"
        or not isinstance(receipt.get("reason"), str)
        or not receipt["reason"].strip()
        or any(not isinstance(receipt.get(key), str) or not SHA256.fullmatch(receipt[key])
               for key in ("proposal_sha256", "expected_state_sha256", "expected_workflow_sha256", "retry_start_sha256"))
        or not isinstance(receipt.get("process_observation"), dict)
        or receipt["process_observation"].get("classification") != "INTERRUPTED"
        or not isinstance(receipt.get("application_observation"), dict)
        or receipt["application_observation"].get("classification") != "INTERRUPTED"
        or not isinstance(receipt["application_observation"].get("operation_lock"), dict)
        or receipt["application_observation"]["operation_lock"].get("status") != "held_by_reconciler"
        or _stable_process_observation(receipt.get("application_observation"))
        != _stable_process_observation(receipt.get("process_observation"))
        or not isinstance(proposal, dict)
        or set(proposal) != proposal_fields
        or proposal.get("kind") != "retry_reconciliation_proposal"
        or isinstance(proposal.get("schema_version"), bool)
        or not isinstance(proposal.get("schema_version"), int)
        or proposal.get("schema_version") != 1
        or isinstance(proposal.get("retry_attempt"), bool)
        or not isinstance(proposal.get("retry_attempt"), int)
        or proposal.get("retry_attempt") < 1
        or isinstance(receipt.get("retry_start_index"), bool)
        or not isinstance(receipt.get("retry_start_index"), int)
        or receipt.get("retry_start_index") < 0
        or isinstance(proposal.get("retry_start_index"), bool)
        or not isinstance(proposal.get("retry_start_index"), int)
        or proposal.get("retry_start_index") < 0
        or receipt.get("proposal_sha256") != _canonical_sha256(proposal)
        or proposal.get("workflow_id") != receipt.get("workflow_id")
        or proposal.get("phase") != receipt.get("phase")
        or proposal.get("retry_id") != retry_id
        or proposal.get("retry_attempt") != retry_attempt
        or proposal.get("operation") != operation
        or proposal.get("retry_start_index") != receipt.get("retry_start_index")
        or proposal.get("expected_state_sha256") != receipt.get("expected_state_sha256")
        or proposal.get("expected_workflow_sha256") != receipt.get("expected_workflow_sha256")
        or proposal.get("retry_start_sha256") != receipt.get("retry_start_sha256")
        or proposal.get("process_observation") != receipt.get("process_observation")
        or proposal.get("disposition") != receipt.get("disposition")
        or proposal.get("reason") != receipt.get("reason")
        or not isinstance(receipt.get("authorization"), dict)
        or set(receipt["authorization"]) != {
            "action", "resource_id", "operation_id", "actor_id", "actor_origin",
            "issued_at", "expires_at", "authorization_nonce",
        }
        or receipt["authorization"].get("action") != RETRY_RECONCILIATION_AUTHORIZATION
        or receipt["authorization"].get("resource_id") != receipt.get("proposal_sha256")
        or receipt["authorization"].get("operation_id") != retry_id
        or not isinstance(receipt["authorization"].get("actor_id"), str)
        or re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", receipt["authorization"]["actor_id"]) is None
        or receipt["authorization"].get("actor_origin") not in {"human_cli", "chatgpt_app", "codex_plugin"}
        or not isinstance(receipt["authorization"].get("issued_at"), str)
        or not isinstance(receipt["authorization"].get("expires_at"), str)
        or not isinstance(receipt["authorization"].get("authorization_nonce"), str)
        or re.fullmatch(r"[0-9a-f]{32}", receipt["authorization"]["authorization_nonce"]) is None
        or receipt.get("authorization_sha256") != _canonical_sha256(receipt["authorization"])
    ):
        raise CwError("Retry reconciliation receipt is inconsistent", ErrorCode.INVALID_STATE)
    backup_reference = receipt.get("backup")
    if not isinstance(backup_reference, str) or not backup_reference.startswith(".cw/backups/"):
        raise CwError("Retry reconciliation backup reference is invalid", ErrorCode.INVALID_STATE)
    backup_state = safe_project_path(root, f"{backup_reference}/state.json", must_exist=True)
    if backup_state.is_symlink() or sha256_file(backup_state) != receipt.get("expected_state_sha256"):
        raise CwError("Retry reconciliation backup does not match the pre-state", ErrorCode.INTEGRITY_ERROR)
    backup_workflow = safe_project_path(root, f"{backup_reference}/phases.yaml", must_exist=True)
    if (
        backup_workflow.is_symlink()
        or not backup_workflow.is_file()
        or workflow_hash(backup_workflow) != receipt.get("expected_workflow_sha256")
    ):
        raise CwError("Retry reconciliation backup does not match the pre-plan", ErrorCode.INTEGRITY_ERROR)
    return receipt
