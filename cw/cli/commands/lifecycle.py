from __future__ import annotations

import argparse
import copy
import sys
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from cw.adapters.codex import CodexAdapter
from cw.core.authorization import (
    Actor,
    ActorOrigin,
    OperationContext,
    issue_user_authorization,
)
from cw.core.diagnostics import state_error
from cw.core.errors import CwError, ErrorCode
from cw.core.gates import gate_path, validate_gate
from cw.core.initialize import backup_metadata, initialize
from cw.core.initialize import repair as repair_metadata
from cw.core.locking import operation_lock
from cw.core.models import WorkflowState
from cw.core.plan_amendment import (
    ACTIVE_AMENDMENT_AUTHORIZATION,
    amend_plan,
    apply_active_artifact_amendment,
    apply_active_review_scope_amendment,
    create_active_review_scope_proposal,
    prepare_active_artifact_amendment,
    prepare_active_review_scope_amendment,
    show_active_review_scope_proposal,
)
from cw.core.plan_import import import_plan
from cw.core.protected_metadata_reconciliation import (
    AUTHORIZATION_ACTION as PROTECTED_METADATA_AUTHORIZATION,
)
from cw.core.protected_metadata_reconciliation import (
    apply_protected_metadata_reconciliation,
    create_protected_metadata_reconciliation_proposal,
    prepare_protected_metadata_reconciliation,
    recover_protected_metadata_reconciliation,
    show_protected_metadata_reconciliation_proposal,
)
from cw.core.rebaseline_recovery import (
    apply_rebaseline_recovery,
    preview_rebaseline_recovery,
    recover_rebaseline_recovery_transaction,
    write_reopen_receipt,
)
from cw.core.recovery import mark_infrastructure_error
from cw.core.revisions import (
    apply_rebaseline,
    authorization_resource,
    canonical_document_hash,
    create_rebaseline_proposal,
    load_proposal,
    persist_revision,
    revision_id,
    revision_payload,
)
from cw.core.session_disposition import (
    AUTHORIZATION_ACTION as SESSION_DISPOSITION_AUTHORIZATION,
)
from cw.core.session_disposition import (
    apply_session_disposition,
    create_session_disposition_proposal,
    ensure_no_pending_session_disposition,
    prepare_session_disposition,
    recover_session_disposition_transaction,
    show_session_disposition_proposal,
)
from cw.core.state import (
    bind_plan,
    initial_state,
    load_state,
    save_state,
    transition,
    validate_state,
)
from cw.core.utils import atomic_json_new, safe_project_path, sha256_file, utc_now
from cw.core.workflow import (
    _read_document,
    load_workflow,
    load_workflow_document_snapshot,
    workflow_from_document,
    workflow_hash,
    write_workflow,
)
from cw.planning.planner import Planner
from cw.ui.console import Console, emit_json

RootResolver = Callable[[], Path]
ContextLoader = Callable[[Path], tuple[Any, dict[str, Any], Any]]


def command_init(args: argparse.Namespace, console: Console, *, root_resolver: RootResolver) -> int:
    root = root_resolver()
    with operation_lock(root, "init"):
        project, created = initialize(root)
    workflow = load_workflow(root)
    payload = {
        "project": project.project_id,
        "created": created,
        "static": ".codex/",
        "runtime": ".cw/",
        "plan": "NOT_CREATED",
    }
    if args.json:
        emit_json(payload)
    else:
        console.header("Initialize")
        console.item("✓", "Workflow initialized" if created else "Workflow already initialized")
        console.field("Project", project.project_id)
        console.field("Static", ".codex/")
        console.field("Runtime", ".cw/")
        console.field("Plan", "NOT CREATED" if workflow.status == "NOT_CREATED" else workflow.status)
        if workflow.status == "NOT_CREATED":
            console.run("cw plan")
    return 0


def _plan_payload(workflow: Any) -> dict[str, Any]:
    payload = {
        "workflow": workflow.id,
        "status": workflow.status,
        "goal": workflow.goal,
        "phases": [
            {
                "id": phase.id,
                "name": phase.name,
                "objective": phase.objective,
                "depends_on": list(phase.depends_on),
                "artifacts": list(phase.artifacts),
                "review_paths": list(phase.review_paths),
                "required_commands": [command.command for command in phase.required_commands],
                "required_command_details": [
                    {
                        "command": command.command,
                        "timeout_seconds": command.timeout_seconds,
                    }
                    for command in phase.required_commands
                ],
                "acceptance_criteria": [
                    criterion.__dict__ if hasattr(criterion, "__dict__") else {
                        "id": criterion.id,
                        "description": criterion.description,
                        "severity": criterion.severity.value,
                    }
                    for criterion in phase.acceptance_criteria
                ],
                "blocking_criteria": list(phase.blocking_criteria),
                "requires_human_approval": phase.requires_human_approval,
                "required_integrations": list(phase.required_integrations),
                "expected_evidence": list(phase.expected_evidence),
                "completion_requirements": list(phase.completion_requirements),
                **(
                    {"review_content_policy": phase.review_content_policy}
                    if phase.review_content_policy is not None else {}
                ),
            }
            for phase in workflow.phases
        ],
    }
    if workflow.preflight is not None:
        payload["preflight"] = workflow.preflight
    if workflow.completion_target is not None:
        from cw.core.completion import contract_payload

        payload["completion_target"] = contract_payload(workflow.completion_target)
    else:
        payload["completion_target"] = None
    return payload


def _show_plan(
    args: argparse.Namespace,
    console: Console,
    root: Path,
    state: dict[str, Any],
    workflow: Any,
) -> int:
    payload = _plan_payload(workflow)
    payload["workflow_sha256"] = workflow_hash(root / ".codex/workflow/phases.yaml")
    from cw.core.utils import sha256_file

    payload["state_sha256"] = sha256_file(root / ".cw/state.json")
    payload["current_phase"] = state.get("current_phase")
    for phase in payload["phases"]:
        phase["status"] = "current" if phase["id"] == state.get("current_phase") else "pending"
        if gate_path(root, phase["id"]).is_file():
            try:
                validate_gate(root, workflow, phase["id"])
                phase["status"] = "approved"
            except CwError:
                phase["status"] = "invalid"
    if args.json:
        emit_json(payload)
    else:
        console.header("Development Plan")
        console.field("Project", workflow.id)
        console.field("Status", workflow.status)
        console.field("Phases", len(workflow.phases))
        if workflow.completion_target is not None:
            console.field("Completion target", workflow.completion_target.name)
        if args.verbose:
            console.field("Goal", workflow.goal or "NOT DEFINED")
        console.line()
        for phase in workflow.phases:
            rendered = next(item for item in payload["phases"] if item["id"] == phase.id)
            marker = {"approved": "✓", "current": "→", "invalid": "!", "pending": "·"}[rendered["status"]]
            console.phase(marker, phase.id.split("-", 1)[0], phase.name)
            if args.verbose:
                console.wrapped(phase.objective, 6)
                if phase.depends_on:
                    console.field("Depends", ", ".join(phase.depends_on), 12)
                console.field("Criteria", len(phase.acceptance_criteria), 12)
        if not workflow.phases:
            console.item("!", "No plan has been created")
            console.run('cw plan --goal "..."')
    return 0


def _approve_plan(
    args: argparse.Namespace,
    console: Console,
    root: Path,
) -> int:
    with operation_lock(root, "plan-approve"):
        proposal_path = root / ".codex" / "workflow" / "phases.yaml"
        state = load_state(root)
        proposal_document, proposal_workflow_sha256 = load_workflow_document_snapshot(root)
        workflow = workflow_from_document(root, proposal_document)
        if workflow.status != "PROPOSED" or WorkflowState(state["status"]) is not WorkflowState.PLAN_PROPOSED:
            raise CwError("No proposed plan is awaiting approval", ErrorCode.INVALID_STATE)
        validate_state(root, state, workflow)
        bounded_review_paths = [
            (phase.id, rule["review_path"])
            for phase in workflow.phases
            for rule in (phase.review_content_policy or {}).get("rules", [])
            if rule["mode"] == "governed-hierarchical"
        ]
        if bounded_review_paths:
            if args.expected_workflow_sha256 and args.expected_workflow_sha256 != proposal_workflow_sha256:
                raise CwError(
                    "Expected workflow SHA-256 does not match the proposed plan",
                    ErrorCode.OPERATION_CONFLICT,
                    "Inspect the current plan again before approving its review representation.",
                )
            if not args.json:
                console.header("Plan approval includes bounded semantic review")
                console.field("Plan SHA-256", proposal_workflow_sha256)
                for phase_id, review_path in bounded_review_paths:
                    console.field("Phase", phase_id)
                    console.wrapped(
                        f"{review_path}: the full tree is checked for physical coverage and exact integrity, "
                        "but individual file contents are omitted from the Reviewer. This does not establish "
                        "authenticity, provenance, dependency trust, or offline closure.",
                        2,
                    )
            if args.yes:
                if args.expected_workflow_sha256 != proposal_workflow_sha256:
                    raise CwError(
                        "Bounded review approval with --yes requires the exact --expected-workflow-sha256",
                        ErrorCode.AUTHORIZATION_REQUIRED,
                        "Run cw plan show --json, then approve with --yes and the exact workflow SHA-256.",
                        exit_code=3,
                    )
            elif args.json or args.non_interactive or not sys.stdin.isatty():
                raise CwError(
                    "Bounded review policy requires explicit SHA-bound plan confirmation",
                    ErrorCode.AUTHORIZATION_REQUIRED,
                    "Inspect cw plan show --json, then run cw plan approve --yes --expected-workflow-sha256 <exact-sha256>.",
                    exit_code=3,
                )
            else:
                try:
                    confirmation = input(
                        "Type the exact plan SHA-256 to approve this bounded review representation "
                        f"({proposal_workflow_sha256}): "
                    ).strip()
                except (EOFError, OSError) as exc:
                    raise CwError(
                        "Interactive bounded review approval is unavailable",
                        ErrorCode.AUTHORIZATION_REQUIRED,
                        exit_code=3,
                    ) from exc
                if confirmation != proposal_workflow_sha256:
                    raise CwError("Bounded review policy was not explicitly approved", ErrorCode.AUTHORIZATION_REQUIRED, exit_code=3)
            rechecked_document, rechecked_sha256 = load_workflow_document_snapshot(root)
            if rechecked_sha256 != proposal_workflow_sha256 or rechecked_document != proposal_document:
                raise CwError("Plan changed during bounded review approval", ErrorCode.OPERATION_CONFLICT)
        elif args.expected_workflow_sha256:
            raise CwError(
                "--expected-workflow-sha256 is only accepted for a plan with bounded review policy",
                ErrorCode.USAGE_ERROR,
                exit_code=2,
            )
        proposal_identifier = revision_id(proposal_document)
        proposal_snapshot_dir = root / ".cw" / "plan-approvals"
        if proposal_snapshot_dir.is_symlink():
            raise CwError("Plan approval snapshot directory is unsafe", ErrorCode.INTEGRITY_ERROR)
        proposal_snapshot_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not proposal_snapshot_dir.is_dir():
            raise CwError("Plan approval snapshot directory is unsafe", ErrorCode.INTEGRITY_ERROR)
        proposal_snapshot = proposal_snapshot_dir / f"{proposal_identifier}.json"
        snapshot_payload = {
            "schema_version": 1,
            "kind": "plan_approval_proposal",
            "plan_revision_id": proposal_identifier,
            "source_workflow_sha256": proposal_workflow_sha256,
            "canonical_workflow_sha256": canonical_document_hash(proposal_document),
            "workflow": proposal_document,
        }
        if proposal_snapshot.exists() or proposal_snapshot.is_symlink():
            if proposal_snapshot.is_symlink() or not proposal_snapshot.is_file():
                raise CwError("Plan approval snapshot is unsafe", ErrorCode.INTEGRITY_ERROR)
            from cw.core.utils import load_json

            if load_json(proposal_snapshot) != snapshot_payload:
                raise CwError("Plan approval snapshot conflicts with this proposal", ErrorCode.INTEGRITY_ERROR)
        else:
            atomic_json_new(proposal_snapshot, snapshot_payload)
        current_document, current_workflow_sha256 = load_workflow_document_snapshot(root)
        if current_workflow_sha256 != proposal_workflow_sha256 or current_document != proposal_document:
            raise CwError(
                "Plan changed before approval could be applied",
                ErrorCode.OPERATION_CONFLICT,
                "Inspect the current plan and obtain confirmation for its exact SHA-256.",
            )
        approved_document = copy.deepcopy(proposal_document)
        approved_document.setdefault("workflow", {})["status"] = "APPROVED"
        write_workflow(proposal_path, approved_document)
        verified_document, approved_workflow_sha256 = load_workflow_document_snapshot(root)
        if verified_document != approved_document:
            raise CwError("Approved plan differs from the exact inspected proposal", ErrorCode.OPERATION_CONFLICT)
        workflow = workflow_from_document(root, approved_document)
        revision = revision_payload(
            root, approved_document, parent_revision_id=None,
            actor_id="local-operator", actor_origin=ActorOrigin.HUMAN_CLI.value,
        )
        persist_revision(root, revision)
        previous_revision = state.get("active_plan_revision")
        if isinstance(previous_revision, str) and previous_revision != revision["plan_revision_id"]:
            state["superseded_plan_revisions"] = [
                *[item for item in state.get("superseded_plan_revisions", []) if isinstance(item, str)],
                previous_revision,
            ]
        state["workflow_sha256"] = approved_workflow_sha256
        state["active_plan_revision"] = revision["plan_revision_id"]
        state["active_plan_revision_sha256"] = revision["canonical_workflow_sha256"]
        state.setdefault("history", []).append({
            "timestamp": utc_now(),
            "phase": None,
            "action": "plan_approved",
            "proposal_snapshot": proposal_snapshot.relative_to(root).as_posix(),
            "proposal_snapshot_sha256": sha256_file(proposal_snapshot),
            "proposal_workflow_sha256": proposal_workflow_sha256,
            "proposal_plan_revision_id": proposal_identifier,
            "approved_workflow_sha256": state["workflow_sha256"],
            "approved_plan_revision_id": revision["plan_revision_id"],
            "actor_id": "local-operator",
            "actor_origin": ActorOrigin.HUMAN_CLI.value,
        })
        transition(root, state, WorkflowState.READY)
    payload = {"status": "READY", "phases": len(workflow.phases)}
    if args.json:
        emit_json(payload)
    else:
        console.header("Plan")
        console.item("✓", "Plan approved")
        console.field("Phases", len(workflow.phases))
        console.run("cw")
    return 0


def command_plan(
    args: argparse.Namespace,
    console: Console,
    *,
    root_resolver: RootResolver,
    context: ContextLoader,
) -> int:
    action = getattr(args, "action", None)
    rebaseline_action = getattr(args, "rebaseline_action", None)
    if getattr(args, "dry_run", False) and not (
        action == "amend" or action == "rebaseline" and rebaseline_action == "recover"
    ):
        raise CwError(
            "--dry-run is supported only by explicit plan amendment and rebaseline recovery previews",
            ErrorCode.USAGE_ERROR,
            exit_code=2,
        )
    root = root_resolver()
    if action == "import":
        invalid_options = (
            not args.file or args.goal or args.proposal or args.authorize or args.apply or args.reason
            or args.dry_run or args.yes or args.non_interactive or args.phase or args.add_artifact
            or args.add_review_path or args.justification or args.propose or args.proposal_id or args.proposal_sha256
            or args.expected_workflow_sha256 or args.expected_state_sha256 or args.review_ref
            or args.expected_review_sha256 or args.expected_prior_gate_ref or args.expected_prior_gate_sha256
            or args.no_prior_gate or args.rebaseline_action or args.operation_id
        )
        if invalid_options:
            raise CwError(
                "Plan import requires only --file; imported plans are validated and remain PROPOSED",
                ErrorCode.USAGE_ERROR,
                exit_code=2,
            )
        with operation_lock(root, "plan-import"):
            project, state, workflow = context(root)
            payload = import_plan(
                root, project.project_id, args.file, state, workflow,
                expected_state_sha256=sha256_file(root / ".cw" / "state.json"),
                expected_workflow_sha256=workflow_hash(root / ".codex" / "workflow" / "phases.yaml"),
            )
        if args.json:
            emit_json(payload)
        else:
            console.header("Plan import")
            console.item("✓", "Structured plan imported and validated")
            console.field("Status", payload["status"])
            console.field("Phases", payload["phase_count"])
            console.field("Source SHA-256", payload["source_sha256"])
            console.field("Workflow SHA-256", payload["workflow_sha256"])
            console.field("Provenance", payload["provenance_receipt"])
            console.field("Approval required", "YES")
            console.run("cw plan approve")
        return 0
    if action == "rebaseline" and rebaseline_action == "recover":
        recovery_required = (
            args.phase, args.review_ref, args.expected_review_sha256,
            args.expected_workflow_sha256, args.expected_state_sha256, args.reason,
        )
        prior_gate_complete = (
            (bool(args.no_prior_gate) and not (args.expected_prior_gate_ref or args.expected_prior_gate_sha256))
            or (
                not args.no_prior_gate
                and bool(args.expected_prior_gate_ref and args.expected_prior_gate_sha256)
            )
        )
        if not all(recovery_required) or not prior_gate_complete or bool(args.dry_run) == bool(args.apply is True):
            raise CwError(
                "Rebaseline recovery requires phase, review reference, three CAS values, prior-gate authority, reason, and exactly one of --dry-run or --apply",
                ErrorCode.USAGE_ERROR,
                exit_code=2,
            )
        if isinstance(args.apply, str):
            raise CwError("Rebaseline recovery --apply does not accept a value", ErrorCode.USAGE_ERROR, exit_code=2)
        if args.goal or args.proposal or args.authorize or args.add_artifact or args.file:
            raise CwError("Rebaseline recovery received options for another operation", ErrorCode.USAGE_ERROR, exit_code=2)
        if args.dry_run:
            payload = preview_rebaseline_recovery(
                root, args.phase, args.review_ref, args.expected_review_sha256,
                args.expected_workflow_sha256, args.expected_state_sha256, args.reason,
                expected_prior_gate_reference=None if args.no_prior_gate else args.expected_prior_gate_ref,
                expected_prior_gate_sha256=None if args.no_prior_gate else args.expected_prior_gate_sha256,
            )
        else:
            with operation_lock(root, "plan-rebaseline-recover"):
                recover_rebaseline_recovery_transaction(root)
                payload = apply_rebaseline_recovery(
                    root, args.phase, args.review_ref, args.expected_review_sha256,
                    args.expected_workflow_sha256, args.expected_state_sha256, args.reason,
                    expected_prior_gate_reference=None if args.no_prior_gate else args.expected_prior_gate_ref,
                    expected_prior_gate_sha256=None if args.no_prior_gate else args.expected_prior_gate_sha256,
                )
        if args.json:
            emit_json(payload)
        else:
            console.header("Plan rebaseline recovery")
            console.field("Status", payload["status"])
            console.field("Phase", payload["phase"])
            console.field("Review", payload["review_reference"])
            console.field("Review SHA-256", payload["review_sha256"])
            console.field("Workflow CAS", payload["workflow_sha256"])
            console.field("State CAS", payload["state_sha256"])
            console.field("Previous state", payload["previous_status"])
            console.field("Resulting state", payload["resulting_status"])
            if payload.get("idempotent_replay") is True:
                console.item("↻", "Recovery already applied — idempotent replay; no project changes were made.")
                console.field("Recovery ID", payload.get("recovery_id"))
            if payload.get("backup"):
                console.field("Backup", payload["backup"])
            if payload.get("recovery_receipt"):
                console.field("Recovery receipt", payload["recovery_receipt"])
            console.action(
                "cw plan rebaseline --proposal <file> --reason <reason>",
                "Create a separate proposal requiring independent apply authorization",
            )
        return 0
    if getattr(args, "rebaseline_action", None) is not None:
        raise CwError("Recovery requires 'cw plan rebaseline recover'", ErrorCode.USAGE_ERROR, exit_code=2)
    recovery_options = (
        getattr(args, "review_ref", None),
        getattr(args, "expected_review_sha256", None),
        getattr(args, "expected_prior_gate_ref", None),
        getattr(args, "expected_prior_gate_sha256", None),
        getattr(args, "no_prior_gate", False),
    )
    if any(value not in {None, False} for value in recovery_options):
        raise CwError(
            "Review recovery options require 'cw plan rebaseline recover'",
            ErrorCode.USAGE_ERROR,
            exit_code=2,
        )
    amend_options = (
        getattr(args, "file", None),
        getattr(args, "expected_workflow_sha256", None),
        getattr(args, "expected_state_sha256", None),
        getattr(args, "phase", None),
        getattr(args, "add_artifact", None),
        getattr(args, "add_review_path", None),
        getattr(args, "justification", None),
        getattr(args, "propose", False),
        getattr(args, "proposal_id", None),
        getattr(args, "proposal_sha256", None),
        getattr(args, "dry_run", False),
        getattr(args, "yes", False),
        getattr(args, "non_interactive", False),
    )
    if args.action != "rebaseline" and (
        getattr(args, "proposal", None)
        or getattr(args, "operation_id", None)
        or (getattr(args, "authorize", False) and args.action != "amend")
    ):
        raise CwError(
            "Rebaseline options require 'cw plan rebaseline'",
            ErrorCode.USAGE_ERROR,
            exit_code=2,
        )
    approval_hash = getattr(args, "expected_workflow_sha256", None)
    disallowed_amend_options = (
        (*amend_options[:1], *amend_options[2:11])
        if args.action == "approve"
        else amend_options
    )
    if args.action not in {"amend", "import"} and any(
        value not in {None, False}
        for value in disallowed_amend_options
    ):
        raise CwError(
            "Amendment options require 'cw plan amend'",
            ErrorCode.USAGE_ERROR,
            exit_code=2,
        )
    if args.action not in {"amend", "import", "approve"} and approval_hash:
        raise CwError(
            "--expected-workflow-sha256 requires plan amend or the explicit bounded-review plan approval flow",
            ErrorCode.USAGE_ERROR,
            exit_code=2,
        )
    if args.action not in {"amend", "rebaseline"} and any(
        value not in {None, False}
        for value in (getattr(args, "reason", None), getattr(args, "apply", None))
    ):
        raise CwError(
            "Reason and apply options require plan amend or plan rebaseline",
            ErrorCode.USAGE_ERROR,
            exit_code=2,
        )
    if args.action == "amend":
        if args.proposal or args.operation_id or args.goal:
            raise CwError(
                "Plan amend received options for another plan action",
                ErrorCode.USAGE_ERROR,
                exit_code=2,
            )
        review_additions = getattr(args, "add_review_path", None) or []
        future_review_additions = getattr(args, "cover_future_artifact", None) or []
        justifications_raw = getattr(args, "justification", None) or []
        proposal_id = getattr(args, "proposal_id", None)
        proposal_sha = getattr(args, "proposal_sha256", None)
        propose = bool(getattr(args, "propose", False))
        authorize = bool(getattr(args, "authorize", False))
        active_mode = bool(
            args.phase or args.add_artifact or review_additions or future_review_additions or justifications_raw
            or args.expected_state_sha256 or args.reason or args.dry_run or args.apply is True
            or args.yes or args.non_interactive or propose or proposal_id or proposal_sha or authorize
        )
        file_mode = bool(args.file)
        if file_mode and active_mode:
            raise CwError(
                "Plan amend --file and active artifact options are mutually exclusive",
                ErrorCode.USAGE_ERROR,
                exit_code=2,
            )
        if file_mode:
            if not args.expected_workflow_sha256:
                raise CwError(
                    "Plan amend --file requires --expected-workflow-sha256",
                    ErrorCode.USAGE_ERROR,
                    exit_code=2,
                )
            with operation_lock(root, "plan-amend"):
                payload = amend_plan(root, args.file, args.expected_workflow_sha256)
        elif proposal_id:
            if (
                isinstance(args.apply, str) or args.file or propose or args.phase
                or args.add_artifact or review_additions or future_review_additions or justifications_raw or args.reason
                or args.expected_workflow_sha256 or args.expected_state_sha256 or args.dry_run
            ):
                raise CwError("Proposal inspection or apply cannot be combined with proposal creation options", ErrorCode.USAGE_ERROR, exit_code=2)
            if args.apply is True:
                if not proposal_sha or not authorize:
                    raise CwError(
                        "Applying an active review-scope proposal requires --proposal-sha256 and explicit --authorize",
                        ErrorCode.AUTHORIZATION_REQUIRED,
                        exit_code=3,
                    )
                if args.non_interactive:
                    if not args.yes:
                        raise CwError("Non-interactive apply requires --yes and --authorize", ErrorCode.AUTHORIZATION_REQUIRED, exit_code=3)
                else:
                    expected = show_active_review_scope_proposal(root, proposal_id)
                    if expected["status"] != "PENDING" or expected["proposal_sha256"] != proposal_sha:
                        raise CwError("Proposal is stale or its exact SHA-256 does not match", ErrorCode.OPERATION_CONFLICT, exit_code=4)
                    try:
                        confirmation = input(f"Type the exact proposal SHA-256 to authorize application ({proposal_sha}): ").strip()
                    except (EOFError, OSError) as exc:
                        raise CwError("Interactive authorization is unavailable", ErrorCode.AUTHORIZATION_REQUIRED, exit_code=3) from exc
                    if confirmation != proposal_sha:
                        raise CwError("Active amendment was not authorized", ErrorCode.AUTHORIZATION_REQUIRED, exit_code=3)
                proposal_view = show_active_review_scope_proposal(root, proposal_id)
                if proposal_view["status"] != "PENDING" or proposal_view["proposal_sha256"] != proposal_sha:
                    raise CwError("Proposal became stale before authorization", ErrorCode.OPERATION_CONFLICT, exit_code=4)
                actor = Actor("local-operator", ActorOrigin.HUMAN_CLI, explicit_user_intent=True)
                grant = issue_user_authorization(
                    action=ACTIVE_AMENDMENT_AUTHORIZATION,
                    resource_id=proposal_view["proposal_sha256"],
                    operation_id=proposal_id,
                    actor=actor,
                )
                payload = apply_active_review_scope_amendment(
                    root, proposal_id, proposal_sha,
                    OperationContext(proposal_id, actor, ACTIVE_AMENDMENT_AUTHORIZATION, grant),
                )
            else:
                if proposal_sha or authorize or args.yes or args.non_interactive:
                    raise CwError("Proposal inspection does not accept authorization options", ErrorCode.USAGE_ERROR, exit_code=2)
                payload = show_active_review_scope_proposal(root, proposal_id)
        elif propose or review_additions or future_review_additions or justifications_raw:
            if args.file or args.apply or args.yes or args.non_interactive or authorize or proposal_sha:
                raise CwError("Proposal creation cannot include apply or authorization options", ErrorCode.USAGE_ERROR, exit_code=2)
            if not args.phase or not args.expected_workflow_sha256 or not args.expected_state_sha256 or not args.reason:
                raise CwError("Active review-scope proposal requires phase, both CAS hashes, and reason", ErrorCode.USAGE_ERROR, exit_code=2)
            if bool(args.dry_run) == propose:
                raise CwError("Choose exactly one of --dry-run or --propose", ErrorCode.USAGE_ERROR, exit_code=2)
            justifications: dict[str, str] = {}
            for item in justifications_raw:
                path, separator, justification = item.partition("=")
                if not separator or not path or path in justifications:
                    raise CwError("Each --justification must be a unique PATH=REASON value", ErrorCode.USAGE_ERROR, exit_code=2)
                justifications[path] = justification
            if args.dry_run:
                payload = prepare_active_review_scope_amendment(
                    root, args.phase, args.add_artifact or [], review_additions, justifications,
                    args.expected_workflow_sha256, args.expected_state_sha256, args.reason,
                    future_artifact_review_paths=[tuple(item) for item in future_review_additions],
                )
                payload["dry_run"] = True
                payload["persisted"] = False
            else:
                payload = create_active_review_scope_proposal(
                    root, args.phase, args.add_artifact or [], review_additions, justifications,
                    args.expected_workflow_sha256, args.expected_state_sha256, args.reason,
                    future_artifact_review_paths=[tuple(item) for item in future_review_additions],
                )
        else:
            if isinstance(args.apply, str):
                raise CwError("Active plan amend --apply does not accept a value", ErrorCode.USAGE_ERROR, exit_code=2)
            required = (
                args.phase, args.add_artifact, args.expected_workflow_sha256,
                args.expected_state_sha256, args.reason,
            )
            if not all(required) or bool(args.dry_run) == bool(args.apply is True):
                raise CwError(
                    "Active plan amend requires phase, artifacts, both hashes, reason, and exactly one of --dry-run or --apply",
                    ErrorCode.USAGE_ERROR,
                    exit_code=2,
                )
            if args.dry_run:
                payload = prepare_active_artifact_amendment(
                    root, args.phase, args.add_artifact,
                    args.expected_workflow_sha256, args.expected_state_sha256, args.reason,
                )
            else:
                if args.non_interactive and not args.yes:
                    raise CwError(
                        "Non-interactive amendment requires --yes",
                        ErrorCode.AUTHORIZATION_REQUIRED,
                        exit_code=3,
                    )
                if not args.yes and input("\nApply this exact artifact-only plan amendment? [y/N] ").strip().lower() not in {"y", "yes"}:
                    raise CwError("Plan amendment was not confirmed", ErrorCode.AUTHORIZATION_REQUIRED, exit_code=3)
                payload = apply_active_artifact_amendment(
                    root, args.phase, args.add_artifact,
                    args.expected_workflow_sha256, args.expected_state_sha256, args.reason,
                )
        if args.json:
            emit_json(payload)
        elif payload.get("amended") is True and payload.get("operation") != "ADD_PHASE_REVIEW_SCOPE":
            console.header("Plan amendment" if payload.get("dry_run") else "Plan amended")
            console.item("✓", "Validated without writes" if payload.get("dry_run") else "Plan changed safely")
            console.field("State", payload["status"])
            if "phase_count" in payload:
                console.field("Phases", payload["phase_count"])
            if "phase" in payload:
                console.field("Phase", payload["phase"])
                console.field("Added artifacts", ", ".join(payload["added_artifacts"]))
                console.field("Semantic removals", len(payload["removed_artifacts"]))
                console.field("Other semantic changes", len(payload["other_changes"]))
            if payload.get("backup"):
                console.field("Backup", payload["backup"])
            console.field("Previous workflow", payload.get("previous_workflow_sha256", payload.get("expected_workflow_sha256")))
            console.field("Current workflow", payload["workflow_sha256"])
            if payload.get("previous_state_sha256") or payload.get("expected_state_sha256"):
                console.field("Expected state", payload.get("previous_state_sha256", payload.get("expected_state_sha256")))
            console.field("Completion Contract", "preserved")
            console.field("Approval required", "YES")
            if not payload.get("dry_run"):
                console.run("cw plan approve")
        else:
            console.header("Plan amendment")
            console.field("Status", payload.get("status", "APPLIED"))
            console.field("Project", payload.get("project", ""))
            console.field("Phase", payload.get("phase", ""))
            console.field("Proposal", payload.get("proposal_id", ""))
            console.field("Proposal SHA-256", payload.get("proposal_sha256", ""))
            console.field("Added artifacts", ", ".join(payload.get("added_artifacts", [])))
            console.field("Added review paths", ", ".join(payload.get("added_review_paths", [])))
            for item in payload.get("future_artifact_review_paths", []):
                console.field("Future phase coverage", f"{item['phase_id']}: {item['path']}")
            if payload.get("backup"):
                console.field("Backup", payload["backup"])
            if payload.get("completion_contract_preserved"):
                console.field("Completion Contract", "preserved")
            if payload.get("approval_required"):
                console.field("Human approval required", "YES")
            if payload.get("next_action"):
                console.wrapped(payload["next_action"], 2)
        return 0
    project, state, workflow = context(root)
    if args.action == "show":
        return _show_plan(args, console, root, state, workflow)
    if args.action == "approve":
        return _approve_plan(args, console, root)
    if args.action == "rebaseline":
        actor = Actor("local-operator", ActorOrigin.HUMAN_CLI, explicit_user_intent=True)
        if args.apply:
            if args.apply is True:
                raise CwError("Rebaseline --apply requires a proposal ID", ErrorCode.USAGE_ERROR, exit_code=2)
            if args.goal or args.proposal or args.reason:
                raise CwError(
                    "Rebaseline apply accepts only --apply, --authorize, and --operation-id",
                    ErrorCode.USAGE_ERROR,
                    exit_code=2,
                )
            if not args.authorize:
                raise CwError(
                    "Plan rebaseline requires explicit --authorize",
                    ErrorCode.AUTHORIZATION_REQUIRED,
                    "Inspect the proposal, then repeat with --authorize.",
                    exit_code=3,
                )
            proposal = load_proposal(root, args.apply)
            operation_id = args.operation_id or uuid.uuid4().hex
            grant = issue_user_authorization(
                action="plan.rebaseline",
                resource_id=authorization_resource(proposal),
                operation_id=operation_id,
                actor=actor,
            )
            with operation_lock(root, "plan-rebaseline"):
                payload = apply_rebaseline(
                    root, workflow, state, args.apply,
                    OperationContext(operation_id, actor, "plan.rebaseline", grant),
                )
        else:
            if args.authorize or args.operation_id:
                raise CwError(
                    "Rebaseline preview cannot authorize or select an operation ID",
                    ErrorCode.USAGE_ERROR,
                    exit_code=2,
                )
            if not args.reason or not args.reason.strip():
                raise CwError("Plan rebaseline requires --reason", ErrorCode.USAGE_ERROR, exit_code=2)
            if bool(args.goal) == bool(args.proposal):
                raise CwError(
                    "Plan rebaseline preview requires exactly one of --goal or --proposal",
                    ErrorCode.USAGE_ERROR,
                    exit_code=2,
                )
            if args.proposal:
                proposal_file = safe_project_path(root, args.proposal, must_exist=True)
                if not proposal_file.is_file() or proposal_file.is_symlink():
                    raise CwError("Rebaseline proposal path is unsafe", ErrorCode.USAGE_ERROR, exit_code=2)
                proposed_document = _read_document(proposal_file)
            else:
                planner = Planner(
                    workflow.human_gate_categories,
                    backend=CodexAdapter(),
                    timeout=workflow.review_timeout,
                )
                proposed_document = planner.propose_plan(root, project.project_id, args.goal)
            with operation_lock(root, "plan-rebaseline-proposal"):
                payload = create_rebaseline_proposal(
                    root, workflow, state, proposed_document,
                    reason=args.reason, actor_id=actor.actor_id,
                    actor_origin=actor.origin.value,
                )
            payload = {
                "status": "PROPOSED",
                "proposal_id": payload["proposal_id"],
                "proposal_sha256": payload["proposal_sha256"],
                "old_plan_revision_id": payload["old_plan_revision_id"],
                "new_plan_revision_id": payload["new_plan_revision_id"],
                "phase": payload["phase"],
                "reason": payload["reason"],
                "authorization_required": True,
                "apply_command": f"cw plan rebaseline --apply {payload['proposal_id']} --authorize",
            }
        if args.json:
            emit_json(payload)
        else:
            console.header("Plan rebaseline")
            console.field("Status", payload["status"])
            console.field("Proposal", payload.get("proposal_id", args.apply))
            console.field("Old revision", payload.get("old_plan_revision_id"))
            console.field("New revision", payload.get("new_plan_revision_id"))
            if payload.get("authorization_required"):
                console.wrapped("Human authorization is required for this exact proposal hash.", 2)
                console.action(payload["apply_command"], "Authorize and activate the corrected plan")
        return 0
    with operation_lock(root, "plan"):
        if args.action == "rebuild":
            state = load_state(root)
            if (
                state.get("active_plan_revision") is not None
                or state.get("active_plan_revision_sha256") is not None
                or state.get("status") == WorkflowState.REVISION_REQUIRED.value
                or any((root / ".cw/reviews").glob("*.json"))
            ):
                raise CwError(
                    "Workflows with recorded revisions or reviews must use an auditable plan amendment or rebaseline",
                    ErrorCode.PLAN_REBASELINE_REQUIRED,
                    'Run: cw plan rebaseline --goal "..." --reason "..."',
                )
            backup_metadata(root)
            state = initial_state(project.project_id)
            save_state(root, state)
        current = WorkflowState(state["status"])
        if current is WorkflowState.PLANNING:
            pass
        elif current not in {WorkflowState.UNINITIALIZED, WorkflowState.INITIALIZED}:
            if current is WorkflowState.PLAN_PROPOSED:
                transition(root, state, WorkflowState.PLANNING)
            else:
                raise CwError(
                    "Existing workflow must be rebuilt explicitly",
                    ErrorCode.INVALID_STATE,
                    'Run: cw plan rebuild --goal "..."',
                )
        else:
            transition(root, state, WorkflowState.PLANNING)
        state["pending_goal"] = args.goal
        save_state(root, state)
        planner = Planner(
            workflow.human_gate_categories,
            backend=CodexAdapter(),
            timeout=workflow.review_timeout,
        )
        try:
            payload = planner.propose_plan(root, project.project_id, args.goal)
        except KeyboardInterrupt:
            interrupted = CwError(
                "Planning was interrupted before a plan was persisted",
                ErrorCode.PLANNER_TRANSPORT_ERROR,
                "Run: cw retry",
                details=(
                    "stage=planner_process provider=codex mode=stdin "
                    "retry_safe=true interrupted=true"
                ),
            )
            state["last_error"] = state_error(interrupted)
            mark_infrastructure_error(state, interrupted, operation="planning", phase=None)
            state.setdefault("history", []).append({
                "timestamp": utc_now(), "phase": None,
                "action": "planning_failed", "operation": "planning",
                "error_code": interrupted.code.value,
            })
            transition(root, state, WorkflowState.ERROR, force_error=True)
            raise
        except CwError as exc:
            if exc.code in {
                ErrorCode.CODEX_NOT_FOUND,
                ErrorCode.PLAN_TIMEOUT,
                ErrorCode.PLANNER_NETWORK_ERROR,
                ErrorCode.PLANNER_TRANSPORT_ERROR,
                ErrorCode.PLANNER_PROCESS_ERROR,
            }:
                state["last_error"] = state_error(exc)
                mark_infrastructure_error(
                    state, exc, operation="planning", phase=None,
                )
                state.setdefault("history", []).append({
                    "timestamp": utc_now(), "phase": None,
                    "action": "planning_failed", "operation": "planning",
                    "error_code": exc.code.value,
                })
                transition(root, state, WorkflowState.ERROR, force_error=True)
            else:
                state["pending_goal"] = None
                state["last_error"] = None
                state["infrastructure_error"] = None
                transition(root, state, WorkflowState.INITIALIZED)
            raise
        write_workflow(root / ".codex" / "workflow" / "phases.yaml", payload)
        workflow = load_workflow(root)
        bind_plan(root, state, workflow)
        transition(root, state, WorkflowState.PLAN_PROPOSED)
    output = {
        "status": "PROPOSED", "goal": workflow.goal, "phases": len(workflow.phases),
        "completion_target": workflow.completion_target.name if workflow.completion_target else None,
    }
    if args.json:
        emit_json(output)
    else:
        console.header("Plan")
        console.item("✓", "Plan proposed")
        console.field("Goal", workflow.goal)
        console.field("Phases", len(workflow.phases))
        if workflow.completion_target is not None:
            console.field("Completion target", workflow.completion_target.name)
        console.run("cw plan show\n    cw plan approve")
        if args.verbose and planner.last_stderr.strip():
            console.line()
            console.section("Planner diagnostics")
            diagnostic = planner.last_stderr.strip()
            if len(diagnostic) > 3000:
                diagnostic = "… diagnostic truncated …\n" + diagnostic[-3000:]
            for line in diagnostic.splitlines():
                console.wrapped(line, 2)
    return 0


def command_repair(
    args: argparse.Namespace,
    console: Console,
    *,
    root_resolver: RootResolver,
    context: ContextLoader,
) -> int:
    root = root_resolver()
    if getattr(args, "reconcile_protected_metadata", False):
        if args.dispose_session or args.reopen:
            raise CwError("Protected metadata reconciliation cannot be combined with session disposition or phase reopen", ErrorCode.USAGE_ERROR, exit_code=2)
        modes = [
            bool(getattr(args, "dry_run", False)), bool(getattr(args, "propose", False)),
            bool(getattr(args, "proposal_id", None)), bool(getattr(args, "recover", False)),
        ]
        if sum(modes) != 1:
            raise CwError(
                "Protected metadata reconciliation requires exactly one of --dry-run, --propose, --proposal-id, or --recover",
                ErrorCode.USAGE_ERROR,
                exit_code=2,
            )
        if args.recover:
            if any((args.reason, args.proposal_sha256, args.apply, args.authorize, args.yes, args.non_interactive)):
                raise CwError("Protected metadata recovery accepts no proposal or authorization options", ErrorCode.USAGE_ERROR, exit_code=2)
            recovered = recover_protected_metadata_reconciliation(root)
            payload = {"status": "NOOP" if recovered is None else "RECOVERED", "recovery": recovered}
        elif args.dry_run or args.propose:
            if args.proposal_id or args.proposal_sha256 or args.apply or args.authorize or args.yes or args.non_interactive:
                raise CwError("Protected metadata proposal creation cannot include inspection or authorization options", ErrorCode.USAGE_ERROR, exit_code=2)
            if not args.reason:
                raise CwError("Protected metadata reconciliation requires --reason", ErrorCode.USAGE_ERROR, exit_code=2)
            payload = (
                prepare_protected_metadata_reconciliation(root, args.reason)
                if args.dry_run else
                create_protected_metadata_reconciliation_proposal(root, args.reason)
            )
        else:
            if args.reason:
                raise CwError("Protected metadata proposal inspection cannot include --reason", ErrorCode.USAGE_ERROR, exit_code=2)
            if args.apply:
                if not args.authorize or not args.proposal_sha256:
                    raise CwError("Protected metadata apply requires the exact --proposal-sha256 and --authorize", ErrorCode.AUTHORIZATION_REQUIRED, exit_code=3)
                view = show_protected_metadata_reconciliation_proposal(root, args.proposal_id)
                if view["status"] != "PENDING" or view["proposal_sha256"] != args.proposal_sha256:
                    raise CwError("Protected metadata proposal is stale or its exact SHA-256 does not match", ErrorCode.OPERATION_CONFLICT, exit_code=4)
                if args.non_interactive:
                    if not args.yes:
                        raise CwError("Non-interactive protected metadata apply requires --yes and --authorize", ErrorCode.AUTHORIZATION_REQUIRED, exit_code=3)
                else:
                    if not sys.stdin.isatty():
                        raise CwError("Interactive authorization is unavailable; rerun with explicit --non-interactive --yes", ErrorCode.AUTHORIZATION_REQUIRED, exit_code=3)
                    confirmation = input(f"Type the exact protected metadata proposal SHA-256 to authorize reconciliation ({args.proposal_sha256}): ").strip()
                    if confirmation != args.proposal_sha256:
                        raise CwError("Protected metadata reconciliation was not authorized", ErrorCode.AUTHORIZATION_REQUIRED, exit_code=3)
                view = show_protected_metadata_reconciliation_proposal(root, args.proposal_id)
                if view["status"] != "PENDING" or view["proposal_sha256"] != args.proposal_sha256:
                    raise CwError("Protected metadata proposal changed before authorization", ErrorCode.OPERATION_CONFLICT, exit_code=4)
                actor = Actor("local-operator", ActorOrigin.HUMAN_CLI, explicit_user_intent=True)
                grant = issue_user_authorization(
                    action=PROTECTED_METADATA_AUTHORIZATION,
                    resource_id=args.proposal_sha256,
                    operation_id=args.proposal_id,
                    actor=actor,
                )
                payload = apply_protected_metadata_reconciliation(
                    root, args.proposal_id, args.proposal_sha256,
                    OperationContext(args.proposal_id, actor, PROTECTED_METADATA_AUTHORIZATION, grant),
                )
            else:
                if any((args.proposal_sha256, args.authorize, args.yes, args.non_interactive)):
                    raise CwError("Protected metadata inspection accepts no authorization options", ErrorCode.USAGE_ERROR, exit_code=2)
                payload = show_protected_metadata_reconciliation_proposal(root, args.proposal_id)
        if args.json:
            emit_json(payload)
        else:
            console.header("Protected metadata reconciliation")
            console.field("Status", payload.get("status", "UNKNOWN"))
            if payload.get("proposal_id"):
                console.field("Proposal", payload["proposal_id"])
            if payload.get("proposal_sha256"):
                console.field("Proposal SHA-256", payload["proposal_sha256"])
            if payload.get("receipt"):
                console.field("Receipt", payload["receipt"])
            if payload.get("backup"):
                console.field("Backup", payload["backup"])
            for reason in payload.get("stale_reasons", []):
                console.item("!", reason)
            console.wrapped(payload.get("next_action", "Inspect the exact protected metadata proposal and receipt."), 2)
        return 0
    if getattr(args, "dispose_session", False):
        if args.reopen:
            raise CwError("Session disposition cannot be combined with --reopen", ErrorCode.USAGE_ERROR, exit_code=2)
        modes = [
            bool(getattr(args, "dry_run", False)), bool(getattr(args, "propose", False)),
            bool(getattr(args, "proposal_id", None)), bool(getattr(args, "recover", False)),
        ]
        if sum(modes) != 1:
            raise CwError(
                "Session disposition requires exactly one of --dry-run, --propose, --proposal-id, or --recover",
                ErrorCode.USAGE_ERROR, exit_code=2,
            )
        if args.recover:
            forbidden = (
                args.proposal_sha256, args.apply, args.authorize, args.yes,
                args.non_interactive,
            )
            if any(forbidden):
                raise CwError("Session disposition recovery accepts no proposal or authorization options", ErrorCode.USAGE_ERROR, exit_code=2)
            recovered = recover_session_disposition_transaction(root)
            payload = {"status": "NOOP" if recovered is None else "RECOVERED", "recovery": recovered}
        elif args.dry_run:
            if any((args.proposal_sha256, args.apply, args.authorize, args.yes, args.non_interactive)):
                raise CwError("Session disposition preview accepts no authorization options", ErrorCode.USAGE_ERROR, exit_code=2)
            payload = prepare_session_disposition(root)
        elif args.propose:
            if any((args.proposal_sha256, args.apply, args.authorize, args.yes, args.non_interactive)):
                raise CwError("Session disposition proposal creation accepts no authorization options", ErrorCode.USAGE_ERROR, exit_code=2)
            payload = create_session_disposition_proposal(root)
        else:
            if args.apply:
                if not args.authorize or not args.proposal_sha256:
                    raise CwError("Session disposition apply requires the exact --proposal-sha256 and --authorize", ErrorCode.AUTHORIZATION_REQUIRED, exit_code=3)
                view = show_session_disposition_proposal(root, args.proposal_id)
                if view["status"] != "PENDING" or view["proposal_sha256"] != args.proposal_sha256:
                    raise CwError("Session disposition proposal is stale or its exact SHA-256 does not match", ErrorCode.OPERATION_CONFLICT, exit_code=4)
                if args.non_interactive:
                    if not args.yes:
                        raise CwError("Non-interactive session disposition requires --yes and --authorize", ErrorCode.AUTHORIZATION_REQUIRED, exit_code=3)
                else:
                    if not sys.stdin.isatty():
                        raise CwError("Interactive authorization is unavailable; rerun with explicit --non-interactive --yes", ErrorCode.AUTHORIZATION_REQUIRED, exit_code=3)
                    confirmation = input(
                        f"Type the exact session disposition proposal SHA-256 to authorize this disposition ({args.proposal_sha256}): "
                    ).strip()
                    if confirmation != args.proposal_sha256:
                        raise CwError("Session disposition was not authorized", ErrorCode.AUTHORIZATION_REQUIRED, exit_code=3)
                view = show_session_disposition_proposal(root, args.proposal_id)
                if view["status"] != "PENDING" or view["proposal_sha256"] != args.proposal_sha256:
                    raise CwError("Session disposition proposal changed before authorization", ErrorCode.OPERATION_CONFLICT, exit_code=4)
                actor = Actor("local-operator", ActorOrigin.HUMAN_CLI, explicit_user_intent=True)
                grant = issue_user_authorization(
                    action=SESSION_DISPOSITION_AUTHORIZATION,
                    resource_id=args.proposal_sha256,
                    operation_id=args.proposal_id,
                    actor=actor,
                )
                payload = apply_session_disposition(
                    root, args.proposal_id, args.proposal_sha256,
                    OperationContext(args.proposal_id, actor, SESSION_DISPOSITION_AUTHORIZATION, grant),
                )
            else:
                if any((args.proposal_sha256, args.authorize, args.yes, args.non_interactive)):
                    raise CwError("Session disposition inspection accepts no authorization options", ErrorCode.USAGE_ERROR, exit_code=2)
                payload = show_session_disposition_proposal(root, args.proposal_id)
        if args.json:
            emit_json(payload)
        else:
            console.header("Session disposition")
            console.field("Status", payload.get("status", "UNKNOWN"))
            if payload.get("proposal_id"):
                console.field("Proposal", payload["proposal_id"])
            if payload.get("proposal_sha256"):
                console.field("Proposal SHA-256", payload["proposal_sha256"])
            if payload.get("receipt"):
                console.field("Receipt", payload["receipt"])
            if payload.get("backup"):
                console.field("Backup", payload["backup"])
            for reason in payload.get("stale_reasons", []):
                console.item("!", reason)
            console.wrapped(payload.get("next_action", "Inspect the exact session disposition result."), 2)
        return 0
    if any((
        getattr(args, "dry_run", False), getattr(args, "propose", False),
        getattr(args, "reason", None),
        getattr(args, "proposal_id", None), getattr(args, "proposal_sha256", None),
        getattr(args, "apply", False), getattr(args, "authorize", False),
        getattr(args, "yes", False), getattr(args, "non_interactive", False),
        getattr(args, "recover", False),
    )):
        raise CwError("Session disposition options require --dispose-session", ErrorCode.USAGE_ERROR, exit_code=2)
    ensure_no_pending_session_disposition(root)
    reopened = None
    repair_report: dict[str, Any] = {}
    with operation_lock(root, "repair"):
        if args.reopen:
            _, state, workflow = context(root)
            before_state = copy.deepcopy(state)
            try:
                target = workflow.phase(args.reopen)
            except KeyError as exc:
                raise CwError(
                    f"Unknown phase: {args.reopen}", ErrorCode.USAGE_ERROR, exit_code=2,
                ) from exc
            backup = backup_metadata(root)
            affected = {target.id}
            changed = True
            while changed:
                changed = False
                for phase in workflow.phases:
                    if phase.id not in affected and any(dep in affected for dep in phase.depends_on):
                        affected.add(phase.id)
                        changed = True
            for phase_id in affected:
                gate_path(root, phase_id).unlink(missing_ok=True)
            state.update({
                "current_phase": target.id,
                "status": WorkflowState.IN_PROGRESS.value,
                "attempt": 0,
                "revision_attempt": 0,
                "last_review": None,
                "last_gate": None,
                "last_error": None,
                "infrastructure_error": None,
            })
            state.setdefault("history", []).append({
                "timestamp": utc_now(),
                "phase": target.id,
                "action": "reopened",
                "backup": backup.relative_to(root).as_posix(),
            })
            save_state(root, state)
            receipt = write_reopen_receipt(
                root, phase_id=target.id, before_state=before_state,
                after_state=state, backup=backup,
            )
            if receipt is not None:
                state["history"][-1]["receipt"] = receipt[0]
                state["history"][-1]["receipt_sha256"] = receipt[1]
                save_state(root, state)
            reopened = target.id
        else:
            backup = repair_metadata(root, report=repair_report)
    payload = {
        "repaired": reopened is None,
        "reopened": reopened,
        "backup": backup.relative_to(root).as_posix(),
        "legacy_completion_evidence": repair_report.get("legacy_completion_evidence", []),
    }
    if args.json:
        emit_json(payload)
    else:
        console.header("Repair")
        if reopened:
            console.item("✓", f"Phase reopened: {reopened}")
            console.field("Backup", payload["backup"])
        else:
            console.item("✓", "Backup created")
            for migration in repair_report.get("legacy_completion_evidence", []):
                console.item("✓", f"Archived {migration['source']}")
                console.field("Preserved", str(migration["preserved_at"]))
            verified = repair_report.get("gates_verified", [])
            if verified:
                console.item("✓", f"{len(verified)} approval gates verified")
            console.item("✓", "State reconciled" if repair_report.get("state_reconciled") else "State already consistent")
            reconstructed = int(repair_report.get("history_reconstructed", 0))
            if reconstructed:
                console.item("✓", f"History reconstructed · {reconstructed} event{'s' if reconstructed != 1 else ''}")
            else:
                console.item("✓", "History already complete")
            console.item("✓", "Integrity baseline refreshed")
            console.item("✓", "Existing approvals preserved")
            after = repair_report.get("state_after")
            if isinstance(after, dict) and after.get("status") == WorkflowState.COMPLETED.value:
                console.line()
                console.section("Workflow")
                console.item("✓", "COMPLETE")
                console.field(
                    "Approved",
                    f"{repair_report.get('approved_count', 0)} / {repair_report.get('phase_count', 0)} phases",
                )
            elif isinstance(after, dict) and after.get("current_phase"):
                console.line()
                console.section("Current")
                console.item("→", str(after["current_phase"]))
            if not repair_report.get("state_reconciled") and reconstructed == 0:
                console.line()
                console.wrapped("No repairs required.", 2)
            console.line()
            console.wrapped("No application code was changed.", 2)
            console.field("Backup", payload["backup"])
    return 0
