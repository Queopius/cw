from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from cw import __version__

from .errors import CwError, ErrorCode
from .gates import validate_gate
from .layout import safe_file
from .models import Phase, Workflow, WorkflowState
from .schema import SCHEMA_VERSION, schema_version
from .utils import atomic_json, load_json, utc_now
from .workflow import workflow_hash

TRANSITIONS: dict[WorkflowState, set[WorkflowState]] = {
    WorkflowState.UNINITIALIZED: {WorkflowState.INITIALIZED, WorkflowState.PLANNING},
    WorkflowState.INITIALIZED: {WorkflowState.PLANNING},
    WorkflowState.PLANNING: {WorkflowState.INITIALIZED, WorkflowState.PLAN_PROPOSED, WorkflowState.ERROR},
    WorkflowState.PLAN_PROPOSED: {WorkflowState.READY, WorkflowState.PLANNING},
    WorkflowState.READY: {WorkflowState.IN_PROGRESS},
    WorkflowState.IN_PROGRESS: {WorkflowState.READY_FOR_REVIEW, WorkflowState.ERROR, WorkflowState.PAUSED},
    WorkflowState.READY_FOR_REVIEW: {WorkflowState.REVIEWING, WorkflowState.IN_PROGRESS, WorkflowState.ERROR},
    WorkflowState.REVIEWING: {WorkflowState.APPROVED, WorkflowState.REVISION_REQUIRED, WorkflowState.HUMAN_REVIEW_REQUIRED, WorkflowState.ERROR},
    WorkflowState.REVISION_REQUIRED: {WorkflowState.IN_PROGRESS, WorkflowState.ERROR},
    WorkflowState.APPROVED: {WorkflowState.IN_PROGRESS, WorkflowState.COMPLETED},
    WorkflowState.HUMAN_REVIEW_REQUIRED: {WorkflowState.APPROVED, WorkflowState.IN_PROGRESS},
    WorkflowState.ERROR: {WorkflowState.IN_PROGRESS, WorkflowState.READY_FOR_REVIEW, WorkflowState.PLANNING},
    WorkflowState.PAUSED: {WorkflowState.IN_PROGRESS},
    WorkflowState.PLANNED_COMPLETE: {WorkflowState.COMPLETION_REVIEW},
    WorkflowState.COMPLETION_REVIEW: {
        WorkflowState.COMPLETED, WorkflowState.EXTENSION_PROPOSED,
        WorkflowState.COMPLETION_BLOCKED,
    },
    WorkflowState.EXTENSION_PROPOSED: {WorkflowState.IN_PROGRESS, WorkflowState.PLANNED_COMPLETE},
    WorkflowState.COMPLETION_BLOCKED: {WorkflowState.COMPLETION_REVIEW},
    WorkflowState.COMPLETED: set(),
}


def initial_state(project_id: str) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION, "created_with_cw_version": __version__,
        "cw_version": __version__, "workflow_id": project_id,
        "workflow_version": None, "workflow_sha256": None, "current_phase": None,
        "status": WorkflowState.INITIALIZED.value, "attempt": 0,
        "last_review": None, "last_gate": None, "last_error": None,
        "infrastructure_error": None,
        "pending_goal": None,
        "completion_cycle": 0, "last_completion_review": None,
        "last_completion_gate": None, "extension_proposal": None,
        "history": [], "updated_at": utc_now(),
        "active_plan_revision": None, "active_plan_revision_sha256": None,
        "superseded_plan_revisions": [], "revision_attempt": 0,
        "pending_rebaseline": None,
    }


def load_state(root: Path) -> dict[str, Any]:
    path = safe_file(root / ".cw" / "state.json", ".cw/state.json", required=True)
    data = load_json(path)
    schema_version(data, "Workflow state")
    try:
        WorkflowState(str(data.get("status")))
    except ValueError as exc:
        raise CwError("Workflow state is invalid", ErrorCode.INVALID_STATE, "Run: cw repair") from exc
    return data


def save_state(root: Path, state: dict[str, Any]) -> None:
    original = state.get("created_with_cw_version") or state.get("cw_version")
    state["created_with_cw_version"] = original if isinstance(original, str) and original else __version__
    state["cw_version"] = __version__
    state["updated_at"] = utc_now()
    atomic_json(root / ".cw" / "state.json", state)


def transition(root: Path, state: dict[str, Any], target: WorkflowState, *, force_error: bool = False) -> None:
    current = WorkflowState(state["status"])
    if target not in TRANSITIONS[current] and not (force_error and target is WorkflowState.ERROR):
        raise CwError(f"Invalid state transition: {current.value} → {target.value}", ErrorCode.INVALID_STATE)
    state["status"] = target.value
    save_state(root, state)


def bind_plan(root: Path, state: dict[str, Any], workflow: Workflow) -> None:
    path = root / ".codex" / "workflow" / "phases.yaml"
    state.update({
        "workflow_id": workflow.id, "workflow_version": workflow.version,
        "workflow_sha256": workflow_hash(path),
        "current_phase": workflow.phases[0].id if workflow.phases else None,
        "attempt": 0, "last_review": None, "last_gate": None, "last_error": None,
        "infrastructure_error": None,
        "pending_goal": None,
        "completion_cycle": 0, "last_completion_review": None,
        "last_completion_gate": None, "extension_proposal": None,
        "active_plan_revision": None, "active_plan_revision_sha256": None,
        "superseded_plan_revisions": [], "revision_attempt": 0,
        "pending_rebaseline": None,
    })
    save_state(root, state)


def validate_state(
    root: Path, state: dict[str, Any], workflow: Workflow, *, allow_readiness_mismatch: bool = False,
) -> None:
    if state.get("workflow_id") != workflow.id:
        raise CwError("Workflow state belongs to another project", ErrorCode.WORKFLOW_PROJECT_MISMATCH, "Run: cw repair")
    if state.get("workflow_sha256") != workflow_hash(root / ".codex" / "workflow" / "phases.yaml"):
        raise CwError("Workflow changed after state was created", ErrorCode.INVALID_STATE, "Run: cw plan rebuild")
    if (
        workflow.phases
        and state.get("current_phase") not in {phase.id for phase in workflow.phases}
        and not (
            state.get("status") in {
                WorkflowState.COMPLETED.value, WorkflowState.PLANNED_COMPLETE.value,
                WorkflowState.COMPLETION_REVIEW.value, WorkflowState.EXTENSION_PROPOSED.value,
                WorkflowState.COMPLETION_BLOCKED.value,
            }
            and state.get("current_phase") is None
        )
    ):
        raise CwError("Current phase is not in the workflow", ErrorCode.INVALID_STATE)
    if workflow.phases:
        from .progress import validate_progress_state

        validate_progress_state(root, workflow, state, allow_readiness_mismatch=allow_readiness_mismatch)
        from .revisions import audit_revisions

        audit_revisions(root, workflow, state)
    for key, prefix in (
        ("last_completion_review", ".cw/completion/reviews/"),
        ("last_completion_gate", ".cw/completion/"),
        ("extension_proposal", ".cw/completion/proposals/"),
    ):
        reference = state.get(key)
        if reference is not None and (
            not isinstance(reference, str) or not reference.startswith(prefix)
            or not (root / reference).is_file() or (root / reference).is_symlink()
        ):
            raise CwError(f"State {key} reference is invalid", ErrorCode.INVALID_STATE, "Run: cw repair")
    cycle = state.get("completion_cycle", 0)
    if isinstance(cycle, bool) or not isinstance(cycle, int) or cycle < 0:
        raise CwError("Completion cycle is invalid", ErrorCode.INVALID_STATE, "Run: cw repair")
    infrastructure = state.get("infrastructure_error")
    if infrastructure is not None:
        required = {"error_code", "retryable", "operation", "phase", "occurred_at"}
        retry_identity_fields = {
            "retry_id", "retry_attempt", "retry_outcome", "retry_started_operation",
            "semantic_attempt", "revision_attempt", "session_id", "retry_reconciliation",
            "retry_reconciled_at",
        }
        allowed = required | {"legacy", "retry_started_at"} | retry_identity_fields
        valid_codes = {code.value for code in ErrorCode}
        valid_phases = {phase.id for phase in workflow.phases} | {None}
        retry_identity_present = bool(retry_identity_fields & set(infrastructure)) if isinstance(infrastructure, dict) else False
        retry_identity_valid = (
            not retry_identity_present
            or (
                isinstance(infrastructure.get("retry_id"), str)
                and re.fullmatch(r"rt-[0-9a-f]{32}", infrastructure["retry_id"]) is not None
                and isinstance(infrastructure.get("retry_attempt"), int)
                and not isinstance(infrastructure.get("retry_attempt"), bool)
                and infrastructure["retry_attempt"] > 0
                and infrastructure.get("retry_outcome") in {"started", "failed", "interrupted"}
                and infrastructure.get("retry_started_operation") in {
                    "review", "verification", "implementation", "planning", "codex",
                    "completion_review", "extension_planning",
                }
                and isinstance(infrastructure.get("semantic_attempt"), int)
                and not isinstance(infrastructure.get("semantic_attempt"), bool)
                and infrastructure["semantic_attempt"] >= 0
                and isinstance(infrastructure.get("revision_attempt"), int)
                and not isinstance(infrastructure.get("revision_attempt"), bool)
                and infrastructure["revision_attempt"] >= 0
                and (
                    "session_id" not in infrastructure
                    or (
                        isinstance(infrastructure.get("session_id"), str)
                        and re.fullmatch(r"[0-9a-f]{32}", infrastructure["session_id"]) is not None
                    )
                )
                and (
                    "retry_reconciliation" not in infrastructure
                    or (
                        isinstance(infrastructure.get("retry_reconciliation"), str)
                        and infrastructure["retry_reconciliation"].startswith(".cw/retry-reconciliations/")
                    )
                )
                and (
                    "retry_reconciled_at" not in infrastructure
                    or (
                        isinstance(infrastructure.get("retry_reconciled_at"), str)
                        and bool(infrastructure["retry_reconciled_at"])
                    )
                )
                and (
                    infrastructure.get("retry_outcome") == "interrupted"
                    and isinstance(infrastructure.get("retry_reconciliation"), str)
                    and isinstance(infrastructure.get("retry_reconciled_at"), str)
                    or infrastructure.get("retry_outcome") != "interrupted"
                    and "retry_reconciliation" not in infrastructure
                    and "retry_reconciled_at" not in infrastructure
                )
            )
        )
        if (
            not isinstance(infrastructure, dict)
            or not required.issubset(infrastructure)
            or set(infrastructure) - allowed
            or infrastructure.get("error_code") not in valid_codes
            or not isinstance(infrastructure.get("retryable"), bool)
            or infrastructure.get("operation") not in {
                "review", "verification", "implementation", "planning", "codex",
                "completion_review", "extension_planning",
            }
            or infrastructure.get("phase") not in valid_phases
            or not isinstance(infrastructure.get("occurred_at"), str)
            or not infrastructure["occurred_at"]
            or ("legacy" in infrastructure and not isinstance(infrastructure["legacy"], bool))
            or (
                "retry_started_at" in infrastructure
                and (
                    not isinstance(infrastructure["retry_started_at"], str)
                    or not infrastructure["retry_started_at"]
                )
            )
            or not retry_identity_valid
        ):
            raise CwError("Infrastructure error metadata is invalid", ErrorCode.INVALID_STATE, "Run: cw repair")


def advance_after_approval(
    root: Path,
    state: dict[str, Any],
    workflow: Workflow,
    phase: Phase,
    gate_reference: str,
    *,
    attempt: int,
    action: str = "approved",
    timestamp: str | None = None,
    record_event: bool = True,
) -> Phase | None:
    """Commit the operational state produced by a verified phase gate.

    Reviews and gates are append-only evidence. This is the single state
    operation that turns that evidence into either the next executable phase or
    a completed workflow.
    """
    if state.get("current_phase") != phase.id:
        raise CwError("Approval does not target the current phase", ErrorCode.INVALID_STATE)
    if not isinstance(attempt, int) or isinstance(attempt, bool) or attempt < 1:
        raise CwError("Approval attempt is invalid", ErrorCode.INVALID_STATE)
    expected_reference = f".cw/gates/{phase.id}.approved.json"
    if gate_reference != expected_reference:
        raise CwError("Approval gate reference is invalid", ErrorCode.INVALID_GATE)
    validate_gate(root, workflow, phase.id)

    state["last_gate"] = gate_reference
    state["last_error"] = None
    state["infrastructure_error"] = None
    if record_event:
        event: dict[str, Any] = {
            "timestamp": timestamp or utc_now(),
            "phase": phase.id,
            "action": action,
            "gate": gate_reference,
        }
        if action == "approved":
            event["attempt"] = attempt
        state.setdefault("history", []).append(event)

    index = workflow.index(phase.id)
    next_phase = workflow.phases[index + 1] if index + 1 < len(workflow.phases) else None
    if next_phase is None:
        state["status"] = (
            WorkflowState.PLANNED_COMPLETE.value
            if workflow.completion_target is not None
            else WorkflowState.COMPLETED.value
        )
        state["current_phase"] = None
        state["attempt"] = 0
        state["revision_attempt"] = 0
    else:
        state["current_phase"] = next_phase.id
        state["status"] = WorkflowState.IN_PROGRESS.value
        state["attempt"] = 0
        state["revision_attempt"] = 0
    save_state(root, state)

    # Runtime evidence belongs to the approved phase and cannot cross the gate.
    from .session import finish_session, readiness_path

    readiness_path(root).unlink(missing_ok=True)
    finish_session(root)
    return next_phase
