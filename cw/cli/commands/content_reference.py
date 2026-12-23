from __future__ import annotations

import argparse
import sys
from collections.abc import Callable
from pathlib import Path

from cw.core.authorization import (
    Actor,
    ActorOrigin,
    OperationContext,
    issue_user_authorization,
)
from cw.core.errors import CwError, ErrorCode
from cw.core.governed_content_references import (
    CONTENT_REFERENCE_AUTHORIZATION,
    apply_content_reference_proposal,
    create_content_reference_proposal,
    prepare_content_reference_proposal,
    recover_content_reference_transaction,
    show_content_reference_proposal,
    show_governed_content_reference,
)
from cw.ui.console import Console, emit_json

RootResolver = Callable[[], Path]


def command_content_reference(
    args: argparse.Namespace, console: Console, *, root_resolver: RootResolver,
) -> int:
    root = root_resolver()
    if args.action == "propose":
        if any((args.proposal_id, args.reference_id, args.proposal_sha256, args.apply, args.authorize, args.yes, args.non_interactive)):
            raise CwError("Content reference proposal creation accepts no inspection or authorization options", ErrorCode.USAGE_ERROR, exit_code=2)
        if not args.phase or not args.file or not args.reason:
            raise CwError("Content reference proposal requires --phase, --file, and --reason", ErrorCode.USAGE_ERROR, exit_code=2)
        payload = (
            prepare_content_reference_proposal(root, args.phase, Path(args.file), args.reason)
            if args.dry_run else
            create_content_reference_proposal(root, args.phase, Path(args.file), args.reason)
        )
        payload["status"] = "DRY_RUN" if args.dry_run else payload.get("status", "PENDING")
        payload["persisted"] = not args.dry_run
    elif args.action == "show":
        if any((args.phase, args.file, args.reason, args.apply, args.authorize, args.yes, args.non_interactive, args.dry_run)):
            raise CwError("Content reference inspection accepts only one reference identity", ErrorCode.USAGE_ERROR, exit_code=2)
        if bool(args.proposal_id) == bool(args.reference_id):
            raise CwError("Content reference inspection requires exactly one --proposal-id or --reference-id", ErrorCode.USAGE_ERROR, exit_code=2)
        payload = (
            show_content_reference_proposal(root, args.proposal_id)
            if args.proposal_id else show_governed_content_reference(root, args.reference_id)
        )
    elif args.action == "recover":
        if any((args.phase, args.file, args.reason, args.proposal_id, args.reference_id, args.proposal_sha256, args.apply, args.authorize, args.yes, args.non_interactive, args.dry_run)):
            raise CwError("Content reference recovery accepts no proposal or authorization options", ErrorCode.USAGE_ERROR, exit_code=2)
        recovered = recover_content_reference_transaction(root)
        payload = {
            "status": "NOOP" if recovered is None else "RECOVERED",
            "recovery": recovered,
            "authority_effect": "none",
            "next_action": "Inspect the authorized content reference and current workflow context." if recovered else "No content reference transaction is pending.",
        }
    else:
        if any((args.phase, args.file, args.reason, args.reference_id, args.dry_run)):
            raise CwError("Content reference apply accepts only proposal authorization options", ErrorCode.USAGE_ERROR, exit_code=2)
        if not args.proposal_id or not args.proposal_sha256 or not args.apply or not args.authorize:
            raise CwError("Content reference apply requires --proposal-id, exact --proposal-sha256, --apply, and --authorize", ErrorCode.AUTHORIZATION_REQUIRED, exit_code=3)
        view = show_content_reference_proposal(root, args.proposal_id)
        if view["status"] != "PENDING" or view["proposal_sha256"] != args.proposal_sha256:
            raise CwError("Content reference proposal is stale or its exact SHA-256 does not match", ErrorCode.OPERATION_CONFLICT, exit_code=4)
        if args.non_interactive:
            if not args.yes:
                raise CwError("Non-interactive content reference apply requires --yes and --authorize", ErrorCode.AUTHORIZATION_REQUIRED, exit_code=3)
        else:
            if not sys.stdin.isatty():
                raise CwError("Interactive authorization is unavailable; rerun with explicit --non-interactive --yes", ErrorCode.AUTHORIZATION_REQUIRED, exit_code=3)
            confirmation = input(f"Type the exact content reference proposal SHA-256 to authorize ({args.proposal_sha256}): ").strip()
            if confirmation != args.proposal_sha256:
                raise CwError("Content reference authorization was not confirmed", ErrorCode.AUTHORIZATION_REQUIRED, exit_code=3)
        view = show_content_reference_proposal(root, args.proposal_id)
        if view["status"] != "PENDING" or view["proposal_sha256"] != args.proposal_sha256:
            raise CwError("Content reference proposal changed before authorization", ErrorCode.OPERATION_CONFLICT, exit_code=4)
        actor = Actor("local-operator", ActorOrigin.HUMAN_CLI, explicit_user_intent=True)
        grant = issue_user_authorization(
            action=CONTENT_REFERENCE_AUTHORIZATION,
            resource_id=args.proposal_sha256,
            operation_id=args.proposal_id,
            actor=actor,
        )
        payload = apply_content_reference_proposal(
            root, args.proposal_id, args.proposal_sha256,
            OperationContext(args.proposal_id, actor, CONTENT_REFERENCE_AUTHORIZATION, grant),
        )

    if args.json:
        emit_json(payload)
    else:
        console.header("Governed content reference")
        console.field("Status", payload.get("status", "UNKNOWN"))
        console.field("Proposal", payload.get("proposal_id", "not applicable"))
        console.field("Reference", payload.get("reference_id", "not applied"))
        if payload.get("proposal_sha256"):
            console.field("Proposal SHA-256", payload["proposal_sha256"])
        if payload.get("reference_sha256"):
            console.field("Reference SHA-256", payload["reference_sha256"])
        if payload.get("stale_reasons"):
            console.wrapped("Stale: " + "; ".join(payload["stale_reasons"]), 2)
        console.wrapped(payload.get("next_action", "Reference authorization does not approve code or a workflow phase."), 2)
    return 0
