from __future__ import annotations

import stat
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

from cw.checks.deterministic import load_readiness
from cw.core.completion import (
    contract_payload,
    latest_completion_review,
    load_extension_proposal,
)
from cw.core.errors import CwError, ErrorCode
from cw.core.models import WorkflowState
from cw.core.progress import derive_effective_workflow_state
from cw.core.recovery import validate_readiness
from cw.core.schema import SCHEMA_VERSION
from cw.core.session import load_session, process_is_alive, readiness_path
from cw.execution.processes import ProcessInspector
from cw.execution.runs import load_active_run
from cw.execution.session import load_batch

ContextLoader = Callable[[Path], tuple[Any, dict[str, Any], Any]]


_STALE_READINESS_ERRORS = {
    "Verification receipt workflow identity changed": "WORKFLOW_CHANGED",
    "Verification receipt belongs to another plan revision": "PLAN_REVISION_CHANGED",
    "Verification receipt Completion Contract changed": "COMPLETION_CONTRACT_CHANGED",
    "Verification receipt review scope changed": "REVIEW_SCOPE_CHANGED",
    "Artifacts changed after deterministic verification": "ARTIFACTS_CHANGED",
}


def _missing_declared_artifact(root: Path, phase: Any) -> bool | None:
    for artifact in phase.artifacts:
        candidate = root
        try:
            for part in Path(artifact).parts:
                candidate = candidate / part
                metadata = candidate.lstat()
                if stat.S_ISLNK(metadata.st_mode):
                    return False
        except FileNotFoundError:
            return True
        except OSError:
            return None
    return False


def readiness_status(root: Path, workflow: Any, phase_id: str | None) -> dict[str, Any]:
    """Inspect readiness using local evidence only; never run workflow commands."""
    marker = readiness_path(root)
    present = marker.exists() or marker.is_symlink()
    if not present:
        return {
            "marker_present": False,
            "validity": "ABSENT",
            "checked": True,
            "reason_code": "READINESS_MARKER_MISSING",
        }
    try:
        marker_mode = marker.lstat().st_mode
    except OSError:
        return {
            "marker_present": True,
            "validity": "INCOMPATIBLE",
            "checked": True,
            "reason_code": "READINESS_MARKER_UNAVAILABLE",
        }
    if not stat.S_ISREG(marker_mode):
        return {
            "marker_present": True,
            "validity": "INCOMPATIBLE",
            "checked": True,
            "reason_code": "READINESS_MARKER_UNSAFE",
        }
    if phase_id is None:
        return {
            "marker_present": True,
            "validity": "INCOMPATIBLE",
            "checked": True,
            "reason_code": "NO_ACTIVE_PHASE",
        }
    try:
        phase = workflow.phase(phase_id)
        manifest = load_readiness(root, phase)
    except (CwError, KeyError) as exc:
        if isinstance(exc, CwError) and exc.message.startswith("Artifact missing or outside repository:"):
            missing = _missing_declared_artifact(root, phase)
            if missing is True:
                return {
                    "marker_present": True,
                    "validity": "STALE",
                    "checked": True,
                    "reason_code": "ARTIFACT_MISSING",
                }
            if missing is None:
                return {
                    "marker_present": True,
                    "validity": "UNKNOWN",
                    "checked": False,
                    "reason_code": "READINESS_EVIDENCE_UNAVAILABLE",
                }
        return {
            "marker_present": True,
            "validity": "INCOMPATIBLE",
            "checked": True,
            "reason_code": exc.code.value if isinstance(exc, CwError) else "ACTIVE_PHASE_UNKNOWN",
        }
    artifacts = manifest.get("artifacts")
    if (
        not isinstance(artifacts, list)
        or len(artifacts) != len(set(artifacts))
        or set(artifacts) != set(phase.artifacts)
    ):
        return {
            "marker_present": True,
            "validity": "INCOMPATIBLE",
            "checked": True,
            "reason_code": "ARTIFACT_INVENTORY_MISMATCH",
        }
    if manifest.get("schema_version") == 2:
        if manifest.get("verification_receipt") is None:
            return {
                "marker_present": True,
                "validity": "UNKNOWN",
                "checked": False,
                "source": "adopted_candidate",
                "reason_code": "DETERMINISTIC_VALIDATION_PENDING",
            }
        try:
            receipt = manifest.get("verification_receipt")
            if not isinstance(receipt, dict):
                raise CwError("Readiness verification receipt is unavailable", ErrorCode.SCHEMA_VALIDATION_ERROR)
            from cw.checks.verification import validate_verification_receipt

            validate_verification_receipt(root, workflow, phase, receipt["reference"], receipt["sha256"])
        except CwError as exc:
            return {
                "marker_present": True,
                "validity": "INCOMPATIBLE",
                "checked": True,
                "source": "adopted_candidate",
                "reason_code": exc.code.value,
            }
        return {
            "marker_present": True,
            "validity": "VALID",
            "checked": True,
            "source": "adopted_candidate",
            "adoption_id": manifest["candidate_context"]["adoption_id"],
            "reason_code": "DETERMINISTIC_VALIDATION_PASSED",
        }
    try:
        session = load_session(root, workflow, phase)
    except CwError as exc:
        return {
            "marker_present": True,
            "validity": "INCOMPATIBLE",
            "checked": True,
            "reason_code": exc.code.value,
        }
    if session is None or manifest.get("session_id") != session.get("session_id"):
        return {
            "marker_present": True,
            "validity": "STALE",
            "checked": True,
            "reason_code": "IMPLEMENTER_SESSION_CHANGED",
        }
    if manifest.get("verification_receipt") is None:
        return {
            "marker_present": True,
            "validity": "UNKNOWN",
            "checked": False,
            "reason_code": "DETERMINISTIC_VALIDATION_PENDING",
        }
    try:
        validate_readiness(root, workflow, phase)
    except CwError as exc:
        stale_reason = _STALE_READINESS_ERRORS.get(exc.message)
        return {
            "marker_present": True,
            "validity": "STALE" if stale_reason else "INCOMPATIBLE",
            "checked": True,
            "reason_code": stale_reason or exc.code.value,
        }
    except OSError:
        return {
            "marker_present": True,
            "validity": "UNKNOWN",
            "checked": False,
            "reason_code": "READINESS_EVIDENCE_UNAVAILABLE",
        }
    return {
        "marker_present": True,
        "validity": "VALID",
        "checked": True,
        "reason_code": None,
    }


def candidate_adoption_status(root: Path, state: dict[str, Any], phase_id: str | None) -> dict[str, Any] | None:
    """Project the durable adoption receipt without claiming current quality."""
    if not isinstance(phase_id, str):
        return None
    event = next((
        item for item in reversed(state.get("history", []))
        if isinstance(item, dict)
        and item.get("action") == "artifact_candidate_adopted"
        and item.get("phase") == phase_id
    ), None)
    if not isinstance(event, dict):
        return None
    from cw.core.artifact_adoption import validate_adoption_event

    try:
        receipt = validate_adoption_event(root, event)
    except CwError as exc:
        return {
            "record_status": "INCOMPATIBLE",
            "candidate_status": "NOT_RECHECKED",
            "adoption_id": event.get("proposal_id"),
            "reason_code": exc.code.value,
            "quality_approved": False,
            "gate_created": False,
        }
    return {
        "record_status": "VALID_RECEIPT",
        "candidate_status": "NOT_RECHECKED",
        "adoption_id": receipt["adoption_id"],
        "receipt_reference": event["receipt"],
        "receipt_sha256": receipt["receipt_sha256"],
        "inventory_sha256": receipt["inventory_sha256"],
        "compatibility": receipt["compatibility"],
        "continuation": receipt["continuation"],
        "plan_revision_id": receipt["plan_revision_id"],
        "quality_approved": False,
        "gate_created": False,
        "next_action": "Recheck the candidate with cw candidate adopt --proposal-id, then use cw validate or a focused cw start as indicated.",
    }


def git_branch(root: Path) -> str:
    try:
        result = subprocess.run(
            ["git", "--no-pager", "branch", "--show-current"], cwd=root,
            stdin=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace",
            capture_output=True, check=False, timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "unavailable"
    return result.stdout.strip() or "detached HEAD"


def project_status(root: Path, context: ContextLoader) -> dict[str, Any]:
    """Return CW's canonical machine-readable status model."""

    project, state, workflow = context(root)
    consistency = derive_effective_workflow_state(root, workflow, state) if workflow.phases else None
    current = state.get("current_phase")
    try:
        index = workflow.index(current) if current and workflow.phases else None
    except StopIteration:
        index = None
    gates: dict[str, bool] = {}
    gate_states: dict[str, str] = {}
    invalid_gates: list[str] = []
    gate_error = None
    gate_error_code = None
    gate_error_details = None
    if consistency is not None:
        gate_states.update(consistency.chain.states)
        gates = {phase.id: gate_states.get(phase.id) == "approved" for phase in workflow.phases}
        invalid_gates = [phase.id for phase in workflow.phases if gate_states.get(phase.id) == "invalid"]
        if consistency.chain.issues:
            gate_error = "Approval gate chain is invalid"
            gate_error_code = ErrorCode.INVALID_GATE.value
            gate_error_details = "\n".join(consistency.chain.issues)
    batch = load_batch(root)
    managed_run = load_active_run(root)
    if managed_run is not None:
        process = ProcessInspector().inspect(managed_run.get("process_pid"))
        supervisor = ProcessInspector().inspect(managed_run.get("supervisor_pid"))
        managed_run = {
            **managed_run,
            "alive": process.alive or supervisor.alive,
            "stale": not (process.alive or supervisor.alive),
        }
    if (
        batch and batch.get("status") == "RUNNING"
        and (not isinstance(batch.get("pid"), int) or not process_is_alive(batch["pid"]))
    ):
        batch = {**batch, "status": "INTERRUPTED"}
    contract = workflow.completion_target
    completion_review = latest_completion_review(root) if contract is not None else None
    contract_results = completion_review.get("contract_results", []) if isinstance(completion_review, dict) else []
    verified_requirements = sum(
        isinstance(item, dict) and item.get("status") == "VERIFIED" for item in contract_results
    )
    proposal = None
    if contract is not None and state.get("extension_proposal"):
        try:
            proposal = load_extension_proposal(root, state, workflow)
        except CwError:
            proposal = None
    from cw.core.revisions import (
        active_revision,
        supersession_index,
        validation_attempts,
    )

    active_revision_id, active_revision_sha256 = active_revision(root, state, workflow) if workflow.phases else (None, None)
    supersessions = supersession_index(root) if workflow.phases else {}
    validation_attempt, revision_validation_attempt = validation_attempts(root, workflow, state) if workflow.phases else (0, 0)
    return {
        "schema_version": SCHEMA_VERSION,
        "project": project.project_id,
        "repository_root": str(root),
        "branch": git_branch(root),
        "workflow": "INITIALIZED" if not workflow.phases else "ACTIVE",
        "plan": workflow.status,
        "state": state["status"],
        "phase": current,
        "phase_index": index,
        "position": index + 1 if index is not None else None,
        "phase_count": len(workflow.phases),
        "approved_count": consistency.approved_count if consistency is not None else 0,
        "remaining_count": consistency.remaining_count if consistency is not None else 0,
        "active_count": consistency.active_count if consistency is not None else 0,
        "effective_state": consistency.status.value if consistency is not None else state["status"],
        "is_complete": consistency.is_complete if consistency is not None else False,
        "planned_scope_complete": consistency.planned_scope_complete if consistency is not None else False,
        "completion_mode": "CONTRACT_AWARE" if contract is not None else "LEGACY",
        "completion_target": contract_payload(contract) if contract is not None else None,
        "completion_satisfied": consistency.completion_satisfied if consistency is not None else False,
        "completion_review": completion_review,
        "completion_verified_count": verified_requirements,
        "completion_requirement_count": len(contract.requirements) if contract is not None else 0,
        "extension_proposal": proposal,
        "attempt": state.get("attempt", 0),
        "revision_attempt": state.get("revision_attempt", state.get("attempt", 0)),
        "validation_attempt": validation_attempt,
        "revision_validation_attempt": revision_validation_attempt,
        "active_plan_revision": active_revision_id,
        "active_plan_revision_sha256": active_revision_sha256,
        "superseded_plan_revisions": state.get("superseded_plan_revisions", []),
        "superseded_reviews": sorted(supersessions),
        "active_review": state.get("last_review"),
        "historical_attempts": [
            {
                "phase": event.get("phase"), "attempt": event.get("attempt"),
                "outcome": event.get("action"), "timestamp": event.get("timestamp"),
            }
            for event in state.get("history", [])
            if isinstance(event, dict)
            and event.get("action") in {"approved", "revision_required", "human_review_required"}
            and isinstance(event.get("attempt"), int)
        ],
        "rebaseline": {
            "allowed": state.get("status") == WorkflowState.REVISION_REQUIRED.value
            and not (gates.get(str(current), False) if current else False),
            "pending": state.get("pending_rebaseline"),
            "completed": bool(supersessions),
        },
        "max_attempts": workflow.max_review_attempts,
        "ready": (root / ".cw/runtime/READY_FOR_REVIEW.json").is_file(),
        "readiness": readiness_status(root, workflow, current),
        "candidate_adoption": candidate_adoption_status(root, state, current),
        "gate": gates.get(current, False) if current else False,
        "gates": gates,
        "gate_states": gate_states,
        "invalid_gates": invalid_gates,
        "gate_error": gate_error,
        "gate_error_code": gate_error_code,
        "gate_error_details": gate_error_details,
        "phases": [
            {
                "id": phase.id,
                "number": phase.id.split("-", 1)[0],
                "name": phase.name,
                "objective": phase.objective,
                "depends_on": list(phase.depends_on),
            }
            for phase in workflow.phases
        ],
        "last_error": state.get("last_error"),
        "infrastructure_error": state.get("infrastructure_error"),
        "batch": batch,
        "run": managed_run,
        "consistent": consistency.consistent if consistency is not None else True,
        "consistency_issues": list(consistency.issues) if consistency is not None else [],
        "expected_phase": consistency.expected_current if consistency is not None else None,
        "approved_through": consistency.chain.approved[-1][0] if consistency and consistency.chain.approved else None,
    }


def explain_status(data: dict[str, Any]) -> dict[str, Any]:
    infrastructure = data.get("infrastructure_error")
    retry_metadata = infrastructure if isinstance(infrastructure, dict) else {}
    retryable = retry_metadata.get("retryable") is True
    return {
        "consistent": data.get("consistent", True),
        "current_phase": data.get("phase"),
        "expected_phase": data.get("expected_phase"),
        "approved_through": data.get("approved_through"),
        "issues": data.get("consistency_issues", []),
        "recovery": "cw repair" if not data.get("consistent", True) else "cw retry" if retryable else None,
        "classification": retry_metadata.get("error_code") if retryable else None,
        "failed_operation": retry_metadata.get("operation") if retryable else None,
        "retryable": retryable,
        "diagnostic_error_code": retry_metadata.get("error_code"),
        "diagnostic_operation": retry_metadata.get("operation"),
        "diagnostic_reason": data.get("last_error"),
        "retry_id": retry_metadata.get("retry_id"),
        "retry_attempt": retry_metadata.get("retry_attempt"),
        "retry_outcome": retry_metadata.get("retry_outcome"),
        "retry_operation": retry_metadata.get("retry_started_operation"),
        "retry_session_id": retry_metadata.get("session_id"),
        "readiness_available": data.get("ready", False),
        "semantic_attempt": data.get("attempt", 0),
        "revision_attempt": data.get("revision_attempt", 0),
        "reason": data.get("last_error") if retryable else None,
        "planned_scope_complete": data.get("planned_scope_complete", False),
        "completion_mode": data.get("completion_mode"),
        "completion_target": data.get("completion_target"),
        "completion_satisfied": data.get("completion_satisfied", False),
        "completion_review": data.get("completion_review"),
        "extension_proposal": data.get("extension_proposal"),
        "active_plan_revision": data.get("active_plan_revision"),
        "superseded_plan_revisions": data.get("superseded_plan_revisions", []),
        "superseded_reviews": data.get("superseded_reviews", []),
        "rebaseline": data.get("rebaseline"),
        "rebaseline_explanation": (
            "The active REVISE review may be superseded only by an exact, human-authorized plan proposal. Historical evidence remains immutable."
            if data.get("rebaseline", {}).get("allowed")
            else "Rebaseline requires REVISION_REQUIRED state, an active REVISE review, no current gate, and exact human authorization."
        ),
    }
