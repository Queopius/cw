from __future__ import annotations

import argparse
from collections.abc import Callable
from pathlib import Path
from typing import Any

from cw.core.errors import CwError, ErrorCode
from cw.core.preflight import evaluate_preflight
from cw.ui.console import Console, emit_json

RootResolver = Callable[[], Path]
ContextLoader = Callable[[Path], tuple[Any, dict[str, Any], Any]]


def command_preflight(
    args: argparse.Namespace,
    console: Console,
    *,
    root_resolver: RootResolver,
    context: ContextLoader,
) -> int:
    root = root_resolver()
    _, state, workflow = context(root)
    phase_id = args.phase if args.phase is not None else None
    if phase_id is None:
        phase_id = state.get("current_phase")
        if (
            args.operation == "start"
            and state.get("status") == "APPROVED"
            and phase_id is not None
        ):
            try:
                previous_index = workflow.index(str(phase_id))
            except (StopIteration, ValueError):
                previous_index = -1
            next_index = previous_index + 1
            phase_id = (
                workflow.phases[next_index].id
                if 0 <= next_index < len(workflow.phases)
                else None
            )
    if phase_id is not None:
        try:
            workflow.phase(str(phase_id))
        except KeyError as exc:
            raise CwError(
                "Preflight phase is not in the active plan",
                ErrorCode.INVALID_STATE,
                exit_code=3,
            ) from exc
    report = evaluate_preflight(
        root,
        workflow,
        operation=args.operation,
        phase_id=str(phase_id) if phase_id is not None else None,
    )
    if args.json:
        emit_json(report)
    else:
        console.header("Preflight")
        console.field("Operation", report["operation"])
        console.field("Phase", report["phase_id"] or "project scope")
        console.field("Result", report["status"])
        console.field("Operation allowed", str(report["operation_allowed"]).lower())
        for check in report["checks"]:
            marker = (
                "✓"
                if check["status"] == "PASS"
                else "!"
                if check["status"] in {"UNKNOWN", "NOT_APPLICABLE"}
                else "✕"
            )
            console.item(marker, f"{check['id']} · {check['status']}")
            if check.get("message"):
                console.wrapped(check["message"], 4)
            observed = check.get("observed", {})
            if observed.get("version"):
                console.field(
                    "Observed", f"{observed['tool']} {observed['version']}", 4
                )
        console.wrapped(
            "Preflight does not create readiness, evidence, approval, review, or gate.",
            2,
        )
    return 0 if report["operation_allowed"] else 3
