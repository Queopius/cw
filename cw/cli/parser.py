from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

from cw import __version__


def _common(parser: argparse.ArgumentParser, *, suppress_defaults: bool = False) -> None:
    default = argparse.SUPPRESS if suppress_defaults else False
    parser.add_argument("--json", action="store_true", default=default, help="Emit stable JSON")
    parser.add_argument(
        "--output", choices=("human", "json", "jsonl"), default=argparse.SUPPRESS if suppress_defaults else None,
        help="Select human, JSON, or JSONL output",
    )
    parser.add_argument(
        "--llm", action="store_true", default=default,
        help="Emit compact, bounded cw.output.v1 JSON for an LLM",
    )
    parser.add_argument(
        "--fields", "-f", default=argparse.SUPPRESS if suppress_defaults else None,
        help="Comma-separated allowlisted data fields for supported read commands",
    )
    parser.add_argument(
        "--limit", type=int, default=argparse.SUPPRESS if suppress_defaults else None,
        help="Limit supported list results",
    )
    parser.add_argument(
        "--cursor", default=argparse.SUPPRESS if suppress_defaults else None,
        help="Continue a supported list from an opaque cursor",
    )
    parser.add_argument(
        "--all", action="store_true", default=default,
        help="Return all items where an unbounded read is explicitly safe",
    )
    parser.add_argument(
        "--debug", action="store_true", default=default,
        help="Write expanded redacted diagnostics to stderr",
    )
    parser.add_argument(
        "--expand", action="store_true", default=default,
        help="Return the complete canonical data projection in machine modes",
    )
    parser.add_argument("--verbose", action="store_true", default=default, help="Show diagnostic detail")
    parser.add_argument("--quiet", action="store_true", default=default, help="Suppress normal text output")
    parser.add_argument("--no-color", action="store_true", default=default, help="Disable ANSI color")


def build_parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="cw", add_help=False)
    _common(root)
    root.add_argument("--version", action="version", version=f"CW {__version__}")
    subcommands = root.add_subparsers(dest="command")
    for name in (
        "init", "start", "status", "validate", "version", "help", "changelog", "explain",
        "capabilities",
    ):
        command = subcommands.add_parser(name, add_help=True)
        _common(command, suppress_defaults=True)
    retry = subcommands.add_parser("retry", add_help=True)
    _common(retry, suppress_defaults=True)
    retry.add_argument("action", nargs="?", choices=("reconcile",))
    retry.add_argument("--retry-id", help="Exact retry identity to reconcile")
    retry.add_argument("--reason", help="Auditable reason for retry reconciliation")
    retry.add_argument("--expected-state-sha256", help="Exact state CAS from the reconciliation preview")
    retry.add_argument("--expected-workflow-sha256", help="Exact workflow CAS from the reconciliation preview")
    retry.add_argument("--proposal-sha256", help="Exact reconciliation proposal SHA-256")
    retry.add_argument("--dry-run", action="store_true", help="Inspect retry reconciliation without writes")
    retry.add_argument("--apply", action="store_true", help="Apply the exact retry reconciliation")
    retry.add_argument("--authorize", action="store_true", help="Explicitly authorize this exact reconciliation")
    plan = subcommands.add_parser(
        "plan",
        add_help=True,
        description=(
            "Propose, inspect, amend, approve, rebuild, or rebaseline a plan. "
            "Amend can replace a PLAN_PROPOSED document or propose a governed addition to an active phase's review scope; "
            "it never approves execution."
        ),
        epilog=(
            "Amend example: cw plan amend --file corrected-phases.yaml "
            "--expected-workflow-sha256 sha256:<current-hash>. "
            "Scope example: cw plan amend --phase 01-example --add-artifact docs/example.md "
            "--add-review-path docs/example.md --justification docs/example.md='Why it is in scope' --propose "
            "--expected-workflow-sha256 sha256:<hash> --expected-state-sha256 sha256:<hash> "
            "--reason 'Expand the active review scope'. Inspect with --proposal-id <id>; apply requires "
            "--proposal-sha256 <hash> --apply --authorize and a human confirmation."
        ),
    )
    _common(plan, suppress_defaults=True)
    plan.add_argument("action", nargs="?", choices=("show", "approve", "rebuild", "rebaseline", "amend", "import"))
    plan.add_argument(
        "rebaseline_action", nargs="?", choices=("recover",),
        help="Recover an explicitly selected REVISE review after a proven repair --reopen",
    )
    plan.add_argument("--goal")
    plan.add_argument(
        "--file",
        help="Repository-relative workflow document for plan import or amend",
    )
    plan.add_argument(
        "--expected-workflow-sha256",
        help="CAS for plan amend, or exact plan identity for bounded-review approval",
    )
    plan.add_argument("--expected-state-sha256", help="Required state CAS for active plan amend")
    plan.add_argument("--expected-prior-gate-ref", help="Externally authorized canonical prior gate reference for recovery")
    plan.add_argument("--expected-prior-gate-sha256", help="Externally authorized SHA-256 of the prior gate")
    plan.add_argument("--no-prior-gate", action="store_true", help="Explicitly authorize that no prior gate exists")
    plan.add_argument("--review-ref", help="Canonical .cw/reviews reference for rebaseline recovery")
    plan.add_argument("--expected-review-sha256", help="Required SHA-256 of the selected REVISE review")
    plan.add_argument("--phase", help="Current phase for an artifact-only active amendment")
    plan.add_argument("--add-artifact", action="append", help="Existing artifact to add; repeatable")
    plan.add_argument("--add-review-path", action="append", help="Existing exact file to add to the current phase review scope; repeatable")
    plan.add_argument(
        "--cover-future-artifact", action="append", nargs=3,
        metavar=("PHASE", "PATH", "JUSTIFICATION"),
        help=(
            "Add an exact artifact owned by the target phase or its transitive prerequisite "
            "to the active or a later phase's review scope; ownership and write scope do not change"
        ),
    )
    plan.add_argument("--justification", action="append", metavar="PATH=REASON", help="Per-path reason for an active review-scope addition; repeatable")
    plan.add_argument("--propose", action="store_true", help="Persist an immutable active review-scope proposal without changing the plan")
    plan.add_argument("--proposal-id", help="Inspect or apply an immutable active review-scope proposal")
    plan.add_argument("--proposal-sha256", help="Exact proposal SHA-256 required for human-authorized apply")
    plan.add_argument("--dry-run", action="store_true", help="Validate and show an amendment without writes")
    plan.add_argument("--yes", action="store_true", help="Confirm the exact active amendment")
    plan.add_argument("--non-interactive", action="store_true", help="Disable confirmation prompts")
    plan.add_argument("--reason", help="Mandatory audit reason for rebaseline or active amendment")
    plan.add_argument("--proposal", help="Repository-relative proposed workflow document")
    plan.add_argument(
        "--apply", nargs="?", const=True, metavar="PROPOSAL_ID",
        help="Apply an active amendment, or apply an immutable rebaseline proposal by ID",
    )
    plan.add_argument("--authorize", action="store_true", help="Confirm exact human authorization for --apply")
    plan.add_argument("--operation-id", help="Stable idempotency identifier for rebaseline apply")
    completion = subcommands.add_parser("completion", add_help=True)
    _common(completion, suppress_defaults=True)
    completion.add_argument("action", nargs="?", choices=("show", "review", "approve", "reject", "adopt"))
    completion.add_argument(
        "--target",
        choices=("proof-of-concept", "functional-prototype", "internal-tool", "controlled-pilot", "production", "public-release"),
        help="Readiness template for explicit legacy adoption",
    )
    review = subcommands.add_parser("review", add_help=True)
    _common(review, suppress_defaults=True)
    review.add_argument("action", nargs="?", choices=("recover-infrastructure", "authorize-retry"))
    review.add_argument("--hook", action="store_true", help=argparse.SUPPRESS)
    review.add_argument("--human-approve", action="store_true", help="Approve a pending human gate")
    review.add_argument("--phase", help="Exact active phase for historical infrastructure recovery")
    review.add_argument("--review-ref", help="Canonical .cw/reviews reference")
    review.add_argument("--expected-review-sha256", help="Exact selected review SHA-256")
    review.add_argument("--expected-workflow-sha256", help="Exact workflow CAS")
    review.add_argument("--expected-state-sha256", help="Exact state CAS")
    review.add_argument("--reason", help="Mandatory auditable recovery reason")
    review.add_argument("--dry-run", action="store_true", help="Preview recovery without writes")
    review.add_argument("--apply", action="store_true", help="Apply the exact governed recovery")
    review.add_argument("--acknowledge-unverifiable-legacy", action="store_true", help="Acknowledge unverifiable legacy review")
    history = subcommands.add_parser("history", add_help=True)
    _common(history, suppress_defaults=True)
    history.add_argument("--phase")
    doctor = subcommands.add_parser("doctor", add_help=True)
    _common(doctor, suppress_defaults=True)
    doctor.add_argument("--reviewer", action="store_true", help="Include a live reviewer connectivity check")
    doctor.add_argument("--integrations", action="store_true", help="Check configured Codex integrations")
    doctor.add_argument("--codex", action="store_true", help="Show the latest sanitized managed Codex invocation")
    doctor.add_argument("--performance", action="store_true", help="Show measured managed Codex startup timings")
    doctor.add_argument("--processes", action="store_true", help="Show CW-managed process state")
    preflight = subcommands.add_parser(
        "preflight", add_help=True,
        description="Read-only checks of declared project and phase prerequisites; does not authorize workflow progress.",
    )
    _common(preflight, suppress_defaults=True)
    preflight.add_argument("--operation", required=True, choices=("start", "validate", "review"))
    preflight.add_argument("--phase", help="Evaluate phase-scoped checks for this exact phase (defaults to the current phase)")
    candidate = subcommands.add_parser(
        "candidate",
        add_help=True,
        description=(
            "Adopt eligible existing work, bind a project controller to an exact CW runtime, "
            "diagnose project scope, or recover a candidate operation."
        ),
    )
    _common(candidate, suppress_defaults=True)
    candidate.add_argument("action", choices=("adopt", "recover", "runtime-bind", "diagnose-scope"))
    candidate.add_argument("--phase", help="Exact active phase for candidate adoption")
    candidate.add_argument("--reason", help="Auditable reason for proposing this candidate")
    candidate.add_argument("--content-reference-id", help="Exact previously authorized hierarchical content reference for the candidate inventory")
    candidate.add_argument("--protected-metadata-reconciliation-id", help="Exact applied protected metadata reconciliation included in the candidate inventory")
    candidate.add_argument("--rollback-receipt-id", help="Exact applied runtime-binding receipt to reverse through an authorized rollback proposal")
    candidate.add_argument("--proposal-id", help="Inspect or apply an immutable candidate proposal")
    candidate.add_argument("--proposal-sha256", help="Exact proposal SHA-256 required for human authorization")
    candidate.add_argument("--dry-run", action="store_true", help="Build a read-only candidate proposal preview")
    candidate.add_argument("--propose", action="store_true", help="Persist an immutable candidate adoption proposal")
    candidate.add_argument("--apply", action="store_true", help="Apply the exact human-authorized candidate proposal")
    candidate.add_argument("--authorize", action="store_true", help="Explicitly authorize this exact proposal SHA-256")
    candidate.add_argument("--yes", action="store_true", help="Confirm the exact proposal in non-interactive mode")
    candidate.add_argument("--non-interactive", action="store_true", help="Disable interactive authorization prompts")
    content_reference = subcommands.add_parser(
        "content-reference",
        add_help=True,
        description="Propose, inspect, or explicitly authorize an immutable external content reference.",
    )
    _common(content_reference, suppress_defaults=True)
    content_reference.add_argument("action", choices=("propose", "show", "apply", "recover"))
    content_reference.add_argument("--phase", help="Exact active phase to which the reference is bound")
    content_reference.add_argument("--file", metavar="ABSOLUTE_PATH", help="External JSON reference bundle outside the project tree")
    content_reference.add_argument("--reason", help="Auditable reason for authorizing this comparison reference")
    content_reference.add_argument("--proposal-id", help="Immutable reference proposal ID")
    content_reference.add_argument("--reference-id", help="Authorized governed content reference ID")
    content_reference.add_argument("--proposal-sha256", help="Exact proposal SHA-256 required for human authorization")
    content_reference.add_argument("--dry-run", action="store_true", help="Build a read-only proposal preview")
    content_reference.add_argument("--apply", action="store_true", help="Apply the exact human-authorized reference proposal")
    content_reference.add_argument("--authorize", action="store_true", help="Explicitly authorize this exact proposal SHA-256")
    content_reference.add_argument("--yes", action="store_true", help="Confirm the exact proposal in non-interactive mode")
    content_reference.add_argument("--non-interactive", action="store_true", help="Disable interactive authorization prompts")
    error = subcommands.add_parser("error", add_help=True)
    _common(error, suppress_defaults=True)
    error.add_argument("--raw", action="store_true")
    repair = subcommands.add_parser("repair", add_help=True)
    _common(repair, suppress_defaults=True)
    repair.add_argument("--reopen", metavar="PHASE", help="Back up gates and explicitly reopen a phase")
    repair.add_argument("--dispose-session", action="store_true", help="Use the governed disposition for a completed session with unavailable change observation")
    repair.add_argument("--reconcile-protected-metadata", action="store_true", help="Reconcile exact Core-managed protected metadata through an immutable human-authorized proposal")
    repair.add_argument("--reason", help="Auditable reason for a protected metadata reconciliation")
    repair.add_argument("--dry-run", action="store_true", help="Preview a selected repair proposal without writing")
    repair.add_argument("--propose", action="store_true", help="Persist an immutable repair proposal")
    repair.add_argument("--proposal-id", help="Inspect or apply an immutable repair proposal")
    repair.add_argument("--proposal-sha256", help="Exact proposal SHA-256 required for human authorization")
    repair.add_argument("--apply", action="store_true", help="Apply the exact human-authorized repair proposal")
    repair.add_argument("--authorize", action="store_true", help="Explicitly authorize this exact proposal SHA-256")
    repair.add_argument("--yes", action="store_true", help="Confirm the exact proposal in non-interactive mode")
    repair.add_argument("--non-interactive", action="store_true", help="Disable interactive authorization prompts")
    repair.add_argument("--recover", action="store_true", help="Recover the selected interrupted repair transaction")
    config = subcommands.add_parser("config", add_help=True)
    _common(config, suppress_defaults=True)
    config.add_argument("action", nargs="?", choices=("set",))
    config.add_argument("key", nargs="?")
    config.add_argument("value", nargs="?")
    governance = subcommands.add_parser("governance", add_help=True)
    _common(governance, suppress_defaults=True)
    governance.add_argument(
        "action", nargs="?", choices=("configure", "diagnose", "authorize", "invalidate", "remote-plan"),
        default="diagnose",
    )
    governance.add_argument("--mode", choices=("solo-maintainer", "team-reviewed", "detect"))
    governance.add_argument("--pr", type=int, help="GitHub pull request number")
    governance.add_argument("--head-sha", help="Exact authorization head SHA to invalidate")
    governance.add_argument("--base-sha", help="Exact authorization base SHA when disambiguation is required")
    governance.add_argument("--reason", help="Auditable invalidation reason")
    governance.add_argument("--yes", action="store_true", help="Confirm this exact governance action")
    governance.add_argument("--non-interactive", action="store_true", help="Disable prompts")
    governance.add_argument("--replace", action="store_true", help="Replace an existing explicit governance mode")
    update = subcommands.add_parser("update", add_help=True)
    _common(update, suppress_defaults=True)
    update.add_argument("action", nargs="?", choices=("rollback",))
    update.add_argument("--check", action="store_true", help="Check for a release without installing")
    update.add_argument("--info", action="store_true", help="Show release information without installing")
    update.add_argument("--version", help="Install an explicit version from the configured channel")
    update.add_argument("--channel", choices=("stable", "beta", "dev"), help="Use a channel for this invocation")
    update.add_argument(
        "--with-remote", action="store_true",
        help="Provision the managed runtime with codex-workflow[remote] dependencies",
    )
    integrations = subcommands.add_parser("integrations", add_help=True)
    _common(integrations, suppress_defaults=True)
    integrations.add_argument("action", nargs="?", choices=("status", "check", "info"), default="status")
    integrations.add_argument("name", nargs="?")
    inspect = subcommands.add_parser("inspect", add_help=True)
    _common(inspect, suppress_defaults=True)
    inspect.add_argument("action", nargs="?", choices=("run", "session", "completion"), default="session")
    inspect.add_argument("run_id", nargs="?")
    logs = subcommands.add_parser("logs", add_help=True)
    _common(logs, suppress_defaults=True)
    logs.add_argument("--run", dest="run_id")
    schema = subcommands.add_parser("schema", add_help=True)
    _common(schema, suppress_defaults=True)
    schema.add_argument("action", choices=("show",))
    schema.add_argument("schema_name", choices=(
        "cw.output.v1", "cw.preflight.policy.v1", "cw.preflight.v1",
        "cw.content-reference-input.v1", "cw.content-reference-proposal.v1",
        "cw.governed-content-reference.v1", "cw.content-reference-receipt.v1",
        "cw.review-content-policy.v1",
        "cw.protected-metadata-reconciliation-proposal.v1",
        "cw.protected-metadata-reconciliation-receipt.v1",
    ))
    mcp = subcommands.add_parser("mcp", add_help=True)
    _common(mcp, suppress_defaults=True)
    mcp.add_argument(
        "action", nargs="?", choices=("serve", "chatgpt-dev"), default="serve",
    )
    mcp.add_argument(
        "--project", action="append", dest="projects", metavar="PATH",
        help="Authorize an initialized CW project (repeatable; startup-only)",
    )
    mcp.add_argument(
        "--allowed-root", action="append", dest="allowed_roots", metavar="PATH",
        help="Constrain configured projects to a canonical local root (repeatable)",
    )
    mcp.add_argument(
        "--surface", choices=("read-only", "controlled-actions"), default="read-only",
        help="ChatGPT development capability profile (chatgpt-dev only)",
    )
    remote = subcommands.add_parser("remote", add_help=True)
    _common(remote, suppress_defaults=True)
    remote.add_argument("action", choices=("gateway", "pair", "grant", "agent"))
    remote.add_argument("--gateway-url", help="Canonical HTTPS CW gateway origin")
    remote.add_argument("--issuer-url", help="OAuth authorization-server issuer (gateway)")
    remote.add_argument("--resource-url", help="Canonical public MCP resource URL (gateway)")
    remote.add_argument("--jwks-url", help="OAuth authorization-server JWKS URL (gateway)")
    remote.add_argument("--database", metavar="PATH", help="Gateway transactional metadata database")
    remote.add_argument("--host", default="127.0.0.1", help="Gateway bind host (gateway)")
    remote.add_argument("--port", type=int, default=8765, help="Gateway bind port (gateway)")
    remote.add_argument("--credentials", metavar="PATH", help="Local device credential file")
    remote.add_argument("--state", metavar="PATH", help="Local opaque project-grant mapping")
    remote.add_argument("--device-name", default="CW local agent", help="Pairing display name")
    remote.add_argument("--project", action="append", dest="projects", metavar="PATH")
    remote.add_argument("--allowed-root", action="append", dest="allowed_roots", metavar="PATH")
    run = subcommands.add_parser("run", add_help=True)
    _common(run, suppress_defaults=True)
    run.add_argument("phase_count", nargs="?", type=int)
    run.add_argument("--phases", type=int)
    run.add_argument("--max-time")
    run.add_argument("--until")
    run.add_argument("--resume", action="store_true")
    run.add_argument("--dry-run", action="store_true")
    run.add_argument("--yes", action="store_true")
    run.add_argument("--non-interactive", action="store_true")
    return root


def normalized_argv(argv: Sequence[str] | None = None) -> list[str]:
    values = list(argv if argv is not None else sys.argv[1:])
    if not values:
        return ["start"]
    if values in (["-h"], ["--help"]):
        return ["help"]
    return values


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    args = build_parser().parse_args(normalized_argv(argv))
    if args.command == "update":
        args.rollback = args.action == "rollback"
        selected = sum(bool(value) for value in (args.rollback, args.check, args.info, args.version))
        if selected > 1:
            build_parser().error("cw update accepts only one action")
        if args.with_remote and (args.rollback or args.check or args.info):
            build_parser().error("cw update --with-remote is available only while installing")
    return args
