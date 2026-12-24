from __future__ import annotations

import argparse
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from cw.core.artifact_adoption import (
    ADOPTION_AUTHORIZATION,
    apply_candidate_adoption,
    create_candidate_adoption_proposal,
    diagnose_project_scope,
    prepare_candidate_adoption,
    recover_candidate_adoption_transaction,
    show_candidate_adoption_proposal,
)
from cw.core.authorization import (
    Actor,
    ActorOrigin,
    OperationContext,
    issue_user_authorization,
)
from cw.core.errors import CwError, ErrorCode
from cw.core.locking import operation_lock
from cw.core.protected_metadata_reconciliation import (
    RUNTIME_BINDING_AUTHORIZATION,
    RUNTIME_BINDING_ROLLBACK_AUTHORIZATION,
    apply_runtime_binding,
    create_runtime_binding_proposal,
    create_runtime_binding_rollback_proposal,
    prepare_runtime_binding,
    prepare_runtime_binding_rollback,
    show_runtime_binding_proposal,
)
from cw.ui.console import Console, emit_json

RootResolver = Callable[[], Path]
ContextLoader = Callable[[Path], tuple[Any, dict[str, Any], Any]]


def command_candidate(
    args: argparse.Namespace,
    console: Console,
    *,
    root_resolver: RootResolver,
    context: ContextLoader,
) -> int:
    root = root_resolver()
    content_reference_id = getattr(args, "content_reference_id", None)
    protected_metadata_reconciliation_id = getattr(args, "protected_metadata_reconciliation_id", None)
    rollback_receipt_id = getattr(args, "rollback_receipt_id", None)
    if args.action == "diagnose-scope":
        if (
            not args.phase or args.reason or rollback_receipt_id or args.proposal_id or args.proposal_sha256
            or args.dry_run or args.propose or args.apply or args.authorize or args.yes or args.non_interactive
        ):
            raise CwError("Scope diagnostics require only --phase and optional governed reference IDs", ErrorCode.USAGE_ERROR, exit_code=2)
        _, state, workflow = context(root)
        try:
            phase = workflow.phase(args.phase)
        except KeyError as exc:
            raise CwError("Scope diagnostic phase is not in the active plan", ErrorCode.INVALID_STATE) from exc
        payload = diagnose_project_scope(
            root, workflow, state, phase,
            content_reference_id=content_reference_id,
            protected_metadata_reconciliation_id=protected_metadata_reconciliation_id,
        )
        if args.json:
            emit_json(payload)
        else:
            console.header("Project scope diagnostic")
            console.field("Phase", payload["phase"])
            console.field("Discrepancies", str(payload["discrepancy_count"]))
            console.field("Authority effect", payload["authority_effect"])
            for item in payload["discrepancies"]:
                console.field(item["path"], f"{item['resource_type']} · {item['rejection_reason']}")
            console.wrapped("Diagnostic only; this output grants no scope, adoption, gate, or acceptance authority.", 2)
        return 0

    if args.action == "runtime-bind":
        if args.phase or content_reference_id or protected_metadata_reconciliation_id:
            raise CwError("Runtime binding does not accept candidate phase or content-reference options", ErrorCode.USAGE_ERROR, exit_code=2)
        if args.dry_run or args.propose:
            if (
                args.proposal_id or args.proposal_sha256 or args.apply or args.authorize
                or args.yes or args.non_interactive or bool(args.dry_run) == bool(args.propose) or not args.reason
            ):
                raise CwError("Runtime binding proposal requires --reason and exactly one of --dry-run or --propose", ErrorCode.USAGE_ERROR, exit_code=2)
            if rollback_receipt_id:
                payload = (
                    prepare_runtime_binding_rollback(root, rollback_receipt_id, args.reason)
                    if args.dry_run
                    else create_runtime_binding_rollback_proposal(root, rollback_receipt_id, args.reason)
                )
            else:
                payload = prepare_runtime_binding(root, args.reason) if args.dry_run else create_runtime_binding_proposal(root, args.reason)
        else:
            if not args.proposal_id or args.reason or rollback_receipt_id:
                raise CwError("Runtime binding inspection or application requires only --proposal-id", ErrorCode.USAGE_ERROR, exit_code=2)
            view = show_runtime_binding_proposal(root, args.proposal_id)
            if args.apply:
                if not args.authorize or not args.proposal_sha256:
                    raise CwError("Runtime binding apply requires the exact --proposal-sha256 and --authorize", ErrorCode.AUTHORIZATION_REQUIRED, exit_code=3)
                if view["status"] != "PENDING" or view["proposal_sha256"] != args.proposal_sha256:
                    raise CwError("Runtime binding proposal is stale or its exact SHA-256 does not match", ErrorCode.OPERATION_CONFLICT, exit_code=4)
                if args.non_interactive:
                    if not args.yes:
                        raise CwError("Non-interactive runtime binding requires --yes and --authorize", ErrorCode.AUTHORIZATION_REQUIRED, exit_code=3)
                else:
                    if not sys.stdin.isatty():
                        raise CwError("Interactive authorization is unavailable; rerun with explicit --non-interactive --yes", ErrorCode.AUTHORIZATION_REQUIRED, exit_code=3)
                    confirmation = input(f"Type the exact runtime binding SHA-256 to authorize this change ({args.proposal_sha256}): ").strip()
                    if confirmation != args.proposal_sha256:
                        raise CwError("Runtime binding was not authorized", ErrorCode.AUTHORIZATION_REQUIRED, exit_code=3)
                view = show_runtime_binding_proposal(root, args.proposal_id)
                if view["status"] != "PENDING" or view["proposal_sha256"] != args.proposal_sha256:
                    raise CwError("Runtime binding proposal changed before authorization", ErrorCode.OPERATION_CONFLICT, exit_code=4)
                action = (
                    RUNTIME_BINDING_ROLLBACK_AUTHORIZATION
                    if view["kind"] == "cw_runtime_binding_rollback_proposal"
                    else RUNTIME_BINDING_AUTHORIZATION
                )
                actor = Actor("local-operator", ActorOrigin.HUMAN_CLI, explicit_user_intent=True)
                grant = issue_user_authorization(
                    action=action,
                    resource_id=args.proposal_sha256,
                    operation_id=args.proposal_id,
                    actor=actor,
                )
                payload = apply_runtime_binding(
                    root, args.proposal_id, args.proposal_sha256,
                    OperationContext(args.proposal_id, actor, action, grant),
                )
            else:
                if args.proposal_sha256 or args.authorize or args.yes or args.non_interactive:
                    raise CwError("Runtime binding inspection does not accept authorization options", ErrorCode.USAGE_ERROR, exit_code=2)
                payload = view
        if args.json:
            emit_json(payload)
        else:
            console.header("Runtime binding")
            console.field("Status", payload["status"])
            console.field("Proposal", payload["proposal_id"])
            console.field("Proposal SHA-256", payload["proposal_sha256"])
            target_runtime = payload.get("target_runtime", {})
            if isinstance(target_runtime, dict) and isinstance(target_runtime.get("identity"), dict):
                target_runtime = target_runtime["identity"]
            console.field("Target runtime", target_runtime.get("runtime_root", target_runtime.get("status", "unknown")))
            console.field("Identity strength", target_runtime.get("filesystem_identity", "historical binding"))
            console.field("Authority effect", payload.get("authority_effect", "controller_binding_only"))
            for entry in payload.get("entries", []):
                console.field(entry["path"], f"{entry['before_sha256']} → {entry['after_sha256']}")
            console.wrapped(payload.get("next_action", "Inspect the durable receipt and controller identity."), 2)
        return 0

    if args.action == "recover":
        if any((args.phase, args.reason, content_reference_id, protected_metadata_reconciliation_id, rollback_receipt_id, args.proposal_id, args.proposal_sha256, args.dry_run, args.propose, args.apply, args.authorize, args.yes, args.non_interactive)):
            raise CwError("Candidate transaction recovery accepts no proposal or authorization options", ErrorCode.USAGE_ERROR, exit_code=2)
        with operation_lock(root, "candidate-adoption-recover"):
            result = recover_candidate_adoption_transaction(root)
        payload = {
            "status": "NOOP" if result is None else "RECOVERED",
            "recovery": result,
            "changed": bool(result),
            "next_action": "Inspect cw status --json and cw history after transaction recovery." if result else "No candidate adoption transaction is pending.",
        }
        if args.json:
            emit_json(payload)
        else:
            console.header("Candidate adoption recovery")
            console.field("Result", payload["status"])
            if result:
                console.field("Committed", str(result["committed"]).lower())
                console.field("Proposal", result["proposal_id"])
            console.wrapped(payload["next_action"], 2)
        return 0

    if args.dry_run or args.propose:
        if args.proposal_id or args.proposal_sha256 or args.apply or args.authorize or args.yes or args.non_interactive:
            raise CwError("Candidate proposal creation cannot include inspection or authorization options", ErrorCode.USAGE_ERROR, exit_code=2)
        if bool(args.dry_run) == bool(args.propose) or not args.phase or not args.reason:
            raise CwError("Candidate adoption requires --phase, --reason, and exactly one of --dry-run or --propose", ErrorCode.USAGE_ERROR, exit_code=2)
        _, state, workflow = context(root)
        try:
            phase = workflow.phase(args.phase)
        except KeyError as exc:
            raise CwError("Candidate adoption phase is not in the active plan", ErrorCode.INVALID_STATE) from exc
        if args.dry_run:
            payload = prepare_candidate_adoption(
                root, workflow, state, phase, args.reason,
                content_reference_id=content_reference_id,
                protected_metadata_reconciliation_id=protected_metadata_reconciliation_id,
            )
            payload.update({"status": "DRY_RUN", "persisted": False, "approval_required": True})
        else:
            payload = create_candidate_adoption_proposal(
                root, workflow, state, phase, args.reason,
                content_reference_id=content_reference_id,
                protected_metadata_reconciliation_id=protected_metadata_reconciliation_id,
            )
        if args.json:
            emit_json(payload)
        else:
            console.header("Candidate adoption proposal")
            console.field("Status", payload["status"])
            console.field("Project", payload["project_id"])
            console.field("Phase", payload["phase"])
            console.field("Compatibility", payload["compatibility"])
            console.field("Proposal", payload["proposal_id"])
            console.field("Proposal SHA-256", payload["proposal_sha256"])
            console.field("Inventory SHA-256", payload["inventory_sha256"])
            if content_reference_id:
                console.field("Content reference", content_reference_id)
            if payload.get("proposal_reference"):
                console.field("Proposal reference", payload["proposal_reference"])
            if payload["missing_artifacts"]:
                console.field("Missing artifacts", ", ".join(payload["missing_artifacts"]))
            console.wrapped(payload["next_action"], 2)
        return 0

    if not args.proposal_id:
        raise CwError("Candidate adoption requires --phase with --dry-run/--propose or --proposal-id", ErrorCode.USAGE_ERROR, exit_code=2)
    if args.phase or args.reason or args.propose or args.dry_run:
        raise CwError("Candidate proposal inspection or application cannot include proposal creation options", ErrorCode.USAGE_ERROR, exit_code=2)
    if content_reference_id or protected_metadata_reconciliation_id:
        raise CwError("Candidate references must be bound when proposing adoption", ErrorCode.USAGE_ERROR, exit_code=2)
    if args.apply:
        if not args.authorize or not args.proposal_sha256:
            raise CwError("Candidate adoption apply requires the exact --proposal-sha256 and --authorize", ErrorCode.AUTHORIZATION_REQUIRED, exit_code=3)
        view = show_candidate_adoption_proposal(root, args.proposal_id)
        if view["status"] != "PENDING" or view["proposal_sha256"] != args.proposal_sha256:
            raise CwError("Candidate proposal is stale or its exact SHA-256 does not match", ErrorCode.OPERATION_CONFLICT, exit_code=4)
        if args.non_interactive:
            if not args.yes:
                raise CwError("Non-interactive candidate apply requires --yes and --authorize", ErrorCode.AUTHORIZATION_REQUIRED, exit_code=3)
        else:
            if not sys.stdin.isatty():
                raise CwError("Interactive authorization is unavailable; rerun with explicit --non-interactive --yes", ErrorCode.AUTHORIZATION_REQUIRED, exit_code=3)
            confirmation = input(f"Type the exact candidate proposal SHA-256 to authorize adoption ({args.proposal_sha256}): ").strip()
            if confirmation != args.proposal_sha256:
                raise CwError("Candidate adoption was not authorized", ErrorCode.AUTHORIZATION_REQUIRED, exit_code=3)
        view = show_candidate_adoption_proposal(root, args.proposal_id)
        if view["status"] != "PENDING" or view["proposal_sha256"] != args.proposal_sha256:
            raise CwError("Candidate proposal changed before authorization", ErrorCode.OPERATION_CONFLICT, exit_code=4)
        actor = Actor("local-operator", ActorOrigin.HUMAN_CLI, explicit_user_intent=True)
        grant = issue_user_authorization(
            action=ADOPTION_AUTHORIZATION,
            resource_id=args.proposal_sha256,
            operation_id=args.proposal_id,
            actor=actor,
        )
        payload = apply_candidate_adoption(
            root,
            args.proposal_id,
            args.proposal_sha256,
            OperationContext(args.proposal_id, actor, ADOPTION_AUTHORIZATION, grant),
        )
        payload["status"] = "ADOPTED"
    else:
        if args.proposal_sha256 or args.authorize or args.yes or args.non_interactive:
            raise CwError("Proposal inspection does not accept authorization options", ErrorCode.USAGE_ERROR, exit_code=2)
        payload = show_candidate_adoption_proposal(root, args.proposal_id)
    if args.json:
        emit_json(payload)
    else:
        console.header("Candidate adoption")
        console.field("Status", payload["status"])
        console.field("Proposal", payload["proposal_id"])
        console.field("Proposal SHA-256", payload["proposal_sha256"])
        console.field("Candidate compatibility", payload.get("compatibility", "unknown"))
        if payload.get("stale_reasons"):
            console.field("Stale reasons", "; ".join(payload["stale_reasons"]))
        console.wrapped(payload.get("next_action", "Inspect the proposal and workflow status."), 2)
    return 0
