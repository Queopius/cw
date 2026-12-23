from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from typing import Any

from .errors import CwError, ErrorCode
from .gates import validate_gate
from .layout import validate_tree
from .legacy_evidence import is_legacy_review, validate_legacy_review
from .models import Workflow, WorkflowState
from .recovery import retry_failure_is_retryable
from .reviews import validate_reviewer_result
from .schema import schema_version
from .utils import load_json, safe_project_path, sha256_bytes, sha256_file

SHA256 = re.compile(r"sha256:[0-9a-f]{64}")
AUTHORIZATION_NONCE = re.compile(r"[0-9a-f]{32}")
EVENT_ACTIONS = {
    "approved", "human_approved", "human_review_required", "revision_required",
    "protected_path_violation", "reopened", "infrastructure_error",
    "infrastructure_error_migrated", "retry_started", "retry_failed", "retry_completed",
    "retry_reconciled", "readiness_resume_started",
    "completion_contract_adopted", "completion_reviewed", "extension_proposed",
    "extension_approved", "extension_rejected",
    "plan_rebaseline_proposed", "plan_rebaseline_authorized",
    "review_superseded", "plan_revision_activated",
    "plan_amended",
    "plan_approved",
    "phase_artifacts_amended",
    "artifact_candidate_adopted",
    "candidate_continuation_started",
    "session_disposition_applied",
    "protected_metadata_reconciled",
    "rebaseline_recovery_applied",
    "semantic_review_superseded_as_infrastructure",
}


def _files(directory: Path, label: str) -> list[Path]:
    if not directory.is_dir() or directory.is_symlink():
        raise CwError(f"{label} directory is invalid", ErrorCode.SCHEMA_VALIDATION_ERROR)
    files: list[Path] = []
    for entry in sorted(directory.iterdir()):
        if entry.name == "archive" and entry.is_dir() and not entry.is_symlink():
            # Prototype gate reopen operations retained superseded evidence in
            # this repository-local archive. It is not an active approval set.
            validate_tree(entry, f"{label} archive")
            continue
        if entry.is_symlink() or not entry.is_file() or entry.suffix != ".json":
            raise CwError(f"Unexpected {label.lower()} entry: {entry.name}", ErrorCode.SCHEMA_VALIDATION_ERROR)
        files.append(entry)
    return files


def _audit_review(path: Path, workflow: Workflow, state: dict[str, Any]) -> dict[str, Any]:
    data = load_json(path)
    schema_version(data, f"Review {path.name}")
    phase_id = data.get("phase")
    reference = path.relative_to(path.parents[2]).as_posix()
    from .revisions import review_revision

    review_workflow, resolved_revision, superseded = review_revision(
        path.parents[2], workflow, state, reference, data,
    )
    workflow_id = data.get("workflow_id") if is_legacy_review(data) else data.get("workflow")
    if workflow_id != review_workflow.id or phase_id not in {phase.id for phase in review_workflow.phases}:
        raise CwError(f"Review identity is invalid: {path.name}", ErrorCode.SCHEMA_VALIDATION_ERROR)
    phase = review_workflow.phase(str(phase_id))
    explicit_revision = data.get("plan_revision_id")
    if explicit_revision is not None and explicit_revision != resolved_revision:
        raise CwError(f"Review plan revision is invalid: {path.name}", ErrorCode.SCHEMA_VALIDATION_ERROR)
    attempt = data.get("attempt")
    if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 1:
        raise CwError(f"Review attempt is invalid: {path.name}", ErrorCode.SCHEMA_VALIDATION_ERROR)
    if not isinstance(data.get("created_at"), str) or not data["created_at"]:
        if is_legacy_review(data):
            validate_legacy_review(path.parents[2], workflow, phase, data)
            return data
        raise CwError(f"Review timestamp is invalid: {path.name}", ErrorCode.SCHEMA_VALIDATION_ERROR)
    kind = data.get("kind")
    if kind == "infrastructure_error":
        if not isinstance(data.get("error_code"), str) or not isinstance(data.get("error"), str):
            raise CwError(f"Infrastructure review is invalid: {path.name}", ErrorCode.SCHEMA_VALIDATION_ERROR)
        return data
    if kind != "semantic_review":
        raise CwError(f"Review kind is invalid: {path.name}", ErrorCode.SCHEMA_VALIDATION_ERROR)
    decision, criteria, blocking_criteria, issues = validate_reviewer_result(phase, data, root=path.parents[2])
    hashes = data.get("artifact_hashes")
    embedded_validation = data.get("validation_evidence")
    if (
        decision.value != data.get("decision")
        or criteria != data.get("criteria")
        or ("blocking_criteria" in data and blocking_criteria != data.get("blocking_criteria"))
        or issues != data.get("blocking_issues")
        or not isinstance(hashes, dict)
        or set(hashes) != set(phase.artifacts)
        or any(not isinstance(value, str) or SHA256.fullmatch(value) is None for value in hashes.values())
        or (
            embedded_validation is not None
            and (
                not isinstance(embedded_validation, dict)
                or embedded_validation.get("status") != "PASSED"
                or embedded_validation.get("artifact_hashes") != hashes
                or embedded_validation.get("plan_revision_id") != data.get("plan_revision_id")
                or embedded_validation.get("canonical_workflow_sha256") != data.get("canonical_workflow_sha256")
                or embedded_validation.get("candidate_sha") != data.get("candidate_sha")
            )
        )
    ):
        raise CwError(f"Semantic review is inconsistent: {path.name}", ErrorCode.SCHEMA_VALIDATION_ERROR)
    if isinstance(embedded_validation, dict) and "candidate_context" in embedded_validation:
        context = embedded_validation.get("candidate_context")
        from .artifact_adoption import (
            candidate_context_matches_receipt,
            validate_adoption_event,
        )

        adoption_id = context.get("adoption_id") if isinstance(context, dict) else None
        adoption_event = next((
            event for event in state.get("history", [])
            if isinstance(event, dict) and event.get("action") == "artifact_candidate_adopted"
            and event.get("proposal_id") == adoption_id
        ), None)
        if not isinstance(adoption_event, dict):
            raise CwError(f"Candidate review adoption identity is invalid: {path.name}", ErrorCode.INTEGRITY_ERROR)
        adoption_receipt = validate_adoption_event(path.parents[2], adoption_event)
        if (
            not candidate_context_matches_receipt(context, adoption_receipt)
            or adoption_receipt["phase"] != phase_id
            or adoption_receipt["plan_revision_id"] != resolved_revision
        ):
            raise CwError(f"Candidate review evidence is inconsistent: {path.name}", ErrorCode.INTEGRITY_ERROR)
    return {**data, "_superseded": superseded, "_resolved_plan_revision_id": resolved_revision}


def audit_history(root: Path, workflow: Workflow, state: dict[str, Any]) -> dict[str, int]:
    from .plan_amendment import verified_evidence_supersession_index

    evidence_supersessions = verified_evidence_supersession_index(root, workflow, state)
    superseded_review_hashes = {
        reference: str(payload["original_sha256"])
        for reference, payload in evidence_supersessions.items()
        if reference.startswith(".cw/reviews/") and payload.get("evidence_kind") == "review"
    }
    review_files = _files(root / ".cw" / "reviews", "Reviews")
    gate_files = _files(root / ".cw" / "gates", "Gates")
    review_references: set[str] = set()
    for path in review_files:
        _audit_review(path, workflow, state)
        review_references.add(path.relative_to(root).as_posix())
    expected_gate_names = {f"{phase.id}.approved.json": phase.id for phase in workflow.phases}
    gate_references: set[str] = set()
    for path in gate_files:
        phase_id = expected_gate_names.get(path.name)
        if phase_id is None:
            raise CwError(f"Gate targets an unknown phase: {path.name}", ErrorCode.INVALID_GATE)
        gate = validate_gate(root, workflow, phase_id)
        review_reference = gate.get("review_reference") or gate.get("review_file")
        if review_reference not in review_references:
            raise CwError(f"Gate review reference is missing: {path.name}", ErrorCode.INVALID_GATE)
        gate_references.add(path.relative_to(root).as_posix())
    for key, known in (("last_review", review_references), ("last_gate", gate_references)):
        reference = state.get(key)
        if reference is not None:
            if not isinstance(reference, str):
                raise CwError(f"State {key} reference is invalid", ErrorCode.INVALID_STATE)
            safe_project_path(root, reference, must_exist=True)
            if reference not in known:
                raise CwError(f"State {key} reference is unknown", ErrorCode.INVALID_STATE)
    history = state.get("history")
    phase_ids = {phase.id for phase in workflow.phases}
    if not isinstance(history, list):
        raise CwError("Workflow history must be a list", ErrorCode.INVALID_STATE)
    retry_starts: dict[str, dict[str, Any]] = {}
    retry_terminals: set[str] = set()
    for index, event in enumerate(history):
        action = event.get("action") if isinstance(event, dict) else None
        phase = event.get("phase") if isinstance(event, dict) else None
        phase_valid = phase in phase_ids or (
            action in {"retry_started", "retry_failed", "retry_completed", "retry_reconciled"}
            and event.get("operation") == "planning"
            and phase is None
        ) or (
            action in {
                "completion_contract_adopted", "completion_reviewed", "extension_proposed",
                "extension_rejected", "plan_amended", "plan_approved",
            }
            and phase is None
        )
        if (
            not isinstance(event, dict)
            or not phase_valid
            or action not in EVENT_ACTIONS
            or not isinstance(event.get("timestamp"), str)
            or not event["timestamp"]
        ):
            raise CwError(f"Workflow history event is invalid: {index}", ErrorCode.INVALID_STATE)
        if action in {"approved", "human_review_required", "revision_required"}:
            attempt = event.get("attempt")
            if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 1:
                raise CwError(f"Workflow history attempt is invalid: {index}", ErrorCode.INVALID_STATE)
        if action in {"approved", "human_approved"}:
            gate_reference = event.get("gate")
            if not isinstance(gate_reference, str) or not gate_reference.startswith(".cw/gates/"):
                raise CwError(f"Workflow history gate is invalid: {index}", ErrorCode.INVALID_STATE)
            gate_file = safe_project_path(root, gate_reference)
            # Reopening deliberately removes the live gate while preserving its
            # audit event and backup. If a file remains, it must be a known gate.
            if gate_file.exists() and gate_reference not in gate_references:
                raise CwError(f"Workflow history gate is invalid: {index}", ErrorCode.INVALID_STATE)
        if action == "revision_required" and not isinstance(event.get("issues"), list):
            raise CwError(f"Workflow history issues are invalid: {index}", ErrorCode.INVALID_STATE)
        if action == "reopened":
            backup = event.get("backup")
            if not isinstance(backup, str) or not backup.startswith(".cw/backups/"):
                raise CwError(f"Workflow history backup is invalid: {index}", ErrorCode.INVALID_STATE)
            receipt = event.get("receipt")
            if receipt is not None:
                if not isinstance(receipt, str) or not receipt.startswith(".cw/repair-receipts/"):
                    raise CwError(f"Workflow reopen receipt is invalid: {index}", ErrorCode.INVALID_STATE)
                receipt_payload = load_json(safe_project_path(root, receipt, must_exist=True))
                receipt_sha256 = event.get("receipt_sha256")
                review_reference = receipt_payload.get("review_reference") if isinstance(receipt_payload, dict) else None
                review_sha256 = receipt_payload.get("review_sha256") if isinstance(receipt_payload, dict) else None
                active_review_matches = (
                    isinstance(review_reference, str)
                    and review_reference in review_references
                    and isinstance(review_sha256, str)
                    and SHA256.fullmatch(review_sha256) is not None
                    and sha256_file(safe_project_path(root, review_reference, must_exist=True)) == review_sha256
                )
                superseded_review_matches = (
                    isinstance(review_reference, str)
                    and superseded_review_hashes.get(review_reference) == review_sha256
                )
                if (
                    not isinstance(receipt_payload, dict)
                    or receipt_payload.get("kind") != "repair_reopen_receipt"
                    or receipt_payload.get("phase") != phase
                    or receipt_payload.get("backup") != backup
                    or not isinstance(review_reference, str)
                    or not (active_review_matches or superseded_review_matches)
                    or not isinstance(review_sha256, str)
                    or SHA256.fullmatch(review_sha256) is None
                    or not isinstance(receipt_sha256, str)
                    or SHA256.fullmatch(receipt_sha256) is None
                    or sha256_file(safe_project_path(root, receipt, must_exist=True)) != receipt_sha256
                ):
                    raise CwError(f"Workflow reopen receipt is inconsistent: {index}", ErrorCode.INVALID_STATE)
        if action == "rebaseline_recovery_applied":
            recovery = event.get("recovery")
            review = event.get("review")
            digest = event.get("review_sha256")
            backup = event.get("backup")
            operation_id = event.get("operation_id")
            correlation_id = event.get("correlation_id")
            event_id = event.get("event_id")
            if (
                not isinstance(recovery, str)
                or not recovery.startswith(".cw/rebaseline-recoveries/")
                or not isinstance(review, str)
                or not isinstance(digest, str)
                or SHA256.fullmatch(digest) is None
                or not (
                    review in review_references
                    and sha256_file(safe_project_path(root, review, must_exist=True)) == digest
                    or superseded_review_hashes.get(review) == digest
                )
                or not isinstance(backup, str)
                or not backup.startswith(".cw/backups/")
                or not isinstance(operation_id, str)
                or not isinstance(correlation_id, str)
                or correlation_id != operation_id
                or not isinstance(event_id, str)
                or re.fullmatch(r"rre-[0-9a-f]{64}", event_id) is None
            ):
                raise CwError(f"Rebaseline recovery event is invalid: {index}", ErrorCode.INVALID_STATE)
            receipt = load_json(safe_project_path(root, recovery, must_exist=True))
            request = receipt.get("request") if isinstance(receipt, dict) else None
            transition = receipt.get("transition") if isinstance(receipt, dict) else None
            if (
                not isinstance(receipt, dict)
                or not isinstance(request, dict)
                or not isinstance(transition, dict)
                or receipt.get("kind") != "rebaseline_recovery_receipt"
                or request.get("phase") != phase
                or request.get("review_reference") != review
                or request.get("review_sha256") != digest
                or receipt.get("backup") != backup
                or receipt.get("operation_id") != operation_id
                or receipt.get("correlation_id") != correlation_id
                or transition.get("event_id") != event_id
            ):
                raise CwError(f"Rebaseline recovery event is inconsistent: {index}", ErrorCode.INVALID_STATE)
        if action == "session_disposition_applied":
            from cw.core.session_disposition import validate_session_disposition_event

            validate_session_disposition_event(root, event)
        if action == "protected_metadata_reconciled":
            from cw.core.protected_metadata_reconciliation import (
                validate_protected_metadata_event,
            )

            validate_protected_metadata_event(root, event)
        if (
            action in {"infrastructure_error", "infrastructure_error_migrated"}
            and (not isinstance(event.get("error_code"), str) or not isinstance(event.get("operation"), str))
        ):
            raise CwError(f"Workflow infrastructure event is invalid: {index}", ErrorCode.INVALID_STATE)
        if action == "semantic_review_superseded_as_infrastructure":
            from .review_infrastructure_recovery import (
                validate_review_infrastructure_recovery_receipt,
            )

            recovery = event.get("recovery_receipt")
            review = event.get("review")
            backup = event.get("backup")
            if (
                not isinstance(recovery, str)
                or not recovery.startswith(".cw/review-infrastructure-recoveries/")
                or not isinstance(review, str)
                or review not in review_references
                or not isinstance(backup, str)
                or not backup.startswith(".cw/backups/")
                or event.get("attempt_restored") != 1
            ):
                raise CwError(
                    f"Review infrastructure recovery event is invalid: {index}",
                    ErrorCode.INVALID_STATE,
                )
            recovery_path = safe_project_path(root, recovery, must_exist=True)
            receipt = load_json(recovery_path)
            if not isinstance(receipt, dict) or receipt.get("backup") != backup:
                raise CwError(
                    f"Review infrastructure recovery event is inconsistent: {index}",
                    ErrorCode.INVALID_STATE,
                )
            validate_review_infrastructure_recovery_receipt(
                root, recovery_path, receipt, require_current_state=False
            )
        if action in {"retry_started", "readiness_resume_started"} and not isinstance(event.get("operation"), str):
            raise CwError(f"Workflow retry event is invalid: {index}", ErrorCode.INVALID_STATE)
        if action == "retry_started" and "retry_id" in event:
            retry_id = event.get("retry_id")
            retry_attempt = event.get("retry_attempt")
            semantic_attempt = event.get("semantic_attempt")
            revision_attempt = event.get("revision_attempt")
            operation = event.get("operation")
            session_id = event.get("session_id")
            supervisor_pid = event.get("supervisor_pid")
            process_tracking = event.get("process_tracking")
            if (
                not isinstance(retry_id, str)
                or re.fullmatch(r"rt-[0-9a-f]{32}", retry_id) is None
                or retry_id in retry_starts
                or isinstance(retry_attempt, bool)
                or not isinstance(retry_attempt, int)
                or retry_attempt < 1
                or isinstance(semantic_attempt, bool)
                or not isinstance(semantic_attempt, int)
                or semantic_attempt < 0
                or isinstance(revision_attempt, bool)
                or not isinstance(revision_attempt, int)
                or revision_attempt < 0
                or operation not in {
                    "review", "verification", "implementation", "planning", "codex",
                    "completion_review", "extension_planning",
                }
                or (
                    session_id is not None
                    and (
                        not isinstance(session_id, str)
                        or re.fullmatch(r"[0-9a-f]{32}", session_id) is None
                    )
                )
                or (
                    supervisor_pid is not None
                    and (
                        isinstance(supervisor_pid, bool)
                        or not isinstance(supervisor_pid, int)
                        or supervisor_pid <= 0
                    )
                )
                or (
                    process_tracking is not None
                    and (
                        process_tracking != "cw-managed-run-v1"
                        or operation not in {"review", "verification", "implementation"}
                    )
                )
            ):
                raise CwError(f"Workflow retry identity is invalid: {index}", ErrorCode.INVALID_STATE)
            retry_starts[retry_id] = event
        if action == "retry_failed":
            retry_id = event.get("retry_id")
            start = retry_starts.get(retry_id) if isinstance(retry_id, str) else None
            error_code = event.get("error_code")
            retry_attempt = event.get("retry_attempt")
            semantic_attempt = event.get("semantic_attempt")
            revision_attempt = event.get("revision_attempt")
            retryable = event.get("retryable")
            retry_operation = event.get("operation")
            allowed_retry_operations = {
                "review", "verification", "implementation", "planning", "codex",
                "completion_review", "extension_planning",
            }
            expected_retryable = (
                isinstance(error_code, str)
                and isinstance(retry_operation, str)
                and retry_operation in allowed_retry_operations
                and error_code in {code.value for code in ErrorCode}
                and retry_failure_is_retryable(ErrorCode(error_code), retry_operation)
            )
            if (
                start is None
                or retry_id in retry_terminals
                or event.get("phase") != start.get("phase")
                or isinstance(retry_attempt, bool)
                or not isinstance(retry_attempt, int)
                or retry_attempt < 1
                or retry_attempt != start.get("retry_attempt")
                or event.get("started_operation") != start.get("operation")
                or isinstance(semantic_attempt, bool)
                or not isinstance(semantic_attempt, int)
                or semantic_attempt < 0
                or semantic_attempt != start.get("semantic_attempt")
                or isinstance(revision_attempt, bool)
                or not isinstance(revision_attempt, int)
                or revision_attempt < 0
                or revision_attempt != start.get("revision_attempt")
                or event.get("session_id") != start.get("session_id")
                or not isinstance(retry_operation, str)
                or retry_operation not in allowed_retry_operations
                or not isinstance(error_code, str)
                or error_code not in {code.value for code in ErrorCode}
                or not isinstance(retryable, bool)
                or retryable != expected_retryable
                or not isinstance(event.get("error"), str)
                or not event["error"].startswith(error_code + ":")
            ):
                raise CwError(f"Workflow retry failure event is inconsistent: {index}", ErrorCode.INVALID_STATE)
            retry_terminals.add(retry_id)
        if action == "retry_completed":
            retry_id = event.get("retry_id")
            start = retry_starts.get(retry_id) if isinstance(retry_id, str) else None
            evidence = event.get("evidence")
            result_code = event.get("result_code")
            result_status = event.get("result_status")
            if (
                start is None
                or retry_id in retry_terminals
                or event.get("phase") != start.get("phase")
                or event.get("operation") != start.get("operation")
                or event.get("retry_attempt") != start.get("retry_attempt")
                or event.get("session_id") != start.get("session_id")
                or isinstance(result_code, bool)
                or not isinstance(result_code, int)
                or result_code < 0
                or not isinstance(result_status, str)
                or result_status not in {status.value for status in WorkflowState}
                or not isinstance(evidence, dict)
                or set(evidence) - {"last_review", "last_gate", "readiness"}
            ):
                raise CwError(f"Workflow retry completion event is inconsistent: {index}", ErrorCode.INVALID_STATE)
            for evidence_item in evidence.values():
                if (
                    not isinstance(evidence_item, dict)
                    or set(evidence_item) != {"reference", "sha256"}
                    or not isinstance(evidence_item.get("reference"), str)
                    or not isinstance(evidence_item.get("sha256"), str)
                    or SHA256.fullmatch(evidence_item["sha256"]) is None
                ):
                    raise CwError(f"Workflow retry completion evidence is invalid: {index}", ErrorCode.INVALID_STATE)
                evidence_path = safe_project_path(root, evidence_item["reference"], must_exist=True)
                if evidence_path.is_symlink() or sha256_file(evidence_path) != evidence_item["sha256"]:
                    raise CwError(f"Workflow retry completion evidence changed: {index}", ErrorCode.INTEGRITY_ERROR)
            retry_terminals.add(retry_id)
        if action == "retry_reconciled":
            retry_id = event.get("retry_id")
            start = retry_starts.get(retry_id) if isinstance(retry_id, str) else None
            reference = event.get("receipt")
            digest = event.get("receipt_sha256")
            authorization_sha256 = event.get("authorization_sha256")
            if (
                start is None
                or retry_id in retry_terminals
                or event.get("phase") != start.get("phase")
                or event.get("operation") != start.get("operation")
                or event.get("retry_attempt") != start.get("retry_attempt")
                or event.get("disposition") != "interrupted"
                or not isinstance(event.get("reason"), str)
                or not event["reason"].strip()
                or not isinstance(reference, str)
                or not isinstance(digest, str)
                or SHA256.fullmatch(digest) is None
                or not isinstance(authorization_sha256, str)
                or SHA256.fullmatch(authorization_sha256) is None
            ):
                raise CwError(f"Workflow retry reconciliation event is invalid: {index}", ErrorCode.INVALID_STATE)
            from .retry_reconciliation import validate_retry_reconciliation_receipt

            receipt = validate_retry_reconciliation_receipt(
                root,
                reference,
                digest,
                retry_id=retry_id,
                retry_attempt=int(start["retry_attempt"]),
                operation=str(start["operation"]),
                phase=start.get("phase"),
            )
            start_index = next(
                (position for position, item in enumerate(history)
                 if isinstance(item, dict)
                 and item.get("action") == "retry_started"
                 and item.get("retry_id") == retry_id),
                None,
            )
            if (
                receipt.get("workflow_id") != workflow.id
                or receipt.get("reason") != event.get("reason")
                or receipt.get("retry_start_index") != start_index
                or receipt.get("authorization_sha256") != authorization_sha256
            ):
                raise CwError(f"Workflow retry reconciliation receipt is inconsistent: {index}", ErrorCode.INVALID_STATE)
            retry_terminals.add(retry_id)
        if action == "plan_rebaseline_proposed":
            from .revisions import load_proposal, proposal_path

            proposal = event.get("proposal")
            if not isinstance(proposal, str) or not proposal.startswith(".cw/plan-proposals/"):
                raise CwError(f"Plan rebaseline proposal event is invalid: {index}", ErrorCode.INVALID_STATE)
            loaded = load_proposal(root, Path(proposal).stem)
            canonical_proposal = proposal_path(root, loaded["proposal_id"]).relative_to(root).as_posix()
            if (
                proposal != canonical_proposal
                or loaded.get("phase") != phase
                or loaded.get("old_plan_revision_id") != event.get("old_plan_revision_id")
                or loaded.get("new_plan_revision_id") != event.get("new_plan_revision_id")
                or loaded.get("created_at") != event.get("timestamp")
            ):
                raise CwError(f"Plan rebaseline proposal event is inconsistent: {index}", ErrorCode.INVALID_STATE)
        if action == "plan_rebaseline_authorized" and (
            not isinstance(event.get("proposal"), str)
            or not isinstance(event.get("operation_id"), str)
            or not isinstance(event.get("actor_id"), str)
            or not isinstance(event.get("authorization_nonce"), str)
        ):
            raise CwError(f"Plan rebaseline authorization event is invalid: {index}", ErrorCode.INVALID_STATE)
        if action == "review_superseded" and (
            not isinstance(event.get("review"), str)
            or not isinstance(event.get("supersession"), str)
            or not isinstance(event.get("old_plan_revision_id"), str)
            or not isinstance(event.get("new_plan_revision_id"), str)
        ):
            raise CwError(f"Review supersession event is invalid: {index}", ErrorCode.INVALID_STATE)
        if action == "plan_revision_activated" and (
            not isinstance(event.get("plan_revision_id"), str)
            or not isinstance(event.get("parent_plan_revision_id"), str)
        ):
            raise CwError(f"Plan revision activation event is invalid: {index}", ErrorCode.INVALID_STATE)
        if action == "plan_approved":
            from .revisions import canonical_document_hash, load_revision, revision_id
            from .workflow import workflow_from_document

            required = {
                "proposal_snapshot", "proposal_snapshot_sha256", "proposal_workflow_sha256",
                "proposal_plan_revision_id", "approved_workflow_sha256",
                "approved_plan_revision_id", "actor_id", "actor_origin",
            }
            reference = event.get("proposal_snapshot")
            if (
                not required.issubset(event)
                or not isinstance(reference, str)
                or not reference.startswith(".cw/plan-approvals/")
                or not isinstance(event.get("actor_id"), str)
                or not event.get("actor_id")
                or event.get("actor_origin") != "human_cli"
                or any(
                    not isinstance(event.get(key), str) or SHA256.fullmatch(event[key]) is None
                    for key in (
                        "proposal_snapshot_sha256", "proposal_workflow_sha256",
                        "approved_workflow_sha256",
                    )
                )
            ):
                raise CwError(f"Plan approval history is invalid: {index}", ErrorCode.INVALID_STATE)
            snapshot_path = safe_project_path(root, reference, must_exist=True)
            snapshot = load_json(snapshot_path)
            proposal = snapshot.get("workflow") if isinstance(snapshot, dict) else None
            if (
                snapshot_path.is_symlink()
                or not snapshot_path.is_file()
                or sha256_file(snapshot_path) != event["proposal_snapshot_sha256"]
                or not isinstance(snapshot, dict)
                or set(snapshot) != {
                    "schema_version", "kind", "plan_revision_id",
                    "source_workflow_sha256", "canonical_workflow_sha256", "workflow",
                }
                or snapshot.get("schema_version") != 1
                or snapshot.get("kind") != "plan_approval_proposal"
                or not isinstance(proposal, dict)
                or not isinstance(proposal.get("workflow"), dict)
                or proposal["workflow"].get("status") != "PROPOSED"
                or snapshot.get("source_workflow_sha256") != event["proposal_workflow_sha256"]
                or snapshot.get("canonical_workflow_sha256") != canonical_document_hash(proposal)
                or snapshot.get("plan_revision_id") != event["proposal_plan_revision_id"]
                or revision_id(proposal) != event["proposal_plan_revision_id"]
            ):
                raise CwError(f"Plan approval proposal snapshot is inconsistent: {index}", ErrorCode.INVALID_STATE)
            workflow_from_document(root, proposal)
            approved = load_revision(root, str(event["approved_plan_revision_id"]))
            approved_document = copy.deepcopy(proposal)
            approved_document.setdefault("workflow", {})["status"] = "APPROVED"
            if (
                approved.get("plan_revision_id") != event["approved_plan_revision_id"]
                or approved.get("canonical_workflow_sha256") != canonical_document_hash(approved_document)
                or approved.get("workflow") != approved_document
                or approved.get("source_workflow_sha256") != event["approved_workflow_sha256"]
                or revision_id(approved_document) != event["approved_plan_revision_id"]
            ):
                raise CwError(f"Plan approval revision transition is inconsistent: {index}", ErrorCode.INVALID_STATE)
        if action == "plan_amended" and (
            not isinstance(event.get("previous_workflow_sha256"), str)
            or SHA256.fullmatch(event["previous_workflow_sha256"]) is None
            or not isinstance(event.get("workflow_sha256"), str)
            or SHA256.fullmatch(event["workflow_sha256"]) is None
            or not isinstance(event.get("completion_contract_sha256"), str)
            or not isinstance(event.get("backup"), str)
            or not event["backup"].startswith(".cw/backups/")
            or not isinstance(event.get("input_sha256"), str)
            or SHA256.fullmatch(event["input_sha256"]) is None
        ):
            raise CwError(f"Plan amendment event is invalid: {index}", ErrorCode.INVALID_STATE)
        if action == "plan_amended":
            from .completion import contract_hash
            from .revisions import load_revision, revision_id

            backup = safe_project_path(root, event["backup"], must_exist=True)
            backup_workflow = backup / "phases.yaml"
            expected_contract = contract_hash(workflow.completion_target) if workflow.completion_target else "none"
            if (
                backup.is_symlink()
                or not backup.is_dir()
                or backup_workflow.is_symlink()
                or not backup_workflow.is_file()
                or sha256_file(backup_workflow) != event["previous_workflow_sha256"]
                or event["completion_contract_sha256"] != expected_contract
            ):
                raise CwError(f"Plan amendment evidence is inconsistent: {index}", ErrorCode.INVALID_STATE)
            revision_fields = (
                    "previous_state_sha256", "old_plan_revision_id", "old_plan_revision_sha256",
                    "new_plan_revision_id", "new_plan_revision_sha256",
            )
            if any(key in event for key in revision_fields):
                if not set(revision_fields).issubset(event):
                    raise CwError(f"Plan amendment revision transition is incomplete: {index}", ErrorCode.INVALID_STATE)
                backup_state = backup / "state.json"
                try:
                    old_revision = load_revision(root, str(event.get("old_plan_revision_id")))
                    new_revision = load_revision(root, str(event.get("new_plan_revision_id")))
                    prior_state = load_json(backup_state)
                except CwError:
                    raise
                if (
                    any(not isinstance(event.get(key), str) for key in revision_fields)
                    or any(SHA256.fullmatch(str(event.get(key))) is None for key in (
                        "previous_state_sha256", "old_plan_revision_sha256", "new_plan_revision_sha256",
                    ))
                    or sha256_file(backup_state) != event.get("previous_state_sha256")
                    or not isinstance(prior_state, dict)
                    or prior_state.get("active_plan_revision") != event.get("old_plan_revision_id")
                    or prior_state.get("active_plan_revision_sha256") != event.get("old_plan_revision_sha256")
                    or old_revision.get("canonical_workflow_sha256") != event.get("old_plan_revision_sha256")
                    or new_revision.get("canonical_workflow_sha256") != event.get("new_plan_revision_sha256")
                    or new_revision.get("parent_plan_revision_id") != event.get("old_plan_revision_id")
                    or revision_id(new_revision.get("workflow", {})) != event.get("new_plan_revision_id")
                    or not any(
                        isinstance(candidate, dict)
                        and candidate.get("action") == "plan_revision_activated"
                        and candidate.get("timestamp") == event.get("timestamp")
                        and candidate.get("plan_revision_id") == event.get("new_plan_revision_id")
                        and candidate.get("parent_plan_revision_id") == event.get("old_plan_revision_id")
                        for candidate in state.get("history", [])
                    )
                ):
                    raise CwError(f"Plan amendment revision transition is inconsistent: {index}", ErrorCode.INVALID_STATE)
        if action == "phase_artifacts_amended":
            required = {
                "proposal_id", "previous_workflow_sha256", "workflow_sha256",
                "previous_state_sha256", "completion_contract_sha256",
                "previous_plan_revision", "new_plan_revision", "added_artifacts",
                "superseded_evidence", "backup", "reason", "operator",
            }
            if (
                not required.issubset(event)
                or not re.fullmatch(r"pa-[0-9a-f]{64}", str(event.get("proposal_id")))
                or any(SHA256.fullmatch(str(event.get(key))) is None for key in (
                    "previous_workflow_sha256", "workflow_sha256", "previous_state_sha256",
                ))
                or not isinstance(event.get("added_artifacts"), list)
                or not isinstance(event.get("added_review_paths", []), list)
                or not isinstance(event.get("future_artifact_review_paths", []), list)
                or (
                    not event["added_artifacts"]
                    and not event.get("added_review_paths", [])
                    and not event.get("future_artifact_review_paths", [])
                )
                or not isinstance(event.get("superseded_evidence"), list)
                or not isinstance(event.get("reason"), str)
                or not event["reason"].strip()
            ):
                raise CwError(f"Active plan amendment event is invalid: {index}", ErrorCode.INVALID_STATE)
            from .completion import contract_hash
            from .revisions import load_revision

            backup = safe_project_path(root, str(event["backup"]), must_exist=True)
            previous = load_revision(root, str(event["previous_plan_revision"]))
            current = load_revision(root, str(event["new_plan_revision"]))
            previous_phase = next(
                (item for item in previous["workflow"]["phases"] if item.get("id") == phase), None,
            )
            current_phase = next(
                (item for item in current["workflow"]["phases"] if item.get("id") == phase), None,
            )
            old_artifacts = previous_phase.get("artifacts", []) if isinstance(previous_phase, dict) else []
            new_artifacts = current_phase.get("artifacts", []) if isinstance(current_phase, dict) else []
            old_review_paths = previous_phase.get("review_paths", []) if isinstance(previous_phase, dict) else []
            new_review_paths = current_phase.get("review_paths", []) if isinstance(current_phase, dict) else []
            added_review_paths = event.get("added_review_paths", [])
            future_additions = event.get("future_artifact_review_paths", [])
            safe_added_review_paths = (
                added_review_paths
                if isinstance(added_review_paths, list)
                and all(isinstance(value, str) for value in added_review_paths)
                else []
            )
            safe_future_additions = [
                item for item in future_additions
                if isinstance(item, dict)
                and isinstance(item.get("phase_id"), str)
                and isinstance(item.get("path"), str)
            ] if isinstance(future_additions, list) else []
            normalized_current = copy.deepcopy(current["workflow"])
            normalized_current["workflow"]["status"] = previous["workflow"]["workflow"]["status"]
            normalized_phase = next(
                (item for item in normalized_current["phases"] if item.get("id") == phase), None,
            )
            if isinstance(normalized_phase, dict):
                normalized_phase["artifacts"] = copy.deepcopy(old_artifacts)
                normalized_phase["review_paths"] = copy.deepcopy(old_review_paths)
            from .plan_amendment import (
                _covered_by_review_paths,
                _declared_review_producer,
            )
            from .workflow import workflow_from_document

            previous_phases = previous["workflow"].get("phases", [])
            current_phases = current["workflow"].get("phases", [])
            previous_workflow_model = (
                workflow_from_document(root, previous["workflow"])
                if isinstance(future_additions, list)
                and any(
                    isinstance(item, dict) and "producer_phase_id" in item
                    for item in future_additions
                )
                else None
            )
            previous_positions = {
                item.get("id"): position
                for position, item in enumerate(previous_phases)
                if isinstance(item, dict)
            }
            amendment_position = previous_positions.get(phase)
            future_seen: set[tuple[str, str]] = set()
            future_valid = isinstance(future_additions, list)
            if future_valid:
                for item in future_additions:
                    old_future_keys = {"phase_id", "path", "justification", "observed_sha256"}
                    new_future_keys = old_future_keys | {"producer_phase_id"}
                    if (
                        not isinstance(item, dict)
                        or frozenset(item) not in {frozenset(old_future_keys), frozenset(new_future_keys)}
                        or not isinstance(item.get("phase_id"), str)
                        or not isinstance(item.get("path"), str)
                        or not isinstance(item.get("justification"), str)
                        or not item["justification"].strip()
                        or (
                            "producer_phase_id" in item
                            and (not isinstance(item.get("producer_phase_id"), str) or not item["producer_phase_id"])
                        )
                        or (
                            item.get("observed_sha256") is not None
                            and not re.fullmatch(r"sha256:[0-9a-f]{64}", str(item.get("observed_sha256")))
                        )
                    ):
                        future_valid = False
                        break
                    pair = (item["phase_id"], item["path"])
                    target_position = previous_positions.get(item["phase_id"])
                    old_target = next(
                        (candidate for candidate in previous_phases if candidate.get("id") == item["phase_id"]),
                        None,
                    )
                    new_target = next(
                        (candidate for candidate in current_phases if candidate.get("id") == item["phase_id"]),
                        None,
                    )
                    expected_target_additions = (
                        list(safe_added_review_paths) if item["phase_id"] == phase else []
                    ) + [
                        entry["path"] for entry in safe_future_additions
                        if isinstance(entry, dict) and entry.get("phase_id") == item["phase_id"]
                    ]
                    if len(expected_target_additions) != len(set(expected_target_additions)):
                        future_valid = False
                        break
                    observed_target_additions = (
                        [value for value in new_target.get("review_paths", []) if value not in old_target.get("review_paths", [])]
                        if isinstance(new_target, dict) and isinstance(old_target, dict) else []
                    )
                    producer_valid = item["path"] in old_target.get("artifacts", []) if isinstance(old_target, dict) else False
                    producer_phase_id = None
                    if "producer_phase_id" in item:
                        try:
                            if previous_workflow_model is None:
                                raise CwError(
                                    "Historical workflow cannot verify the artifact producer",
                                    ErrorCode.INVALID_STATE,
                                )
                            producer_phase_id = _declared_review_producer(
                                previous_workflow_model, item["phase_id"], item["path"],
                            )
                            producer_valid = producer_phase_id == item["producer_phase_id"]
                        except CwError:
                            producer_valid = False
                    active_predecessor_reference = (
                        target_position == amendment_position
                        and amendment_position is not None
                        and producer_valid
                        and isinstance(producer_phase_id, str)
                        and producer_phase_id in previous_positions
                        and previous_positions[producer_phase_id] < amendment_position
                    )
                    if (
                        pair in future_seen
                        or amendment_position is None
                        or target_position is None
                        or target_position < amendment_position
                        or (target_position == amendment_position and not active_predecessor_reference)
                        or not isinstance(old_target, dict)
                        or not isinstance(new_target, dict)
                        or not producer_valid
                        or _covered_by_review_paths(item["path"], tuple(old_target.get("review_paths", [])))
                        or item["path"] not in new_target.get("review_paths", [])
                        or observed_target_additions != expected_target_additions
                        or any(value not in new_target.get("review_paths", []) for value in old_target.get("review_paths", []))
                    ):
                        future_valid = False
                        break
                    future_seen.add(pair)
                    normalized_target = next(
                        candidate for candidate in normalized_current["phases"]
                        if candidate.get("id") == item["phase_id"]
                    )
                    normalized_target["review_paths"] = copy.deepcopy(old_target.get("review_paths", []))
            expected_contract = contract_hash(workflow.completion_target) if workflow.completion_target else "none"
            expected_active_review_additions = list(safe_added_review_paths) + [
                item["path"] for item in safe_future_additions
                if isinstance(item, dict) and item.get("phase_id") == phase and isinstance(item.get("path"), str)
            ]
            if (
                backup.is_symlink()
                or not backup.is_dir()
                or sha256_file(backup / "phases.yaml") != event["previous_workflow_sha256"]
                or sha256_file(backup / "state.json") != event["previous_state_sha256"]
                or event["completion_contract_sha256"] != expected_contract
                or not isinstance(previous_phase, dict)
                or not isinstance(current_phase, dict)
                or not isinstance(normalized_phase, dict)
                or [value for value in new_artifacts if value not in old_artifacts] != event["added_artifacts"]
                or any(value not in new_artifacts for value in old_artifacts)
                or not isinstance(added_review_paths, list)
                or any(not isinstance(value, str) for value in added_review_paths)
                or not future_valid
                or [value for value in new_review_paths if value not in old_review_paths]
                != expected_active_review_additions
                or any(value not in new_review_paths for value in old_review_paths)
                or normalized_current != previous["workflow"]
            ):
                raise CwError(f"Active plan amendment evidence is inconsistent: {index}", ErrorCode.INVALID_STATE)
            if event.get("proposal_sha256") is not None:
                authorization_reference = event.get("authorization_reference")
                proposal_id = event.get("proposal_id")
                if (
                    not isinstance(authorization_reference, str)
                    or authorization_reference != f".cw/plan-amendments/{proposal_id}.json"
                    or not isinstance(proposal_id, str)
                    or not re.fullmatch(r"pa-[0-9a-f]{64}", proposal_id)
                    or not re.fullmatch(r"sha256:[0-9a-f]{64}", str(event.get("proposal_sha256")))
                    or not isinstance(event.get("authorization_sha256"), str)
                    or SHA256.fullmatch(str(event.get("authorization_sha256"))) is None
                ):
                    raise CwError(f"Active plan amendment authorization is invalid: {index}", ErrorCode.INVALID_STATE)
                operation = load_json(safe_project_path(root, authorization_reference, must_exist=True))
                result = operation.get("result") if isinstance(operation, dict) else None
                grant = operation.get("authorization") if isinstance(operation, dict) else None
                grant_sha256 = (
                    sha256_bytes(json.dumps(
                        grant, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                    ).encode("utf-8"))
                    if isinstance(grant, dict) else None
                )
                if (
                    not isinstance(result, dict)
                    or result.get("operation") != "ADD_PHASE_REVIEW_SCOPE"
                    or result.get("proposal_sha256") != event.get("proposal_sha256")
                    or result.get("authorization_sha256") != event.get("authorization_sha256")
                    or result.get("future_artifact_review_paths", []) != event.get("future_artifact_review_paths", [])
                    or not isinstance(grant, dict)
                    or grant.get("action") != "plan.active_amendment.apply"
                    or grant.get("resource_id") != event.get("proposal_sha256")
                    or grant.get("operation_id") != proposal_id
                    or grant.get("actor_origin") not in {"human_cli", "chatgpt_app", "codex_plugin"}
                    or grant.get("actor_id") != event.get("operator")
                    or operation.get("operator") != event.get("operator")
                    or not isinstance(grant.get("issued_at"), str)
                    or not isinstance(grant.get("expires_at"), str)
                    or not isinstance(grant.get("authorization_nonce"), str)
                    or AUTHORIZATION_NONCE.fullmatch(str(grant.get("authorization_nonce"))) is None
                    or grant_sha256 != event.get("authorization_sha256")
                ):
                    raise CwError(f"Active plan amendment authorization evidence is inconsistent: {index}", ErrorCode.INVALID_STATE)
    infrastructure = state.get("infrastructure_error")
    if isinstance(infrastructure, dict):
        retry_outcome = infrastructure.get("retry_outcome")
        has_reconciliation_reference = any(
            key in infrastructure for key in ("retry_reconciliation", "retry_reconciled_at")
        )
        if retry_outcome == "interrupted":
            retry_id = infrastructure.get("retry_id")
            start = retry_starts.get(retry_id) if isinstance(retry_id, str) else None
            reconciliation_event = next(
                (
                    event for event in history
                    if isinstance(event, dict)
                    and event.get("action") == "retry_reconciled"
                    and event.get("retry_id") == retry_id
                ),
                None,
            )
            if (
                not isinstance(retry_id, str)
                or start is None
                or reconciliation_event is None
                or infrastructure.get("retry_attempt") != start.get("retry_attempt")
                or infrastructure.get("retry_started_operation") != start.get("operation")
                or infrastructure.get("retry_started_at") != start.get("timestamp")
                or infrastructure.get("phase") != start.get("phase")
                or infrastructure.get("semantic_attempt") != start.get("semantic_attempt")
                or infrastructure.get("revision_attempt") != start.get("revision_attempt")
                or infrastructure.get("session_id") != start.get("session_id")
                or reconciliation_event.get("retry_attempt") != start.get("retry_attempt")
                or reconciliation_event.get("operation") != start.get("operation")
                or reconciliation_event.get("phase") != start.get("phase")
                or infrastructure.get("retry_reconciliation") != reconciliation_event.get("receipt")
                or infrastructure.get("retry_reconciled_at") != reconciliation_event.get("timestamp")
            ):
                raise CwError(
                    "Durable retry reconciliation diagnostic does not match history",
                    ErrorCode.INVALID_STATE,
                )
        elif has_reconciliation_reference:
            raise CwError(
                "Retry reconciliation diagnostic is attached to a non-interrupted retry",
                ErrorCode.INVALID_STATE,
            )
    adoption_events = [
        event for event in history
        if isinstance(event, dict) and event.get("action") == "artifact_candidate_adopted"
    ]
    adoption_references: set[str] = set()
    if adoption_events:
        from .artifact_adoption import validate_adoption_event

        for event in adoption_events:
            receipt = validate_adoption_event(root, event)
            adoption_references.add(f".cw/adoptions/{receipt['adoption_id']}.json")
    metadata_events = [
        event for event in history
        if isinstance(event, dict) and event.get("action") == "protected_metadata_reconciled"
    ]
    metadata_references: set[str] = set()
    if metadata_events:
        from .protected_metadata_reconciliation import validate_protected_metadata_event

        for event in metadata_events:
            receipt = validate_protected_metadata_event(root, event)
            metadata_references.add(f".cw/protected-metadata-reconciliations/{receipt['proposal_id']}.json")
    metadata_receipt_directory = root / ".cw/protected-metadata-reconciliations"
    if metadata_receipt_directory.exists() or metadata_receipt_directory.is_symlink():
        if metadata_receipt_directory.is_symlink() or not metadata_receipt_directory.is_dir():
            raise CwError("Protected metadata reconciliation receipt directory is unsafe", ErrorCode.INTEGRITY_ERROR)
        for entry in metadata_receipt_directory.iterdir():
            reference = entry.relative_to(root).as_posix()
            if entry.is_symlink() or not entry.is_file() or entry.suffix != ".json" or reference not in metadata_references:
                raise CwError("Unexpected or unreferenced protected metadata reconciliation receipt", ErrorCode.INTEGRITY_ERROR)
    metadata_proposal_directory = root / ".cw/protected-metadata-proposals"
    if metadata_proposal_directory.exists() or metadata_proposal_directory.is_symlink():
        if metadata_proposal_directory.is_symlink() or not metadata_proposal_directory.is_dir():
            raise CwError("Protected metadata proposal directory is unsafe", ErrorCode.INTEGRITY_ERROR)
        from .protected_metadata_reconciliation import _validate_proposal

        for entry in metadata_proposal_directory.iterdir():
            if entry.is_symlink() or not entry.is_file() or entry.suffix != ".json":
                raise CwError("Unexpected protected metadata reconciliation proposal", ErrorCode.INTEGRITY_ERROR)
            _validate_proposal(root, entry.stem)
    from .artifact_adoption import validate_adoption_event

    for index, event in enumerate(history):
        if not isinstance(event, dict) or event.get("action") != "candidate_continuation_started":
            continue
        proposal_id = event.get("proposal_id")
        adoption_event = next((
            prior for prior in history[:index]
            if isinstance(prior, dict)
            and prior.get("action") == "artifact_candidate_adopted"
            and prior.get("proposal_id") == proposal_id
        ), None)
        if (
            not isinstance(adoption_event, dict)
            or not isinstance(event.get("session_id"), str)
            or re.fullmatch(r"[0-9a-f]{32}", event["session_id"]) is None
            or not isinstance(event.get("run_id"), str)
            or re.fullmatch(r"run_[0-9a-f]{32}", event["run_id"]) is None
            or event.get("focused") is not True
        ):
            raise CwError(f"Candidate continuation identity is invalid: {index}", ErrorCode.INVALID_STATE)
        receipt = validate_adoption_event(root, adoption_event)
        if (
            event.get("phase") != receipt["phase"]
            or event.get("receipt_sha256") != receipt["receipt_sha256"]
            or event.get("inventory_sha256") != receipt["inventory_sha256"]
        ):
            raise CwError(f"Candidate continuation does not match its adoption: {index}", ErrorCode.INTEGRITY_ERROR)
    adoption_directory = root / ".cw/adoptions"
    if adoption_directory.exists() or adoption_directory.is_symlink():
        if adoption_directory.is_symlink() or not adoption_directory.is_dir():
            raise CwError("Candidate adoption receipt directory is unsafe", ErrorCode.INTEGRITY_ERROR)
        from .governed_content_references import (
            REFERENCES as CONTENT_REFERENCES,
            REFERENCE_PROPOSALS as CONTENT_REFERENCE_PROPOSALS,
            audit_content_reference_storage,
        )

        content_reference_directories = {
            CONTENT_REFERENCES.rsplit("/", 1)[-1],
            CONTENT_REFERENCE_PROPOSALS.rsplit("/", 1)[-1],
        }
        for entry in adoption_directory.iterdir():
            if entry.name in content_reference_directories:
                if entry.is_symlink() or not entry.is_dir():
                    raise CwError("Governed content reference directory is unsafe", ErrorCode.INTEGRITY_ERROR)
                continue
            reference = entry.relative_to(root).as_posix()
            if entry.is_symlink() or not entry.is_file() or entry.suffix != ".json" or reference not in adoption_references:
                raise CwError("Unexpected or unreferenced candidate adoption receipt", ErrorCode.INTEGRITY_ERROR)
        audit_content_reference_storage(root)
    proposal_directory = root / ".cw/adoption-proposals"
    if proposal_directory.exists() or proposal_directory.is_symlink():
        if proposal_directory.is_symlink() or not proposal_directory.is_dir():
            raise CwError("Candidate adoption proposal directory is unsafe", ErrorCode.INTEGRITY_ERROR)
        from .artifact_adoption import _validate_proposal

        for entry in proposal_directory.iterdir():
            if entry.is_symlink() or not entry.is_file() or entry.suffix != ".json":
                raise CwError("Unexpected candidate adoption proposal", ErrorCode.INTEGRITY_ERROR)
            _validate_proposal(root, entry.stem)

    from .completion import audit_completion_history
    from .rebaseline_recovery import _validate_recovery_receipts
    from .revisions import audit_revisions

    _validate_recovery_receipts(root, state)
    completion = audit_completion_history(root, workflow)
    revision_audit = audit_revisions(root, workflow, state)
    result = {"reviews": len(review_files), "gates": len(gate_files), "events": len(history)}
    if adoption_events:
        result["artifact_adoptions"] = len(adoption_events)
    if metadata_events:
        result["protected_metadata_reconciliations"] = len(metadata_events)
    if not revision_audit["legacy_derived"] or revision_audit["superseded_reviews"]:
        result.update({
            "plan_revisions": 1 + len(revision_audit["superseded_plan_revisions"]),
            "superseded_reviews": revision_audit["superseded_reviews"],
        })
    if workflow.completion_target is not None or any(completion.values()):
        result.update(completion)
    if evidence_supersessions:
        result["superseded_evidence"] = len(evidence_supersessions)
    return result
