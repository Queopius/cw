from __future__ import annotations

import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import yaml

from cw.agents.reviewer import run_review
from cw.application.actions import validate_current_phase
from cw.application.projects import ProjectHandle, ProjectResolver, ResolvedProject
from cw.cli.main import main
from cw.cli.parser import build_parser
from cw.core.authorization import (
    Actor,
    ActorOrigin,
    OperationContext,
    issue_user_authorization,
)
from cw.core.completion import contract_hash
from cw.core.errors import CwError, ErrorCode
from cw.core.gates import artifact_hashes
from cw.core.initialize import backup_metadata, initialize
from cw.core.locking import operation_lock
from cw.core.models import WorkflowState
from cw.core.plan_amendment import (
    ACTIVE_AMENDMENT_AUTHORIZATION,
    TRANSACTION,
    _path_snapshot_matches,
    _read_active_phase_evidence,
    amend_plan,
    apply_active_artifact_amendment,
    apply_active_review_scope_amendment,
    audit_evidence_supersessions,
    create_active_review_scope_proposal,
    prepare_active_artifact_amendment,
    prepare_active_review_scope_amendment,
    recover_plan_amendment,
    show_active_review_scope_proposal,
)
from cw.core.state import bind_plan, load_state, save_state, transition, validate_state
from cw.core.utils import atomic_json, sha256_file
from cw.core.workflow import (
    _read_document,
    load_workflow,
    workflow_document_from_text,
    workflow_hash,
    write_workflow,
)
from tests.helpers import FakeAdapter, TempRepo, result

FIXTURES = Path(__file__).parent / "fixtures" / "plan-amend"


def _stop_hook_diagnostics(root: Path) -> dict[str, object]:
    """Expose the exact binding inputs when a cross-platform doctor test fails."""
    from cw.core.build import (
        _file_identity,
        _resolve_controller_interpreter,
        parse_controller_hook_command,
        runtime_root,
    )

    hooks = json.loads((root / ".codex/hooks.json").read_text(encoding="utf-8"))
    commands = [
        hook.get("command")
        for group in hooks.get("hooks", {}).get("Stop", [])
        if isinstance(group, dict)
        for hook in group.get("hooks", [])
        if isinstance(hook, dict) and hook.get("type") == "command"
    ]
    command = commands[0] if commands else None
    interpreter = Path(sys.executable)
    with patch("cw.core.build._file_identity", wraps=_file_identity) as identity_check:
        resolved_interpreter = _resolve_controller_interpreter(interpreter)
    identity_samples = [
        tuple(
            getattr(call.args[0], field)
            for field in ("st_dev", "st_ino", "st_mode", "st_size", "st_mtime_ns", "st_ctime_ns")
        )
        for call in identity_check.call_args_list
    ]
    return {
        "stop_command_count": len(commands),
        "stop_command": command,
        "parsed_binding": repr(parse_controller_hook_command(command)) if isinstance(command, str) else None,
        "expected_runtime": str(runtime_root().resolve(strict=True)),
        "expected_interpreter": str(interpreter.resolve(strict=True)),
        "interpreter_resolution": repr(resolved_interpreter),
        "interpreter_identity_samples": identity_samples,
    }


class ProposedRepo:
    def __init__(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="cw-plan-amend-")
        self.root = (Path(self.temporary.name) / "bridge-fixture").resolve()
        self.root.mkdir()
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        initialize(self.root)
        write_workflow(
            self.root / ".codex/workflow/phases.yaml",
            _read_document(FIXTURES / "moloni-incomplete.yaml"),
        )
        workflow = load_workflow(self.root)
        state = load_state(self.root)
        transition(self.root, state, WorkflowState.PLANNING)
        bind_plan(self.root, state, workflow)
        transition(self.root, state, WorkflowState.PLAN_PROPOSED)
        shutil.copy2(
            FIXTURES / "moloni-corrected.yaml", self.root / "corrected-phases.yaml"
        )

    def close(self) -> None:
        self.temporary.cleanup()

    @property
    def sha(self) -> str:
        return workflow_hash(self.root / ".codex/workflow/phases.yaml")

    def amend(self, **kwargs):
        return amend_plan(self.root, "corrected-phases.yaml", self.sha, **kwargs)


class ActiveArtifactRepo:
    """Neutral active-workflow fixture with incompatible current-phase evidence."""

    def __init__(
        self,
        *,
        reviews: int = 3,
        phase_id: str = "01-phase-1",
        addition: str = "tests/Fixtures/Contracts/example.graphql",
        legacy_missing_supersessions: bool = False,
        legacy_missing_plan_revisions: bool = False,
    ) -> None:
        self.repo = TempRepo(name="generic-marketplace-bridge", phases=2)
        self.root = self.repo.root
        self.phase_id = phase_id
        document = _read_document(self.root / ".codex/workflow/phases.yaml")
        document["phases"][0]["id"] = phase_id
        document["phases"][1]["depends_on"] = [phase_id]
        document["phases"][0]["review_paths"].append("tests/Fixtures/Contracts/**/*")
        document["completion_target"] = {
            "id": "controlled-pilot",
            "name": "Controlled pilot",
            "description": "Neutral fixture completion boundary",
            "target_type": "controlled-pilot",
            "requirements": [{
                "id": "CONTRACT_INTEGRITY",
                "description": "The declared completion contract remains intact",
                "severity": "blocking",
                "evidence_expectations": ["canonical contract hash"],
            }],
        }
        write_workflow(self.root / ".codex/workflow/phases.yaml", document)
        state = load_state(self.root)
        state["current_phase"] = phase_id
        state["workflow_sha256"] = workflow_hash(self.root / ".codex/workflow/phases.yaml")
        save_state(self.root, state)
        self.repo.workflow = load_workflow(self.root)
        self.repo.artifact()
        project = ResolvedProject(
            self.root,
            self.repo.project,
            ProjectHandle(self.repo.project.project_id, "generic-fixture", self.root.name),
        )
        validate_current_phase(project, "generic-validation-before-amendment")
        self.addition = addition
        target = self.root / self.addition
        target.parent.mkdir(parents=True)
        target.write_text("type Query { example: String! }\n", encoding="utf-8")
        readiness = {
            "schema_version": 1,
            "phase": phase_id,
            "status": "READY_FOR_REVIEW",
            "artifacts": ["docs/phase-1.md", addition],
            "checks_executed": [],
            "session_id": "0" * 32,
        }
        atomic_json(self.root / ".cw/runtime/READY_FOR_REVIEW.json", readiness)
        old_hashes = artifact_hashes(self.root, self.repo.workflow.phases[0].artifacts)
        for attempt in range(1, reviews + 1):
            review = {
                "schema_version": 1,
                "workflow": self.repo.workflow.id,
                "phase": phase_id,
                "attempt": attempt,
                "kind": "semantic_review",
                "decision": "REVISE",
                "summary": "Artifact declaration is incomplete",
                "criteria": [{
                    "id": "P1-001", "status": "FAIL", "severity": "blocking",
                    "evidence": ["docs/phase-1.md:1 incomplete manifest"],
                }],
                "blocking_criteria": [],
                "blocking_issues": ["Declare the existing contract fixture", "P1-001"],
                "artifact_hashes": old_hashes,
                "created_at": f"2026-08-21T12:00:0{attempt}Z",
            }
            path = self.root / ".cw/reviews" / f"{phase_id}-attempt-{attempt:02d}.json"
            atomic_json(path, review)
            state["last_review"] = path.relative_to(self.root).as_posix()
            state.setdefault("history", []).append({
                "timestamp": review["created_at"], "phase": phase_id,
                "action": "revision_required", "attempt": attempt,
                "issues": review["blocking_issues"],
            })
        state["attempt"] = reviews
        state["revision_attempt"] = reviews
        state["status"] = WorkflowState.REVISION_REQUIRED.value
        if legacy_missing_supersessions or legacy_missing_plan_revisions:
            state["created_with_cw_version"] = "0.14.1"
            state["active_plan_revision"] = None
            state["active_plan_revision_sha256"] = None
            state["superseded_plan_revisions"] = []
        save_state(self.root, state)
        if legacy_missing_supersessions:
            shutil.rmtree(self.root / ".cw/supersessions")
        if legacy_missing_plan_revisions:
            shutil.rmtree(self.root / ".cw/plan-revisions")

    @property
    def workflow_sha(self) -> str:
        return workflow_hash(self.root / ".codex/workflow/phases.yaml")

    @property
    def state_sha(self) -> str:
        return sha256_file(self.root / ".cw/state.json")

    def apply(self, **kwargs):
        return apply_active_artifact_amendment(
            self.root, self.phase_id, [self.addition], self.workflow_sha,
            self.state_sha, "Declare an existing omitted contract artifact", **kwargs,
        )

    def close(self) -> None:
        self.repo.close()


class PlanAmendmentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = ProposedRepo()

    def tearDown(self) -> None:
        self.repo.close()

    def snapshots(self) -> tuple[bytes, bytes]:
        return (
            (self.repo.root / ".codex/workflow/phases.yaml").read_bytes(),
            (self.repo.root / ".cw/state.json").read_bytes(),
        )

    def test_parser_and_public_help_expose_exact_command(self) -> None:
        args = build_parser().parse_args(
            [
                "plan",
                "amend",
                "--file",
                "corrected-phases.yaml",
                "--expected-workflow-sha256",
                "0" * 64,
            ]
        )
        self.assertEqual("amend", args.action)
        output = subprocess.run(
            [__import__("sys").executable, "-m", "cw", "plan", "--help"],
            cwd=Path(__file__).parents[1],
            text=True,
            capture_output=True,
            check=True,
        ).stdout
        self.assertIn("amend", output)
        self.assertIn("--expected-workflow-sha256", output)

    def test_moloni_regression_amends_without_approval_or_execution(self) -> None:
        before_contract = contract_hash(load_workflow(self.repo.root).completion_target)  # type: ignore[arg-type]
        before_workflow = (self.repo.root / ".codex/workflow/phases.yaml").read_bytes()
        before_state_hash = sha256_file(self.repo.root / ".cw/state.json")
        output = self.repo.amend()
        workflow = load_workflow(self.repo.root)
        state = load_state(self.repo.root)
        self.assertTrue(output["amended"])
        self.assertEqual("PLAN_PROPOSED", output["status"])
        self.assertEqual(11, output["phase_count"])
        self.assertTrue(output["completion_contract_preserved"])
        self.assertTrue(output["approval_required"])
        self.assertEqual("PROPOSED", workflow.status)
        self.assertEqual("PLAN_PROPOSED", state["status"])
        self.assertEqual("01-contracts", state["current_phase"])
        self.assertEqual(0, state["attempt"])
        self.assertEqual(before_contract, contract_hash(workflow.completion_target))  # type: ignore[arg-type]
        self.assertEqual(output["workflow_sha256"], state["workflow_sha256"])
        self.assertNotEqual(
            before_state_hash, sha256_file(self.repo.root / ".cw/state.json")
        )
        validate_state(self.repo.root, state, workflow)
        backup = self.repo.root / output["backup"]
        self.assertEqual(before_workflow, (backup / "phases.yaml").read_bytes())
        self.assertFalse((self.repo.root / TRANSACTION).exists())
        for path in (
            ".cw/runtime/implementer-session.json",
            ".cw/runtime/READY_FOR_REVIEW.json",
            ".cw/runtime/active-run.json",
            ".cw/runtime/batch.json",
        ):
            self.assertFalse((self.repo.root / path).exists())
        self.assertEqual([], list((self.repo.root / ".cw/gates").glob("*.json")))
        self.assertEqual([], list((self.repo.root / ".cw/reviews").glob("*.json")))
        self.assertFalse(
            any(
                (self.repo.root / ".cw/completion" / name).exists()
                for name in ("completion.satisfied.json", "authorizations")
            )
        )
        flags = {phase.id: phase.requires_human_approval for phase in workflow.phases}
        self.assertFalse(flags["01-contracts"])
        self.assertFalse(flags["10-envelope"])
        self.assertTrue(flags["09-read-only"])
        self.assertTrue(flags["11-pilot"])
        self.assertIn(
            "InvoiceInsert", workflow.phases[1].acceptance_criteria[0].description
        )

    def test_json_cli_contract_is_stable_and_agents_are_never_called(self) -> None:
        previous = Path.cwd()
        os.chdir(self.repo.root)
        stream = io.StringIO()
        try:
            with (
                patch("cw.cli.commands.lifecycle.Planner") as planner,
                patch("cw.cli.commands.lifecycle.CodexAdapter") as adapter,
                patch("cw.agents.reviewer.run_review") as reviewer,
                patch("cw.adapters.codex.CodexAdapter.run_implementer") as implementer,
                redirect_stdout(stream),
            ):
                code = main(
                    (
                        "plan",
                        "amend",
                        "--file",
                        "corrected-phases.yaml",
                        "--expected-workflow-sha256",
                        self.repo.sha,
                        "--json",
                    )
                )
        finally:
            os.chdir(previous)
        self.assertEqual(0, code)
        payload = json.loads(stream.getvalue())
        self.assertEqual(
            {
                "amended",
                "status",
                "backup",
                "previous_workflow_sha256",
                "workflow_sha256",
                "phase_count",
                "completion_contract_preserved",
                "approval_required",
            },
            set(payload),
        )
        planner.assert_not_called()
        adapter.assert_not_called()
        reviewer.assert_not_called()
        implementer.assert_not_called()

    def test_human_output_names_backup_hashes_and_separate_approval(self) -> None:
        previous = Path.cwd()
        os.chdir(self.repo.root)
        stream = io.StringIO()
        try:
            with redirect_stdout(stream):
                code = main(
                    (
                        "plan",
                        "amend",
                        "--file",
                        "corrected-phases.yaml",
                        "--expected-workflow-sha256",
                        self.repo.sha,
                    )
                )
        finally:
            os.chdir(previous)
        output = stream.getvalue()
        self.assertEqual(0, code)
        self.assertIn("PLAN_PROPOSED", output)
        self.assertIn("Previous workflow", output)
        self.assertIn("Current workflow", output)
        self.assertIn("Completion Contract", output)
        self.assertIn("cw plan approve", output)

    def test_normal_plan_approve_remains_the_only_following_approval_step(self) -> None:
        self.repo.amend()
        previous = Path.cwd()
        os.chdir(self.repo.root)
        try:
            with redirect_stdout(io.StringIO()):
                code = main(("plan", "approve", "--json"))
        finally:
            os.chdir(previous)
        state = load_state(self.repo.root)
        self.assertEqual(0, code)
        self.assertEqual("READY", state["status"])
        self.assertEqual("APPROVED", load_workflow(self.repo.root).status)
        self.assertIsNotNone(state["active_plan_revision"])
        self.assertEqual([], list((self.repo.root / ".cw/gates").glob("*.json")))
        self.assertEqual([], list((self.repo.root / ".cw/reviews").glob("*.json")))
        approval = next(event for event in state["history"] if event["action"] == "plan_approved")
        self.assertEqual(state["active_plan_revision"], approval["approved_plan_revision_id"])
        self.assertTrue((self.repo.root / approval["proposal_snapshot"]).is_file())
        from cw.core.config import CORE_PROTECTED_PATHS

        self.assertIn(".cw/plan-approvals", CORE_PROTECTED_PATHS)
        from cw.core.audit import audit_history

        audit_history(self.repo.root, load_workflow(self.repo.root), state)

    def test_plan_approval_audit_detects_proposal_snapshot_tampering(self) -> None:
        self.repo.amend()
        previous = Path.cwd()
        os.chdir(self.repo.root)
        try:
            with redirect_stdout(io.StringIO()):
                self.assertEqual(0, main(("plan", "approve", "--json")))
        finally:
            os.chdir(previous)
        state = load_state(self.repo.root)
        approval = next(event for event in state["history"] if event["action"] == "plan_approved")
        snapshot_path = self.repo.root / approval["proposal_snapshot"]
        snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
        snapshot["workflow"]["workflow"]["goal"] = "tampered proposal"
        snapshot_path.write_text(json.dumps(snapshot), encoding="utf-8")

        from cw.core.audit import audit_history

        with self.assertRaises(CwError) as caught:
            audit_history(self.repo.root, load_workflow(self.repo.root), state)

        self.assertEqual(ErrorCode.INVALID_STATE, caught.exception.code)
        self.assertIn("Plan approval proposal snapshot is inconsistent", caught.exception.message)

    def test_plan_approval_audit_rejects_nonhuman_actor_origin(self) -> None:
        self.repo.amend()
        previous = Path.cwd()
        os.chdir(self.repo.root)
        try:
            with redirect_stdout(io.StringIO()):
                self.assertEqual(0, main(("plan", "approve", "--json")))
        finally:
            os.chdir(previous)
        state = load_state(self.repo.root)
        approval = next(event for event in state["history"] if event["action"] == "plan_approved")
        approval["actor_origin"] = "reviewer"

        from cw.core.audit import audit_history

        with self.assertRaises(CwError) as caught:
            audit_history(self.repo.root, load_workflow(self.repo.root), state)

        self.assertEqual(ErrorCode.INVALID_STATE, caught.exception.code)
        self.assertIn("Plan approval history is invalid", caught.exception.message)

    def test_plan_rebuild_success_path_remains_available_for_unreviewed_proposal(
        self,
    ) -> None:
        proposed = _read_document(FIXTURES / "moloni-corrected.yaml")
        previous = Path.cwd()
        os.chdir(self.repo.root)
        try:
            with (
                patch("cw.cli.commands.lifecycle.Planner") as planner,
                redirect_stdout(io.StringIO()),
            ):
                planner.return_value.propose_plan.return_value = proposed
                code = main(("plan", "rebuild", "--goal", "Correct proposal", "--json"))
        finally:
            os.chdir(previous)
        self.assertEqual(0, code)
        self.assertEqual("PLAN_PROPOSED", load_state(self.repo.root)["status"])
        self.assertEqual("PROPOSED", load_workflow(self.repo.root).status)
        planner.return_value.propose_plan.assert_called_once()

    def test_stale_sha_fails_without_workflow_or_state_mutation_or_backup(self) -> None:
        before = self.snapshots()
        backups = set((self.repo.root / ".cw/backups").iterdir())
        with self.assertRaises(CwError) as raised:
            amend_plan(self.repo.root, "corrected-phases.yaml", "0" * 64)
        self.assertEqual(ErrorCode.STALE_WORKFLOW_SHA, raised.exception.code)
        self.assertEqual(4, raised.exception.exit_code)
        self.assertEqual(before, self.snapshots())
        self.assertEqual(backups, set((self.repo.root / ".cw/backups").iterdir()))

    def test_raw_and_canonical_sha_formats_apply_the_same_compare_and_swap(
        self,
    ) -> None:
        canonical = self.repo.sha
        raw = canonical.removeprefix("sha256:")
        raw_result = amend_plan(self.repo.root, "corrected-phases.yaml", raw.upper())
        self.assertEqual(canonical, raw_result["previous_workflow_sha256"])
        self.assertRegex(raw_result["workflow_sha256"], r"^sha256:[0-9a-f]{64}$")

        other = ProposedRepo()
        try:
            canonical_result = amend_plan(
                other.root, "corrected-phases.yaml", other.sha
            )
            self.assertEqual(
                raw_result["previous_workflow_sha256"],
                canonical_result["previous_workflow_sha256"],
            )
            self.assertEqual(
                raw_result["workflow_sha256"], canonical_result["workflow_sha256"]
            )
        finally:
            other.close()

    def test_malformed_or_ambiguous_sha_formats_are_rejected_without_mutation(
        self,
    ) -> None:
        before = self.snapshots()
        raw = self.repo.sha.removeprefix("sha256:")
        for value in (
            f"sha512:{raw}",
            raw[:-1],
            raw + "0",
            "g" + raw[1:],
            f" {raw}",
            f"{raw} ",
            "SHA256:" + raw,
        ):
            with self.subTest(value=value), self.assertRaises(CwError) as raised:
                amend_plan(self.repo.root, "corrected-phases.yaml", value)
            self.assertEqual(ErrorCode.USAGE_ERROR, raised.exception.code)
            self.assertEqual(2, raised.exception.exit_code)
            self.assertEqual(before, self.snapshots())

    def test_invalid_yaml_and_schema_fail_without_mutation(self) -> None:
        before = self.snapshots()
        for name, content in (
            ("invalid.yaml", "[:"),
            ("unsafe-tag.yaml", "!!python/object/apply:os.system ['false']\n"),
            ("multiple.yaml", "schema_version: 1\n---\nschema_version: 1\n"),
            ("schema.yaml", '{"schema_version":1}'),
        ):
            (self.repo.root / name).write_text(content, encoding="utf-8")
            with self.subTest(name=name), self.assertRaises(CwError) as raised:
                amend_plan(self.repo.root, name, self.repo.sha)
            self.assertEqual(ErrorCode.SCHEMA_VALIDATION_ERROR, raised.exception.code)
            self.assertEqual(2, raised.exception.exit_code)
            self.assertEqual(before, self.snapshots())

    def test_native_yaml_and_json_are_both_supported(self) -> None:
        source = _read_document(FIXTURES / "moloni-corrected.yaml")
        native_yaml = yaml.safe_dump(source, sort_keys=False)
        parsed = workflow_document_from_text(native_yaml)
        self.assertEqual(source, parsed)
        self.assertEqual(source, workflow_document_from_text(json.dumps(source)))
        (self.repo.root / "native-plan.yaml").write_text(native_yaml, encoding="utf-8")
        result = amend_plan(self.repo.root, "native-plan.yaml", self.repo.sha)
        self.assertTrue(result["amended"])
        self.assertEqual(11, result["phase_count"])

    def test_contract_identity_semantics_and_evidence_cannot_change(self) -> None:
        for change in ("id", "target_type", "requirement", "severity", "evidence"):
            document = _read_document(FIXTURES / "moloni-corrected.yaml")
            contract = document["completion_target"]
            if change == "requirement":
                contract["requirements"][0]["id"] = "DIFFERENT"
            elif change == "severity":
                contract["requirements"][0]["severity"] = "advisory"
            elif change == "evidence":
                contract["requirements"][0]["evidence_expectations"] = ["different"]
            else:
                contract[change] = "different"
            name = f"contract-{change}.yaml"
            write_workflow(self.repo.root / name, document)
            before = self.snapshots()
            with self.subTest(change=change), self.assertRaises(CwError) as raised:
                amend_plan(self.repo.root, name, self.repo.sha)
            self.assertEqual(
                ErrorCode.COMPLETION_CONTRACT_CHANGE_REQUIRES_REBUILD,
                raised.exception.code,
            )
            self.assertEqual(before, self.snapshots())

    def test_duplicate_missing_dependency_and_cycle_are_rejected(self) -> None:
        cases = {}
        duplicate = _read_document(FIXTURES / "moloni-corrected.yaml")
        duplicate["phases"][1]["id"] = duplicate["phases"][0]["id"]
        cases["duplicate"] = duplicate
        missing = _read_document(FIXTURES / "moloni-corrected.yaml")
        missing["phases"][1]["depends_on"] = ["99-absent"]
        cases["missing"] = missing
        cycle = _read_document(FIXTURES / "moloni-corrected.yaml")
        cycle["phases"][0]["depends_on"] = ["11-pilot"]
        cases["cycle"] = cycle
        before = self.snapshots()
        for name, document in cases.items():
            write_workflow(self.repo.root / f"{name}.yaml", document)
            with self.subTest(name=name), self.assertRaises(CwError) as raised:
                amend_plan(self.repo.root, f"{name}.yaml", self.repo.sha)
            self.assertEqual(ErrorCode.SCHEMA_VALIDATION_ERROR, raised.exception.code)
            self.assertEqual(before, self.snapshots())

    def test_every_non_proposed_state_is_rejected(self) -> None:
        states = [
            state for state in WorkflowState if state is not WorkflowState.PLAN_PROPOSED
        ]
        for status in states:
            state = load_state(self.repo.root)
            state["status"] = status.value
            save_state(self.repo.root, state)
            with (
                self.subTest(status=status.value),
                self.assertRaises(CwError) as raised,
            ):
                amend_plan(self.repo.root, "corrected-phases.yaml", self.repo.sha)
            self.assertEqual(ErrorCode.INVALID_STATE, raised.exception.code)
            state["status"] = WorkflowState.PLAN_PROPOSED.value
            save_state(self.repo.root, state)

    def test_active_session_readiness_run_batch_gate_and_review_block(self) -> None:
        cases = (
            ".cw/runtime/implementer-session.json",
            ".cw/runtime/READY_FOR_REVIEW.json",
            ".cw/runtime/active-run.json",
            ".cw/runtime/batch.json",
            ".cw/gates/incompatible.json",
            ".cw/reviews/incompatible.json",
            ".cw/completion/reviews/incompatible.json",
            ".cw/completion/proposals/incompatible.json",
            ".cw/completion/authorizations/incompatible.json",
        )
        for relative in cases:
            path = self.repo.root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("{}\n", encoding="utf-8")
            with self.subTest(relative=relative), self.assertRaises(CwError):
                amend_plan(self.repo.root, "corrected-phases.yaml", self.repo.sha)
            path.unlink()

    def test_cli_error_exit_codes_are_deterministic(self) -> None:
        previous = Path.cwd()
        os.chdir(self.repo.root)
        try:
            with redirect_stdout(io.StringIO()):
                stale = main(
                    (
                        "plan",
                        "amend",
                        "--file",
                        "corrected-phases.yaml",
                        "--expected-workflow-sha256",
                        "0" * 64,
                        "--json",
                    )
                )
            changed = _read_document(FIXTURES / "moloni-corrected.yaml")
            changed["completion_target"]["id"] = "another-contract"
            write_workflow(self.repo.root / "contract-change.yaml", changed)
            with redirect_stdout(io.StringIO()):
                contract = main(
                    (
                        "plan",
                        "amend",
                        "--file",
                        "contract-change.yaml",
                        "--expected-workflow-sha256",
                        self.repo.sha,
                        "--json",
                    )
                )
            with redirect_stdout(io.StringIO()):
                usage = main(
                    ("plan", "amend", "--file", "corrected-phases.yaml", "--json")
                )
        finally:
            os.chdir(previous)
        self.assertEqual(4, stale)
        self.assertEqual(3, contract)
        self.assertEqual(2, usage)

    def test_simulated_failures_rollback_both_files_byte_exact(self) -> None:
        for stage in (
            "before_workflow_write",
            "after_workflow_write",
            "after_state_write",
        ):
            before = self.snapshots()

            def fail(current: str, expected: str = stage) -> None:
                if current == expected:
                    raise RuntimeError("simulated")

            with self.subTest(stage=stage), self.assertRaises(CwError) as raised:
                self.repo.amend(failure_injector=fail)
            self.assertEqual(
                ErrorCode.PLAN_AMEND_INTEGRITY_ERROR, raised.exception.code
            )
            self.assertEqual(before, self.snapshots())
            self.assertFalse((self.repo.root / TRANSACTION).exists())

    def test_interrupted_transaction_is_recovered_before_a_new_amendment(self) -> None:
        previous_sha = self.repo.sha
        previous_state_sha = sha256_file(self.repo.root / ".cw/state.json")
        backup = backup_metadata(self.repo.root)
        transaction = {
            "kind": "plan_amend",
            "created_at": "2026-08-20T00:00:00Z",
            "backup": backup.relative_to(self.repo.root).as_posix(),
            "previous_workflow_sha256": previous_sha,
            "workflow_sha256": "sha256:" + "1" * 64,
            "previous_state_sha256": previous_state_sha,
            "input_sha256": sha256_file(self.repo.root / "corrected-phases.yaml"),
        }
        atomic_json(self.repo.root / TRANSACTION, transaction)
        (self.repo.root / ".codex/workflow/phases.yaml").write_text(
            "{}\n", encoding="utf-8"
        )
        result = amend_plan(self.repo.root, "corrected-phases.yaml", previous_sha)
        self.assertTrue(result["amended"])
        self.assertFalse((self.repo.root / TRANSACTION).exists())

    def test_rollback_failure_has_a_deterministic_error_code(self) -> None:
        def corrupt_backup(stage: str) -> None:
            if stage != "after_workflow_write":
                return
            transaction = json.loads(
                (self.repo.root / TRANSACTION).read_text(encoding="utf-8")
            )
            (self.repo.root / transaction["backup"] / "phases.yaml").write_bytes(
                b"corrupt"
            )
            raise RuntimeError("simulated")

        with self.assertRaises(CwError) as raised:
            self.repo.amend(failure_injector=corrupt_backup)
        self.assertEqual(ErrorCode.PLAN_AMEND_ROLLBACK_FAILED, raised.exception.code)

    def test_unrelated_historical_evidence_is_preserved(self) -> None:
        historical = self.repo.root / ".cw/backups/historical/reviews/old.json"
        historical.parent.mkdir(parents=True)
        historical.write_bytes(b'{"immutable":true}\n')
        digest = sha256_file(historical)
        archived = self.repo.root / ".cw/reviews/archive/old.json"
        archived.parent.mkdir(parents=True)
        archived.write_bytes(b'{"archived":true}\n')
        archived_digest = sha256_file(archived)
        self.repo.amend()
        self.assertEqual(digest, sha256_file(historical))
        self.assertEqual(archived_digest, sha256_file(archived))

    def test_workflow_without_completion_contract_can_be_amended_without_inventing_one(
        self,
    ) -> None:
        current = _read_document(FIXTURES / "moloni-incomplete.yaml")
        proposed = _read_document(FIXTURES / "moloni-corrected.yaml")
        current.pop("completion_target")
        proposed.pop("completion_target")
        write_workflow(self.repo.root / ".codex/workflow/phases.yaml", current)
        state = load_state(self.repo.root)
        state["workflow_sha256"] = workflow_hash(
            self.repo.root / ".codex/workflow/phases.yaml"
        )
        save_state(self.repo.root, state)
        write_workflow(self.repo.root / "no-contract.yaml", proposed)
        result = amend_plan(self.repo.root, "no-contract.yaml", self.repo.sha)
        self.assertTrue(result["completion_contract_preserved"])
        self.assertIsNone(load_workflow(self.repo.root).completion_target)

    def test_input_must_be_repository_relative_regular_and_outside_metadata(
        self,
    ) -> None:
        directory = self.repo.root / "directory-input"
        directory.mkdir()
        for value in (
            str((self.repo.root / "corrected-phases.yaml").resolve()),
            ".codex/workflow/phases.yaml",
            "directory-input",
        ):
            with self.subTest(value=value), self.assertRaises(CwError) as raised:
                amend_plan(self.repo.root, value, self.repo.sha)
            self.assertEqual(ErrorCode.USAGE_ERROR, raised.exception.code)

    def test_symlink_input_is_rejected_even_when_platform_creation_is_unavailable(
        self,
    ) -> None:
        with (
            patch("cw.core.plan_amendment.Path.is_symlink", return_value=True),
            self.assertRaises(CwError) as raised,
        ):
            amend_plan(self.repo.root, "corrected-phases.yaml", self.repo.sha)
        self.assertEqual(ErrorCode.USAGE_ERROR, raised.exception.code)

    def test_input_replaced_between_validation_and_open_fails_without_mutation(
        self,
    ) -> None:
        before = self.snapshots()
        backups = set((self.repo.root / ".cw/backups").iterdir())
        target = self.repo.root / "corrected-phases.yaml"
        replacement = self.repo.root / "replacement.yaml"
        replacement.write_bytes(target.read_bytes())
        real_open = os.open
        swapped = False

        def replace_then_open(path, flags):
            nonlocal swapped
            if not swapped and Path(path) == target:
                os.replace(replacement, target)
                swapped = True
            return real_open(path, flags)

        with (
            patch("cw.core.plan_amendment.os.open", side_effect=replace_then_open),
            self.assertRaises(CwError) as raised,
        ):
            amend_plan(self.repo.root, "corrected-phases.yaml", self.repo.sha)
        self.assertEqual(ErrorCode.USAGE_ERROR, raised.exception.code)
        self.assertEqual(before, self.snapshots())
        self.assertEqual(backups, set((self.repo.root / ".cw/backups").iterdir()))

    def test_amendment_history_is_auditable_and_completion_cycle_does_not_advance(
        self,
    ) -> None:
        state = load_state(self.repo.root)
        state["completion_cycle"] = 7
        save_state(self.repo.root, state)
        output = self.repo.amend()
        state = load_state(self.repo.root)
        event = state["history"][-1]
        self.assertEqual(7, state["completion_cycle"])
        self.assertEqual("plan_amended", event["action"])
        self.assertEqual(
            output["previous_workflow_sha256"], event["previous_workflow_sha256"]
        )
        self.assertEqual(output["workflow_sha256"], event["workflow_sha256"])
        self.assertEqual(output["backup"], event["backup"])

    def test_ambiguous_json_yaml_aliases_and_oversized_payload_fail_closed(self) -> None:
        target = self.repo.root / "corrected-phases.yaml"
        for content in (
            '{"schema_version":1,"schema_version":1}',
            "schema_version: &version 1\nworkflow: {id: sample}\ncopy: *version\n",
        ):
            with self.subTest(content=content[:20]):
                target.write_text(content, encoding="utf-8")
                with self.assertRaises(CwError) as raised:
                    amend_plan(self.repo.root, "corrected-phases.yaml", self.repo.sha)
                self.assertEqual(ErrorCode.SCHEMA_VALIDATION_ERROR, raised.exception.code)
        target.write_bytes(b"x" * (1024 * 1024 + 1))
        with self.assertRaises(CwError) as oversized:
            amend_plan(self.repo.root, "corrected-phases.yaml", self.repo.sha)
        self.assertEqual(ErrorCode.USAGE_ERROR, oversized.exception.code)


class ActiveArtifactAmendmentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.case = ActiveArtifactRepo()

    def tearDown(self) -> None:
        self.case.close()

    def test_project_resolver_canonicalizes_temporary_alias_before_evidence_read(self) -> None:
        temporary_root = Path(self.case.repo.temporary.name)
        requested = temporary_root / self.case.root.name
        resolved = ProjectResolver([temporary_root]).open(requested)
        self.assertEqual(self.case.root.resolve(strict=True), resolved.root)
        payload, digest = _read_active_phase_evidence(
            resolved.root,
            resolved.root / ".cw/runtime/READY_FOR_REVIEW.json",
        )
        self.assertEqual(self.case.phase_id, payload["phase"])
        self.assertRegex(digest, r"^sha256:[0-9a-f]{64}$")

    def test_windows_path_snapshot_uses_file_index_size_and_mtime(self) -> None:
        expected = (7, 42, 100, 200, 300)
        observed = SimpleNamespace(
            st_dev=7, st_ino=42, st_size=100, st_mtime_ns=200, st_ctime_ns=999,
        )
        with patch("cw.core.plan_amendment.os.name", "nt"):
            self.assertTrue(_path_snapshot_matches(observed, expected))
            self.assertFalse(
                _path_snapshot_matches(
                    SimpleNamespace(
                        st_dev=7, st_ino=42, st_size=100, st_mtime_ns=201, st_ctime_ns=999,
                    ),
                    expected,
                )
            )
            with self.assertRaises(CwError):
                _path_snapshot_matches(
                    SimpleNamespace(
                        st_dev=7, st_ino=0, st_size=100, st_mtime_ns=200, st_ctime_ns=999,
                    ),
                    expected,
                )

    def tree(self) -> dict[str, bytes]:
        return {
            path.relative_to(self.case.root).as_posix(): path.read_bytes()
            for path in self.case.root.rglob("*")
            if path.is_file() and not path.is_symlink() and ".git" not in path.parts
        }

    def filesystem_inventory(self) -> tuple[dict[str, tuple[int, int, int, str | None]], str, str, str]:
        inventory: dict[str, tuple[int, int, int, str | None]] = {}
        for path in sorted(self.case.root.rglob("*")):
            if ".git" in path.parts:
                continue
            metadata = path.lstat()
            digest = sha256_file(path) if path.is_file() and not path.is_symlink() else None
            inventory[path.relative_to(self.case.root).as_posix()] = (
                stat.S_IFMT(metadata.st_mode) | stat.S_IMODE(metadata.st_mode),
                metadata.st_size,
                metadata.st_mtime_ns,
                digest,
            )
        status = subprocess.run(
            ["git", "status", "--porcelain=v1"], cwd=self.case.root,
            text=True, capture_output=True, check=True,
        ).stdout
        head_result = subprocess.run(
            ["git", "rev-parse", "--verify", "HEAD"], cwd=self.case.root,
            text=True, capture_output=True, check=False,
        )
        head = head_result.stdout.strip() if head_result.returncode == 0 else "UNBORN"
        index = subprocess.run(
            ["git", "ls-files", "--stage"], cwd=self.case.root,
            text=True, capture_output=True, check=True,
        ).stdout
        return inventory, status, head, index

    def test_generic_active_amendment_preserves_contract_and_supersedes_evidence(self) -> None:
        before_contract = contract_hash(load_workflow(self.case.root).completion_target) if load_workflow(self.case.root).completion_target else None
        original = {
            path.relative_to(self.case.root).as_posix(): path.read_bytes()
            for path in [
                self.case.root / ".cw/runtime/READY_FOR_REVIEW.json",
                *sorted((self.case.root / ".cw/reviews").glob("*.json")),
                *sorted((self.case.root / ".cw/validation").glob("*.json")),
            ]
        }
        output = self.case.apply()
        workflow = load_workflow(self.case.root)
        state = load_state(self.case.root)
        self.assertEqual([self.case.addition], output["added_artifacts"])
        self.assertEqual([], output["removed_artifacts"])
        self.assertEqual([], output["other_changes"])
        self.assertEqual("PLAN_PROPOSED", state["status"])
        self.assertEqual("PROPOSED", workflow.status)
        self.assertFalse(output["automatic_approval"])
        self.assertEqual(before_contract, contract_hash(workflow.completion_target) if workflow.completion_target else None)
        self.assertIn(self.case.addition, workflow.phase(self.case.phase_id).artifacts)
        self.assertFalse((self.case.root / ".cw/runtime/READY_FOR_REVIEW.json").exists())
        self.assertEqual([], list((self.case.root / ".cw/reviews").glob("*.json")))
        backup = self.case.root / output["backup"]
        for reference, content in original.items():
            self.assertEqual(content, (backup / reference.removeprefix(".cw/")).read_bytes())
        self.assertEqual(5, audit_evidence_supersessions(self.case.root, workflow, state))
        self.assertEqual(5, len(list((self.case.root / ".cw/evidence-supersessions").glob("*.json"))))
        validate_state(self.case.root, state, workflow)

    @unittest.skipIf(os.name == "nt", "directory-descriptor race is exercised by the Windows path-fallback test")
    def test_active_amendment_rejects_readiness_symlink_swap_at_open(self) -> None:
        target = self.case.root / ".cw/runtime/READY_FOR_REVIEW.json"
        external = self.case.root.parent / "external-readiness.json"
        external.write_bytes(target.read_bytes())
        previous_workflow = (self.case.root / ".codex/workflow/phases.yaml").read_bytes()
        previous_state = (self.case.root / ".cw/state.json").read_bytes()
        real_open = os.open
        swapped = False

        def replace_before_open(path, flags, mode=0o777, *, dir_fd=None):
            nonlocal swapped
            if path == target.name and dir_fd is not None and not swapped:
                target.unlink()
                target.symlink_to(external)
                swapped = True
            if dir_fd is None:
                return real_open(path, flags, mode)
            return real_open(path, flags, mode, dir_fd=dir_fd)

        with patch("cw.core.plan_amendment.os.open", side_effect=replace_before_open) as open_patch:
            supported_open = set(os.supports_dir_fd)
            supported_open.add(open_patch)
            with (
                patch("cw.core.plan_amendment.os.supports_dir_fd", supported_open),
                self.assertRaises(CwError) as raised,
            ):
                prepare_active_artifact_amendment(
                    self.case.root, self.case.phase_id, [self.case.addition],
                    self.case.workflow_sha, self.case.state_sha,
                    "Reject evidence replaced during secure inspection",
                )
        self.assertTrue(swapped)
        self.assertEqual(ErrorCode.SUPERSESSION_INVALID, raised.exception.code)
        self.assertEqual(previous_workflow, (self.case.root / ".codex/workflow/phases.yaml").read_bytes())
        self.assertEqual(previous_state, (self.case.root / ".cw/state.json").read_bytes())
        self.assertTrue(target.is_symlink())

    def test_active_amendment_rejects_boolean_readiness_schema_version(self) -> None:
        target = self.case.root / ".cw/runtime/READY_FOR_REVIEW.json"
        payload = json.loads(target.read_text(encoding="utf-8"))
        payload["schema_version"] = True
        atomic_json(target, payload)
        with self.assertRaises(CwError) as raised:
            prepare_active_artifact_amendment(
                self.case.root, self.case.phase_id, [self.case.addition],
                self.case.workflow_sha, self.case.state_sha,
                "Reject ambiguous boolean readiness schema version",
            )
        self.assertEqual(ErrorCode.SUPERSESSION_INVALID, raised.exception.code)

    @unittest.skipIf(os.name == "nt", "directory-descriptor race is exercised by the Windows path-fallback test")
    def test_active_amendment_rejects_readiness_path_replacement_after_open(self) -> None:
        target = self.case.root / ".cw/runtime/READY_FOR_REVIEW.json"
        external = self.case.root.parent / "external-readiness-after-open.json"
        external.write_bytes(target.read_bytes())
        real_open = os.open
        swapped = False

        def replace_after_open(path, flags, mode=0o777, *, dir_fd=None):
            nonlocal swapped
            if dir_fd is None:
                return real_open(path, flags, mode)
            descriptor = real_open(path, flags, mode, dir_fd=dir_fd)
            if path == target.name and not swapped:
                target.unlink()
                target.symlink_to(external)
                swapped = True
            return descriptor

        with patch("cw.core.plan_amendment.os.open", side_effect=replace_after_open) as open_patch:
            supported_open = set(os.supports_dir_fd)
            supported_open.add(open_patch)
            with (
                patch("cw.core.plan_amendment.os.supports_dir_fd", supported_open),
                self.assertRaises(CwError) as raised,
            ):
                prepare_active_artifact_amendment(
                    self.case.root, self.case.phase_id, [self.case.addition],
                    self.case.workflow_sha, self.case.state_sha,
                    "Reject evidence path replacement after secure open",
                )
        self.assertTrue(swapped)
        self.assertEqual(ErrorCode.SUPERSESSION_INVALID, raised.exception.code)
        self.assertTrue(target.is_symlink())

    def test_windows_evidence_fallback_checks_stable_path_identity(self) -> None:
        from cw.core.plan_amendment import _read_active_phase_evidence

        target = self.case.root / ".cw/runtime/READY_FOR_REVIEW.json"
        external = self.case.root.parent / "external-readiness-windows.json"
        external.write_bytes(target.read_bytes())
        real_open = os.open
        swapped = False

        def replace_before_open(path, flags, mode=0o777, *, dir_fd=None):
            nonlocal swapped
            if os.fspath(path) == os.fspath(target) and not swapped:
                target.unlink()
                shutil.copy2(external, target)
                swapped = True
            return real_open(path, flags, mode, **({"dir_fd": dir_fd} if dir_fd is not None else {}))

        with (
            patch("cw.core.plan_amendment.os.name", "nt"),
            patch("cw.core.plan_amendment.os.supports_dir_fd", set()),
            patch("cw.core.plan_amendment.os.open", side_effect=replace_before_open),
            self.assertRaises(CwError) as raised,
        ):
            _read_active_phase_evidence(self.case.root, target)
        self.assertTrue(swapped)
        self.assertEqual(ErrorCode.OPERATION_CONFLICT, raised.exception.code)

    def test_legacy_missing_supersessions_dry_run_is_mutation_free_and_apply_creates_it(self) -> None:
        self.case.close()
        self.case = ActiveArtifactRepo(
            legacy_missing_supersessions=True,
            legacy_missing_plan_revisions=True,
        )
        supersessions = self.case.root / ".cw/supersessions"
        plan_revisions = self.case.root / ".cw/plan-revisions"
        before = self.tree()
        output = prepare_active_artifact_amendment(
            self.case.root, self.case.phase_id, [self.case.addition],
            self.case.workflow_sha, self.case.state_sha,
            "Declare an existing omitted contract artifact",
        )
        self.assertEqual(before, self.tree())
        self.assertFalse(supersessions.exists())
        self.assertFalse(plan_revisions.exists())
        self.assertEqual([self.case.addition], output["added_artifacts"])
        self.assertEqual([], output["removed_artifacts"])
        self.assertEqual([], output["other_changes"])
        self.assertTrue(output["completion_contract_preserved"])
        applied = self.case.apply()
        self.assertTrue(supersessions.is_dir())
        self.assertFalse(supersessions.is_symlink())
        self.assertEqual([], list(supersessions.iterdir()))
        self.assertTrue(plan_revisions.is_dir())
        self.assertFalse(plan_revisions.is_symlink())
        self.assertEqual(2, len(list(plan_revisions.iterdir())))
        self.assertEqual("PLAN_PROPOSED", load_state(self.case.root)["status"])
        self.assertFalse(applied["automatic_approval"])

    def test_legacy_read_surfaces_are_byte_timestamp_and_git_exact(self) -> None:
        self.case.close()
        self.case = TempRepo(name="legacy-cw-0141-read-surfaces")
        state = load_state(self.case.root)
        state["created_with_cw_version"] = "0.14.1"
        state["active_plan_revision"] = None
        state["active_plan_revision_sha256"] = None
        state["superseded_plan_revisions"] = []
        save_state(self.case.root, state)
        shutil.rmtree(self.case.root / ".cw/supersessions")
        shutil.rmtree(self.case.root / ".cw/plan-revisions")
        before = self.filesystem_inventory()
        previous = Path.cwd()
        os.chdir(self.case.root)
        try:
            for command in (("status", "--json"), ("history", "--json")):
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(0, main(command))
            with (
                patch("cw.cli.commands.read.shutil.which", return_value="/fixture/bin/tool"),
                patch("cw.adapters.codex.CodexAdapter.smoke_test", return_value=None),
            ):
                output = io.StringIO()
                with redirect_stdout(output):
                    status = main(("doctor", "--reviewer", "--json"))
                diagnostic_path = self.case.root / ".cw/logs/last-error.json"
                diagnostic = (
                    json.loads(diagnostic_path.read_text(encoding="utf-8"))
                    if diagnostic_path.is_file()
                    else {}
                )
                self.assertEqual(
                    0,
                    status,
                    f"{output.getvalue()}\nsafe traceback: {diagnostic.get('safe_traceback')}\n"
                    f"Stop hook diagnostics: {_stop_hook_diagnostics(self.case.root)!r}",
                )
            from cw.core.audit import audit_history

            audit_history(self.case.root, load_workflow(self.case.root), load_state(self.case.root))
        finally:
            os.chdir(previous)
        self.assertEqual(before, self.filesystem_inventory())
        self.assertFalse((self.case.root / ".cw/supersessions").exists())
        self.assertFalse((self.case.root / ".cw/plan-revisions").exists())

    def test_legacy_missing_supersessions_rolls_back_to_absence_at_every_boundary(self) -> None:
        stages = (
            "supersession_directory_created", "plan_revision_directory_created", "old_revision_persisted",
            "new_revision_persisted", "operation_record_persisted",
            "supersessions_persisted", "active_evidence_removed",
            "workflow_activated", "state_activated", "audit_completed",
        )
        for stage in stages:
            with self.subTest(stage=stage):
                case = ActiveArtifactRepo(
                    legacy_missing_supersessions=True,
                    legacy_missing_plan_revisions=True,
                )
                before_workflow = (case.root / ".codex/workflow/phases.yaml").read_bytes()
                before_state = (case.root / ".cw/state.json").read_bytes()
                def fail(name: str, expected_stage: str = stage) -> None:
                    if name == expected_stage:
                        raise RuntimeError(expected_stage)
                try:
                    with self.assertRaises(CwError):
                        case.apply(failure_injector=fail)
                    self.assertFalse((case.root / ".cw/supersessions").exists())
                    self.assertFalse((case.root / ".cw/plan-revisions").exists())
                    self.assertEqual(before_workflow, (case.root / ".codex/workflow/phases.yaml").read_bytes())
                    self.assertEqual(before_state, (case.root / ".cw/state.json").read_bytes())
                    self.assertFalse((case.root / TRANSACTION).exists())
                finally:
                    case.close()

    def test_dry_run_is_byte_exact_mutation_free_and_reports_both_cas_hashes(self) -> None:
        before = self.tree()
        output = prepare_active_artifact_amendment(
            self.case.root, self.case.phase_id, [self.case.addition],
            self.case.workflow_sha, self.case.state_sha,
            "Declare an existing omitted contract artifact",
        )
        self.assertEqual(before, self.tree())
        self.assertTrue(output["dry_run"])
        self.assertEqual(self.case.workflow_sha, output["expected_workflow_sha256"])
        self.assertEqual(self.case.state_sha, output["expected_state_sha256"])
        self.assertEqual("ADD_PHASE_ARTIFACT", output["operation"])

    def test_repeated_additions_are_explicit_and_case_collisions_fail(self) -> None:
        second = self.case.root / "tests/Fixtures/Contracts/second.graphql"
        second.write_text("type Mutation { example: Boolean! }\n", encoding="utf-8")
        output = prepare_active_artifact_amendment(
            self.case.root, self.case.phase_id, [self.case.addition, second.relative_to(self.case.root).as_posix()],
            self.case.workflow_sha, self.case.state_sha, "Declare both contract artifacts",
        )
        self.assertEqual(2, len(output["added_artifacts"]))
        with self.assertRaises(CwError) as raised:
            prepare_active_artifact_amendment(
                self.case.root, self.case.phase_id, [self.case.addition, self.case.addition.upper()],
                self.case.workflow_sha, self.case.state_sha, "Collision",
            )
        self.assertEqual(ErrorCode.INVALID_ARTIFACT, raised.exception.code)

    def test_workflow_and_state_compare_and_swap_fail_separately(self) -> None:
        with self.assertRaises(CwError) as workflow_error:
            prepare_active_artifact_amendment(
                self.case.root, self.case.phase_id, [self.case.addition], "0" * 64,
                self.case.state_sha, "Stale workflow",
            )
        self.assertEqual(ErrorCode.STALE_WORKFLOW_SHA, workflow_error.exception.code)
        with self.assertRaises(CwError) as state_error:
            prepare_active_artifact_amendment(
                self.case.root, self.case.phase_id, [self.case.addition], self.case.workflow_sha,
                "0" * 64, "Stale state",
            )
        self.assertEqual(ErrorCode.STALE_STATE_SHA, state_error.exception.code)

    def test_invalid_paths_phase_and_completed_gate_fail_closed(self) -> None:
        invalid = ("../escape", "/tmp/absolute", "C:/windows", ".cw/state.json", "", "docs\\phase.md")
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(CwError) as raised:
                prepare_active_artifact_amendment(
                    self.case.root, self.case.phase_id, [value], self.case.workflow_sha,
                    self.case.state_sha, "Reject unsafe path",
                )
            self.assertEqual(ErrorCode.INVALID_ARTIFACT, raised.exception.code)
        with self.assertRaises(CwError):
            prepare_active_artifact_amendment(
                self.case.root, "02-phase-2", [self.case.addition], self.case.workflow_sha,
                self.case.state_sha, "Wrong phase",
            )

    def test_missing_outside_review_path_symlink_and_hardlink_are_rejected(self) -> None:
        outside = self.case.root / "outside.txt"
        outside.write_text("outside\n", encoding="utf-8")
        symlink = self.case.root / "tests/Fixtures/Contracts/link.graphql"
        hardlink = self.case.root / "tests/Fixtures/Contracts/hard.graphql"
        try:
            symlink.symlink_to(self.case.root / self.case.addition)
            os.link(self.case.root / self.case.addition, hardlink)
        except OSError:
            self.skipTest("links unavailable on this platform")
        for value in ("missing.graphql", "outside.txt", symlink.relative_to(self.case.root).as_posix(), hardlink.relative_to(self.case.root).as_posix()):
            with self.subTest(value=value), self.assertRaises(CwError) as raised:
                prepare_active_artifact_amendment(
                    self.case.root, self.case.phase_id, [value], self.case.workflow_sha,
                    self.case.state_sha, "Reject invalid artifact",
                )
            self.assertEqual(ErrorCode.INVALID_ARTIFACT, raised.exception.code)

    def test_exact_replay_is_idempotent_and_different_payload_conflicts(self) -> None:
        workflow_sha, state_sha = self.case.workflow_sha, self.case.state_sha
        first = apply_active_artifact_amendment(
            self.case.root, self.case.phase_id, [self.case.addition], workflow_sha,
            state_sha, "Declare an existing omitted contract artifact",
        )
        replay = apply_active_artifact_amendment(
            self.case.root, self.case.phase_id, [self.case.addition], workflow_sha,
            state_sha, "Declare an existing omitted contract artifact",
        )
        self.assertFalse(first.get("idempotent_replay", False))
        self.assertTrue(replay["idempotent_replay"])
        with self.assertRaises(CwError) as raised:
            apply_active_artifact_amendment(
                self.case.root, self.case.phase_id, [self.case.addition], workflow_sha,
                state_sha, "Different reason",
            )
        self.assertIn(raised.exception.code, {ErrorCode.STALE_WORKFLOW_SHA, ErrorCode.OPERATION_CONFLICT})

    def test_failures_at_every_write_boundary_restore_original_bytes(self) -> None:
        stages = (
            "old_revision_persisted", "new_revision_persisted", "operation_record_persisted",
            "supersessions_persisted", "active_evidence_removed", "workflow_activated",
            "state_activated", "audit_completed",
        )
        for stage in stages:
            with self.subTest(stage=stage):
                case = ActiveArtifactRepo()
                before_workflow = (case.root / ".codex/workflow/phases.yaml").read_bytes()
                before_state = (case.root / ".cw/state.json").read_bytes()
                before_evidence = {
                    path.relative_to(case.root).as_posix(): path.read_bytes()
                    for path in [
                        case.root / ".cw/runtime/READY_FOR_REVIEW.json",
                        *sorted((case.root / ".cw/reviews").glob("*.json")),
                        *sorted((case.root / ".cw/validation").glob("*.json")),
                    ]
                }
                def fail(name: str, expected_stage: str = stage) -> None:
                    if name == expected_stage:
                        raise RuntimeError(expected_stage)
                try:
                    with self.assertRaises(CwError):
                        case.apply(failure_injector=fail)
                    self.assertEqual(before_workflow, (case.root / ".codex/workflow/phases.yaml").read_bytes())
                    self.assertEqual(before_state, (case.root / ".cw/state.json").read_bytes())
                    for reference, content in before_evidence.items():
                        self.assertEqual(content, (case.root / reference).read_bytes())
                    self.assertFalse((case.root / TRANSACTION).exists())
                finally:
                    case.close()

    def test_cli_dry_run_and_confirmed_noninteractive_apply(self) -> None:
        previous = Path.cwd()
        os.chdir(self.case.root)
        try:
            before = (
                (self.case.root / ".codex/workflow/phases.yaml").read_bytes(),
                (self.case.root / ".cw/state.json").read_bytes(),
            )
            dry = io.StringIO()
            with redirect_stdout(dry):
                self.assertEqual(0, main((
                    "plan", "amend", "--phase", self.case.phase_id,
                    "--add-artifact", self.case.addition,
                    "--expected-workflow-sha256", self.case.workflow_sha,
                    "--expected-state-sha256", self.case.state_sha,
                    "--reason", "Declare omitted artifact", "--dry-run", "--llm",
                )))
            envelope = json.loads(dry.getvalue())
            self.assertEqual("cw.output.v1", envelope["schema"])
            self.assertFalse(envelope["changed"])
            payload = envelope["data"]
            self.assertTrue(payload["dry_run"])
            self.assertEqual(before, (
                (self.case.root / ".codex/workflow/phases.yaml").read_bytes(),
                (self.case.root / ".cw/state.json").read_bytes(),
            ))
            applied = io.StringIO()
            with redirect_stdout(applied):
                self.assertEqual(0, main((
                    "plan", "amend", "--phase", self.case.phase_id,
                    "--add-artifact", self.case.addition,
                    "--expected-workflow-sha256", self.case.workflow_sha,
                    "--expected-state-sha256", self.case.state_sha,
                    "--reason", "Declare omitted artifact", "--apply", "--yes",
                    "--non-interactive", "--llm",
                )))
            applied_payload = json.loads(applied.getvalue())
            self.assertTrue(applied_payload["changed"])
            self.assertEqual("PLAN_PROPOSED", applied_payload["data"]["status"])
        finally:
            os.chdir(previous)

    def test_noninteractive_apply_without_yes_is_rejected_without_mutation(self) -> None:
        before = (
            (self.case.root / ".codex/workflow/phases.yaml").read_bytes(),
            (self.case.root / ".cw/state.json").read_bytes(),
        )
        previous = Path.cwd()
        os.chdir(self.case.root)
        try:
            self.assertEqual(3, main((
                "plan", "amend", "--phase", self.case.phase_id,
                "--add-artifact", self.case.addition,
                "--expected-workflow-sha256", self.case.workflow_sha,
                "--expected-state-sha256", self.case.state_sha,
                "--reason", "Declare omitted artifact", "--apply", "--non-interactive",
            )))
        finally:
            os.chdir(previous)
        self.assertEqual(before, (
            (self.case.root / ".codex/workflow/phases.yaml").read_bytes(),
            (self.case.root / ".cw/state.json").read_bytes(),
        ))

    def test_sanitized_moloni_shaped_regression_has_no_special_behavior(self) -> None:
        self.case.close()
        self.case = ActiveArtifactRepo(
            phase_id="01-provider-contract-baseline-and-billing-intent-adr",
            addition="tests/Fixtures/Contracts/moloni-on-schema-2026-08-21.graphql",
            legacy_missing_supersessions=True,
        )
        before = self.tree()
        preview = prepare_active_artifact_amendment(
            self.case.root, self.case.phase_id, [self.case.addition],
            self.case.workflow_sha, self.case.state_sha,
            "Declare an existing omitted contract artifact",
        )
        self.assertEqual(before, self.tree())
        self.assertFalse((self.case.root / ".cw/supersessions").exists())
        self.assertEqual(1, len(preview["added_artifacts"]))
        output = self.case.apply()
        self.assertEqual(1, len(output["added_artifacts"]))
        self.assertEqual([], output["removed_artifacts"])
        self.assertEqual([], output["other_changes"])
        self.assertTrue(output["completion_contract_preserved"])
        self.assertEqual("PLAN_PROPOSED", load_state(self.case.root)["status"])

    def test_previous_phase_gate_and_review_are_preserved_byte_for_byte(self) -> None:
        repo = TempRepo(name="previous-phase-history", phases=2)
        try:
            repo.artifact(1)
            repo.ready(1)
            run_review(repo.root, repo.workflow, repo.workflow.phases[0], repo.state(), FakeAdapter(result(1)))
            repo.workflow = load_workflow(repo.root)
            repo.artifact(2)
            addition = repo.root / "docs/phase-2-contract.graphql"
            addition.write_text("type Query { preserved: Boolean! }\n", encoding="utf-8")
            gate = repo.root / ".cw/gates/01-phase-1.approved.json"
            review = next((repo.root / ".cw/reviews").glob("01-phase-1-*.json"))
            before = (gate.read_bytes(), review.read_bytes())
            output = apply_active_artifact_amendment(
                repo.root, "02-phase-2", ["docs/phase-2-contract.graphql"],
                workflow_hash(repo.root / ".codex/workflow/phases.yaml"),
                sha256_file(repo.root / ".cw/state.json"),
                "Declare existing Phase 2 contract artifact",
            )
            self.assertEqual(before, (gate.read_bytes(), review.read_bytes()))
            self.assertEqual([], output["removed_artifacts"])
            validate_state(repo.root, load_state(repo.root), load_workflow(repo.root))
        finally:
            repo.close()

    def test_live_session_and_concurrent_operation_lock_are_rejected(self) -> None:
        session = {
            "schema_version": 1,
            "session_id": "0" * 32,
            "workflow": "generic-marketplace-bridge",
            "phase": self.case.phase_id,
            "status": "ACTIVE",
            "started_at": "2026-08-21T12:00:00Z",
            "owner_pid": os.getpid(),
        }
        atomic_json(self.case.root / ".cw/runtime/implementer-session.json", session)
        with self.assertRaises(CwError) as active:
            prepare_active_artifact_amendment(
                self.case.root, self.case.phase_id, [self.case.addition],
                self.case.workflow_sha, self.case.state_sha, "Blocked by live process",
            )
        self.assertEqual(ErrorCode.LOCKED, active.exception.code)
        (self.case.root / ".cw/runtime/implementer-session.json").unlink()
        with operation_lock(self.case.root, "other-operation"), self.assertRaises(CwError) as locked:
            self.case.apply()
        self.assertEqual(ErrorCode.LOCKED, locked.exception.code)

    def test_artifact_toctou_change_aborts_before_journal(self) -> None:
        from cw.core import plan_amendment

        original = plan_amendment._artifact_path
        calls = 0
        def replace_on_second(root: Path, value: str):
            nonlocal calls
            calls += 1
            if calls == 2:
                (root / value).write_text("changed during apply\n", encoding="utf-8")
            return original(root, value)
        workflow_before = (self.case.root / ".codex/workflow/phases.yaml").read_bytes()
        state_before = (self.case.root / ".cw/state.json").read_bytes()
        with patch("cw.core.plan_amendment._artifact_path", side_effect=replace_on_second), self.assertRaises(CwError) as raised:
            self.case.apply()
        self.assertEqual(ErrorCode.OPERATION_CONFLICT, raised.exception.code)
        self.assertEqual(workflow_before, (self.case.root / ".codex/workflow/phases.yaml").read_bytes())
        self.assertEqual(state_before, (self.case.root / ".cw/state.json").read_bytes())
        self.assertFalse((self.case.root / TRANSACTION).exists())

    def test_command_is_not_registered_in_mcp_or_remote(self) -> None:
        repository = Path(__file__).parents[1]
        for relative in (
            "cw/adapters/mcp/server.py", "cw/adapters/mcp/runtime.py",
            "cw/remote/server.py", "cw/remote/agent.py",
        ):
            text = (repository / relative).read_text(encoding="utf-8")
            self.assertNotIn("cw_plan_amend", text)
            self.assertNotIn("plan.amend", text)

    def test_doctor_and_audit_are_clean_and_no_agent_is_invoked(self) -> None:
        with (
            patch("cw.cli.commands.lifecycle.Planner") as planner,
            patch("cw.cli.commands.lifecycle.CodexAdapter") as adapter,
            patch("cw.agents.reviewer.run_review") as reviewer,
            patch("cw.adapters.codex.CodexAdapter.run_implementer") as implementer,
        ):
            self.case.apply()
        planner.assert_not_called()
        adapter.assert_not_called()
        reviewer.assert_not_called()
        implementer.assert_not_called()
        workflow = load_workflow(self.case.root)
        state = load_state(self.case.root)
        from cw.core.audit import audit_history

        audit_history(self.case.root, workflow, state)
        previous = Path.cwd()
        os.chdir(self.case.root)
        output = io.StringIO()
        try:
            with (
                patch("cw.cli.commands.read.shutil.which", return_value="/fixture/bin/tool"),
                redirect_stdout(output),
            ):
                self.assertEqual(
                    0,
                    main(("doctor", "--json")),
                    f"Stop hook diagnostics: {_stop_hook_diagnostics(self.case.root)!r}",
                )
        finally:
            os.chdir(previous)
        self.assertEqual(0, json.loads(output.getvalue())["result"]["errors"])

    def test_new_human_plan_approval_is_required_and_remains_auditable(self) -> None:
        self.case.apply()
        amended_revision = load_state(self.case.root)["active_plan_revision"]
        previous = Path.cwd()
        os.chdir(self.case.root)
        try:
            self.assertEqual(0, main(("plan", "approve", "--json")))
        finally:
            os.chdir(previous)
        workflow = load_workflow(self.case.root)
        state = load_state(self.case.root)
        self.assertEqual("APPROVED", workflow.status)
        self.assertEqual("READY", state["status"])
        self.assertIn(amended_revision, state["superseded_plan_revisions"])
        from cw.core.audit import audit_history

        audit_history(self.case.root, workflow, state)


class ActiveReviewScopeAmendmentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.case = ActiveArtifactRepo()
        self.addition = "src/security/ipc.test.ts"
        path = self.case.root / self.addition
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("export const ipcBoundary = true;\n", encoding="utf-8")
        self.reason = "Declare the existing security contract file for this phase review."

    def tearDown(self) -> None:
        self.case.close()

    def error_state(self, *, code: str = "IMPLEMENTER_PROCESS_ERROR") -> None:
        state = load_state(self.case.root)
        state["status"] = WorkflowState.ERROR.value
        state["last_error"] = f"{code}: simulated interrupted implementation"
        state["infrastructure_error"] = {
            "error_code": code,
            "retryable": code == "IMPLEMENTER_PROCESS_ERROR",
            "operation": "implementation",
            "phase": self.case.phase_id,
            "occurred_at": "2026-12-19T10:00:00Z",
        }
        state.setdefault("history", []).append({
            "timestamp": "2026-12-19T10:00:00Z",
            "phase": self.case.phase_id,
            "action": "infrastructure_error",
            "error_code": code,
            "operation": "implementation",
        })
        save_state(self.case.root, state)

    def propose(self) -> dict[str, Any]:
        return create_active_review_scope_proposal(
            self.case.root,
            self.case.phase_id,
            [self.addition],
            [self.addition],
            {self.addition: "Implementation adds a test for the IPC boundary required by F1."},
            self.case.workflow_sha,
            self.case.state_sha,
            self.reason,
        )

    def authorize(self, proposal: dict[str, Any]) -> OperationContext:
        actor = Actor("local-operator", ActorOrigin.HUMAN_CLI, explicit_user_intent=True)
        grant = issue_user_authorization(
            action=ACTIVE_AMENDMENT_AUTHORIZATION,
            resource_id=proposal["proposal_sha256"],
            operation_id=proposal["proposal_id"],
            actor=actor,
        )
        return OperationContext(proposal["proposal_id"], actor, ACTIVE_AMENDMENT_AUTHORIZATION, grant)

    def test_amendment_repairs_uncovered_artifacts_across_later_phases(self) -> None:
        current_path = "src/security/current-phase-contract.ts"
        future_path = "src/security/future-phase-contract.ts"
        future_output = "artifacts/package.deb"
        current_file = self.case.root / current_path
        future_file = self.case.root / future_path
        current_file.parent.mkdir(parents=True, exist_ok=True)
        current_file.write_text("export const current = true;\n", encoding="utf-8")
        future_file.write_text("export const future = true;\n", encoding="utf-8")

        document = _read_document(self.case.root / ".codex/workflow/phases.yaml")
        target_artifacts_before = list(document["phases"][1]["artifacts"])
        document["phases"][0]["artifacts"].append(current_path)
        document["phases"][1]["artifacts"].extend([future_path, future_output])
        document["completion_target"]["requirements"] = [
            {
                "id": f"BLOCK-{index:02d}",
                "description": f"Blocking acceptance requirement {index}",
                "severity": "blocking",
                "evidence_expectations": [f"Verified requirement {index}"],
            }
            for index in range(1, 12)
        ]
        write_workflow(self.case.root / ".codex/workflow/phases.yaml", document)
        state = load_state(self.case.root)
        state["workflow_sha256"] = workflow_hash(self.case.root / ".codex/workflow/phases.yaml")
        state["status"] = WorkflowState.IN_PROGRESS.value
        save_state(self.case.root, state)
        fixture_workflow = load_workflow(self.case.root)
        for validation_path in (self.case.root / ".cw/validation").glob("*.json"):
            validation_path.unlink()
        for review_path in (self.case.root / ".cw/reviews").glob("*.json"):
            review = json.loads(review_path.read_text(encoding="utf-8"))
            review["artifact_hashes"] = artifact_hashes(
                self.case.root, fixture_workflow.phase(self.case.phase_id).artifacts,
            )
            atomic_json(review_path, review)

        workflow_path = self.case.root / ".codex/workflow/phases.yaml"
        state_path = self.case.root / ".cw/state.json"
        before_workflow = workflow_path.read_bytes()
        before_state = state_path.read_bytes()
        before_history = list(load_state(self.case.root)["history"])
        before_workflow_model = load_workflow(self.case.root)
        before_contract = contract_hash(before_workflow_model.completion_target)
        expected_criteria = [
            [criterion.id for criterion in phase.acceptance_criteria]
            for phase in before_workflow_model.phases
        ]

        output = io.StringIO()
        previous = Path.cwd()
        os.chdir(self.case.root)
        try:
            with redirect_stdout(output):
                result_code = main((
                    "plan", "amend", "--phase", self.case.phase_id,
                    "--add-review-path", current_path,
                    "--justification", f"{current_path}=Restore the missing F1 review coverage.",
                    "--cover-future-artifact", "02-phase-2", future_path,
                    "Restore exact F2 review coverage for this declared artifact.",
                    "--cover-future-artifact", "02-phase-2", future_output,
                    "Cover the declared F2 package output before it is built.",
                    "--cover-future-artifact", "02-phase-2", current_path,
                    "Review the F1-produced contract after its producing phase.",
                    "--expected-workflow-sha256", workflow_hash(workflow_path),
                    "--expected-state-sha256", sha256_file(state_path),
                    "--reason", "Restore globally complete declared-artifact review coverage.",
                    "--propose", "--llm",
                ))
            self.assertEqual(0, result_code, output.getvalue())
        finally:
            os.chdir(previous)
        proposal_summary = json.loads(output.getvalue())["data"]
        proposal = show_active_review_scope_proposal(self.case.root, proposal_summary["proposal_id"])

        self.assertEqual("PENDING", proposal["status"])
        self.assertEqual(3, proposal["schema_version"])
        self.assertEqual(before_workflow, workflow_path.read_bytes())
        self.assertEqual(before_state, state_path.read_bytes())
        self.assertEqual(3, len(proposal["future_artifact_review_paths"]))
        observations = {item["path"]: item["observed_sha256"] for item in proposal["future_artifact_review_paths"]}
        self.assertEqual(sha256_file(future_file), observations[future_path])
        self.assertIsNone(observations[future_output])
        cross_phase_reference = next(
            item for item in proposal["future_artifact_review_paths"] if item["path"] == current_path
        )
        self.assertEqual(self.case.phase_id, cross_phase_reference["producer_phase_id"])
        self.assertEqual(sha256_file(current_file), cross_phase_reference["observed_sha256"])

        from cw.core.plan_amendment import _active_scope_proposal_digest

        legacy_v2 = json.loads(
            (self.case.root / proposal_summary["proposal_reference"]).read_text(encoding="utf-8")
        )
        legacy_v2["schema_version"] = 2
        legacy_v2["future_artifact_review_paths"] = [
            {
                key: value
                for key, value in item.items()
                if key != "producer_phase_id"
            }
            for item in legacy_v2["future_artifact_review_paths"]
            if item["path"] == future_path
        ]
        legacy_v2["semantic_diff"]["future_phase_review_paths"] = [
            {"phase_id": "02-phase-2", "path": future_path},
        ]
        legacy_v2["proposal_sha256"] = _active_scope_proposal_digest(legacy_v2)
        legacy_v2["proposal_id"] = "pa-" + legacy_v2["proposal_sha256"].removeprefix("sha256:")
        legacy_path = self.case.root / ".cw/plan-amendment-proposals" / f"{legacy_v2['proposal_id']}.json"
        atomic_json(legacy_path, legacy_v2)
        self.assertEqual(
            "PENDING",
            show_active_review_scope_proposal(self.case.root, legacy_v2["proposal_id"])["status"],
        )

        original_future_bytes = future_file.read_bytes()
        invalid_future_requests = (
            ("01-phase-1", future_path, "Reject a current phase target."),
            ("02-phase-2", "src/security/not-declared.ts", "Reject a path absent from artifacts."),
        )
        for invalid_request in invalid_future_requests:
            with self.subTest(future_request=invalid_request), self.assertRaises(CwError):
                create_active_review_scope_proposal(
                    self.case.root, self.case.phase_id, [], [current_path],
                    {current_path: "Retain the current review addition."},
                    workflow_hash(workflow_path), sha256_file(state_path),
                    "Reject an ineligible later-phase reference.",
                    future_artifact_review_paths=[invalid_request],
                )

        from cw.core import plan_amendment

        original_state_reader = plan_amendment._declared_artifact_review_path_state
        calls = 0

        def mutate_future_during_apply(root: Path, value: str) -> str | None:
            nonlocal calls
            calls += 1
            if calls == 3:
                future_file.write_text("changed during apply\n", encoding="utf-8")
            return original_state_reader(root, value)

        with patch(
            "cw.core.plan_amendment._declared_artifact_review_path_state",
            side_effect=mutate_future_during_apply,
        ), self.assertRaises(CwError) as changed:
            apply_active_review_scope_amendment(
                self.case.root, proposal["proposal_id"], proposal["proposal_sha256"],
                self.authorize(proposal),
            )
        self.assertEqual(ErrorCode.OPERATION_CONFLICT, changed.exception.code)
        future_file.write_bytes(original_future_bytes)
        self.assertEqual(before_workflow, workflow_path.read_bytes())
        self.assertEqual(before_state, state_path.read_bytes())
        self.assertEqual("PENDING", show_active_review_scope_proposal(self.case.root, proposal["proposal_id"])["status"])

        def interrupt_after_activation(name: str) -> None:
            if name == "state_activated":
                raise RuntimeError("simulated interruption")

        with self.assertRaises(CwError):
            apply_active_review_scope_amendment(
                self.case.root, proposal["proposal_id"], proposal["proposal_sha256"],
                self.authorize(proposal), failure_injector=interrupt_after_activation,
            )
        self.assertEqual(before_workflow, workflow_path.read_bytes())
        self.assertEqual(before_state, state_path.read_bytes())
        self.assertEqual("PENDING", show_active_review_scope_proposal(self.case.root, proposal["proposal_id"])["status"])

        applied = apply_active_review_scope_amendment(
            self.case.root, proposal["proposal_id"], proposal["proposal_sha256"], self.authorize(proposal),
        )
        legacy_path.unlink()
        amended = load_workflow(self.case.root)
        amended_state = load_state(self.case.root)
        self.assertEqual("PLAN_PROPOSED", applied["status"])
        self.assertEqual("PLAN_PROPOSED", amended_state["status"])
        self.assertEqual("PROPOSED", amended.status)
        self.assertIn(current_path, amended.phase(self.case.phase_id).review_paths)
        self.assertIn(future_path, amended.phase("02-phase-2").review_paths)
        self.assertIn(future_output, amended.phase("02-phase-2").review_paths)
        self.assertIn(current_path, amended.phase("02-phase-2").review_paths)
        self.assertIn(current_path, amended.phase(self.case.phase_id).artifacts)
        self.assertNotIn(current_path, amended.phase("02-phase-2").artifacts)
        self.assertEqual(
            [*target_artifacts_before, future_path, future_output],
            list(amended.phase("02-phase-2").artifacts),
        )
        self.assertEqual(11, len(amended.completion_target.requirements))
        self.assertEqual(before_contract, contract_hash(amended.completion_target))
        self.assertEqual(expected_criteria, [
            [criterion.id for criterion in phase.acceptance_criteria]
            for phase in amended.phases
        ])
        self.assertEqual(
            sum(event.get("action") == "revision_required" for event in before_history),
            sum(event.get("action") == "revision_required" for event in amended_state["history"]),
        )
        self.assertFalse(any((self.case.root / ".cw/gates").glob("*.json")))

        amended_document = _read_document(workflow_path)
        amended_document["phases"][0]["review_paths"].append("vendor/**")
        amended_document["phases"][0]["review_content_policy"] = {
            "schema": "cw.review-content-policy.v1",
            "default": "individual",
            "rules": [{
                "review_path": "vendor/**",
                "mode": "governed-hierarchical",
                "reference_kind": "cargo-vendor",
            }],
        }
        input_path = self.case.root / "corrected-phases.yaml"
        input_path.write_text(json.dumps(amended_document), encoding="utf-8")
        after_active_workflow = workflow_path.read_bytes()
        after_active_state = state_path.read_bytes()
        revisions_before = sorted((self.case.root / ".cw/plan-revisions").glob("*.json"))

        def interrupt_after_revision_write(name: str) -> None:
            if name == "after_revision_write":
                raise RuntimeError("simulated revision-write interruption")

        with self.assertRaises(CwError):
            amend_plan(
                self.case.root, input_path.name, workflow_hash(workflow_path),
                failure_injector=interrupt_after_revision_write,
            )
        self.assertEqual(after_active_workflow, workflow_path.read_bytes())
        self.assertEqual(after_active_state, state_path.read_bytes())
        self.assertEqual(revisions_before, sorted((self.case.root / ".cw/plan-revisions").glob("*.json")))
        self.assertFalse((self.case.root / TRANSACTION).exists())
        previous = Path.cwd()
        os.chdir(self.case.root)
        try:
            amend_output = io.StringIO()
            with redirect_stdout(amend_output):
                amend_code = main((
                    "plan", "amend", "--file", input_path.name,
                    "--expected-workflow-sha256", workflow_hash(workflow_path), "--llm",
                ))
            self.assertEqual(0, amend_code, amend_output.getvalue())
        finally:
            os.chdir(previous)
        self.assertEqual("PLAN_PROPOSED", load_state(self.case.root)["status"])
        self.assertIn("vendor/**", load_workflow(self.case.root).phase(self.case.phase_id).review_paths)
        self.assertEqual(before_contract, contract_hash(load_workflow(self.case.root).completion_target))
        approved_plan_sha = workflow_hash(workflow_path)
        previous = Path.cwd()
        os.chdir(self.case.root)
        try:
            approval_output = io.StringIO()
            with redirect_stdout(approval_output):
                approval_code = main((
                    "plan", "approve", "--yes", "--expected-workflow-sha256", approved_plan_sha, "--llm",
                ))
            self.assertEqual(0, approval_code, approval_output.getvalue())
        finally:
            os.chdir(previous)
        self.assertEqual("APPROVED", load_workflow(self.case.root).status)

    def test_active_phase_can_reference_predecessor_artifact_without_ownership_transfer(self) -> None:
        from cw.core.gates import create_gate
        from cw.core.state import advance_after_approval

        repo = TempRepo(name="active-predecessor-review-reference", phases=2)
        try:
            root = repo.root
            predecessor_path = "contracts/predecessor-contract.json"
            predecessor_file = root / predecessor_path
            predecessor_file.parent.mkdir(parents=True)
            predecessor_file.write_text('{"contract": "v1"}\n', encoding="utf-8")

            document = _read_document(root / ".codex/workflow/phases.yaml")
            first = document["phases"][0]
            active = document["phases"][1]
            first["artifacts"].append(predecessor_path)
            first["review_paths"].append(predecessor_path)
            active["depends_on"] = [first["id"]]
            document["completion_target"] = {
                "id": "active-predecessor-review-reference",
                "name": "Controlled review reference",
                "description": "The reference remains read-only and preserves the contract.",
                "target_type": "controlled-pilot",
                "requirements": [{
                    "id": "CONTRACT_PRESERVED",
                    "description": "The original Completion Contract remains unchanged.",
                    "severity": "blocking",
                    "evidence_expectations": ["canonical contract hash"],
                }],
            }
            write_workflow(root / ".codex/workflow/phases.yaml", document)
            repo.workflow = load_workflow(root)
            state = load_state(root)
            state["workflow_sha256"] = workflow_hash(root / ".codex/workflow/phases.yaml")
            save_state(root, state)

            repo.artifact(1)
            first_review = repo.approved_review(1)
            first_gate = create_gate(root, repo.workflow, repo.workflow.phases[0], first_review)
            first_gate_bytes = first_gate.read_bytes()
            advance_after_approval(
                root, load_state(root), repo.workflow, repo.workflow.phases[0],
                first_gate.relative_to(root).as_posix(), attempt=1,
            )
            self.assertEqual(active["id"], load_state(root)["current_phase"])

            readiness = {
                "schema_version": 1,
                "phase": active["id"],
                "status": "READY_FOR_REVIEW",
                "artifacts": list(repo.workflow.phases[1].artifacts),
                "checks_executed": [],
                "session_id": "1" * 32,
            }
            readiness_path = root / ".cw/runtime/READY_FOR_REVIEW.json"
            atomic_json(readiness_path, readiness)
            workflow_path = root / ".codex/workflow/phases.yaml"
            state_path = root / ".cw/state.json"
            workflow_before = workflow_path.read_bytes()
            state_before = state_path.read_bytes()
            readiness_before = readiness_path.read_bytes()
            contract_before = contract_hash(repo.workflow.completion_target)  # type: ignore[arg-type]
            artifacts_before = [phase.artifacts for phase in repo.workflow.phases]
            first_review_paths_before = repo.workflow.phases[0].review_paths
            protected_metadata_before = {
                reference: (root / reference).read_bytes()
                for reference in (
                    ".codex/hooks.json",
                    ".codex/hooks/phase_gate.py",
                    ".codex/prompts/reviewer.md",
                    ".codex/schemas/phase-review.schema.json",
                    ".codex/schemas/ready-for-review.schema.json",
                )
            }
            history_before = list(load_state(root)["history"])
            request = [(
                active["id"], predecessor_path,
                "The active phase reads the exact contract produced by its dependency.",
            )]

            preview = prepare_active_review_scope_amendment(
                root, active["id"], [], [], {}, workflow_hash(workflow_path),
                sha256_file(state_path), "Review the predecessor-owned contract from the active phase.",
                future_artifact_review_paths=request,
            )
            self.assertTrue(preview["approval_required"])
            self.assertEqual(contract_before, preview["completion_contract_sha256"])
            self.assertEqual(workflow_before, workflow_path.read_bytes())
            self.assertEqual(state_before, state_path.read_bytes())
            self.assertEqual(readiness_before, readiness_path.read_bytes())
            for reference, content in protected_metadata_before.items():
                self.assertEqual(content, (root / reference).read_bytes())

            with self.assertRaises(CwError) as active_owner:
                create_active_review_scope_proposal(
                    root, active["id"], [], [], {}, workflow_hash(workflow_path),
                    sha256_file(state_path), "Reject self-owned future-reference syntax.",
                    future_artifact_review_paths=[(
                        active["id"], active["artifacts"][0],
                        "An active phase artifact does not use predecessor-reference semantics.",
                    )],
                )
            self.assertEqual(ErrorCode.FORBIDDEN_PLAN_CHANGE, active_owner.exception.code)

            proposal = create_active_review_scope_proposal(
                root, active["id"], [], [], {}, workflow_hash(workflow_path),
                sha256_file(state_path), "Review the predecessor-owned contract from the active phase.",
                future_artifact_review_paths=request,
            )
            self.assertEqual("PENDING", proposal["status"])
            self.assertEqual(3, proposal["schema_version"])
            self.assertEqual(
                [{
                    "phase_id": active["id"],
                    "producer_phase_id": first["id"],
                    "path": predecessor_path,
                    "justification": "The active phase reads the exact contract produced by its dependency.",
                    "observed_sha256": sha256_file(predecessor_file),
                }],
                proposal["future_artifact_review_paths"],
            )
            self.assertEqual([{
                "kind": "readiness",
                "path": ".cw/runtime/READY_FOR_REVIEW.json",
                "sha256": sha256_file(readiness_path),
            }], proposal["affected_evidence"])
            self.assertEqual(workflow_before, workflow_path.read_bytes())
            self.assertEqual(state_before, state_path.read_bytes())
            self.assertEqual(readiness_before, readiness_path.read_bytes())

            wrong_actor = Actor(
                "local-operator", ActorOrigin.HUMAN_CLI, explicit_user_intent=True,
            )
            wrong_grant = issue_user_authorization(
                action=ACTIVE_AMENDMENT_AUTHORIZATION,
                resource_id="sha256:" + "0" * 64,
                operation_id=proposal["proposal_id"],
                actor=wrong_actor,
            )
            wrong_context = OperationContext(
                proposal["proposal_id"], wrong_actor, ACTIVE_AMENDMENT_AUTHORIZATION, wrong_grant,
            )
            with self.assertRaises(CwError) as wrong_authorization:
                apply_active_review_scope_amendment(
                    root, proposal["proposal_id"], proposal["proposal_sha256"], wrong_context,
                )
            self.assertEqual(ErrorCode.AUTHORIZATION_REQUIRED, wrong_authorization.exception.code)

            predecessor_bytes = predecessor_file.read_bytes()
            predecessor_file.write_text('{"contract": "v2"}\n', encoding="utf-8")
            self.assertEqual(
                "STALE", show_active_review_scope_proposal(root, proposal["proposal_id"])["status"],
            )
            with self.assertRaises(CwError) as stale:
                apply_active_review_scope_amendment(
                    root, proposal["proposal_id"], proposal["proposal_sha256"], self.authorize(proposal),
                )
            self.assertIn(
                stale.exception.code,
                {ErrorCode.OPERATION_CONFLICT, ErrorCode.STATE_INCONSISTENT},
            )
            predecessor_file.write_bytes(predecessor_bytes)
            self.assertEqual(
                "PENDING", show_active_review_scope_proposal(root, proposal["proposal_id"])["status"],
            )

            applied = apply_active_review_scope_amendment(
                root, proposal["proposal_id"], proposal["proposal_sha256"], self.authorize(proposal),
            )
            amended = load_workflow(root)
            amended_state = load_state(root)
            self.assertEqual("PLAN_PROPOSED", applied["status"])
            self.assertEqual(WorkflowState.PLAN_PROPOSED.value, amended_state["status"])
            self.assertEqual("PROPOSED", amended.status)
            self.assertEqual(artifacts_before, [phase.artifacts for phase in amended.phases])
            self.assertEqual(first_review_paths_before, amended.phases[0].review_paths)
            self.assertIn(predecessor_path, amended.phases[1].review_paths)
            self.assertNotIn(predecessor_path, amended.phases[1].artifacts)
            self.assertEqual(contract_before, contract_hash(amended.completion_target))  # type: ignore[arg-type]
            self.assertEqual(
                history_before,
                [event for event in amended_state["history"] if event.get("action") != "phase_artifacts_amended"],
            )
            self.assertFalse(readiness_path.exists())
            self.assertEqual(first_gate_bytes, first_gate.read_bytes())
            backup_readiness = root / applied["backup"] / "runtime/READY_FOR_REVIEW.json"
            self.assertEqual(readiness_before, backup_readiness.read_bytes())
            for reference, content in protected_metadata_before.items():
                self.assertEqual(content, (root / reference).read_bytes())
            audit_evidence_supersessions(root, amended, amended_state)
            self.assertFalse(any((root / ".cw/gates").glob("02-phase-2.approved.json")))
            replay = apply_active_review_scope_amendment(
                root, proposal["proposal_id"], proposal["proposal_sha256"], self.authorize(proposal),
            )
            self.assertTrue(replay["idempotent_replay"])

            from cw.core.audit import audit_history

            recorded_amendment = next(
                event for event in amended_state["history"]
                if event.get("action") == "phase_artifacts_amended"
            )
            valid_future_reference = json.loads(
                json.dumps(recorded_amendment["future_artifact_review_paths"][0])
            )
            malformed_events = (
                ("added_review_paths", [{}]),
                ("future_artifact_review_paths", None),
                (
                    "future_artifact_review_paths",
                    [
                        valid_future_reference,
                        {
                            "phase_id": active["id"],
                            "producer_phase_id": first["id"],
                            "path": [],
                            "justification": "Malformed path must fail closed.",
                            "observed_sha256": None,
                        },
                    ],
                ),
            )
            for field, malformed_value in malformed_events:
                tampered_state = json.loads(json.dumps(amended_state))
                amendment_event = next(
                    event for event in tampered_state["history"]
                    if event.get("action") == "phase_artifacts_amended"
                )
                amendment_event[field] = malformed_value
                with (
                    self.subTest(field=field),
                    patch("cw.core.plan_amendment.verified_evidence_supersession_index", return_value={}),
                    self.assertRaises(CwError),
                ):
                    audit_history(root, amended, tampered_state)
        finally:
            repo.close()

    def test_error_proposal_is_persistent_but_does_not_change_active_plan_state_or_evidence(self) -> None:
        self.error_state()
        contract = contract_hash(load_workflow(self.case.root).completion_target)
        workflow_before = (self.case.root / ".codex/workflow/phases.yaml").read_bytes()
        state_before = (self.case.root / ".cw/state.json").read_bytes()
        evidence_before = {
            path.relative_to(self.case.root).as_posix(): path.read_bytes()
            for path in [
                self.case.root / ".cw/runtime/READY_FOR_REVIEW.json",
                *sorted((self.case.root / ".cw/reviews").glob("*.json")),
                *sorted((self.case.root / ".cw/validation").glob("*.json")),
            ]
        }
        proposal = self.propose()
        self.assertEqual("PENDING", proposal["status"])
        self.assertEqual("ERROR", proposal["expected_state"])
        self.assertEqual(1, len(proposal["added_artifacts"]))
        self.assertEqual(1, len(proposal["added_review_paths"]))
        self.assertEqual(contract, proposal["completion_contract_sha256"])
        self.assertEqual(workflow_before, (self.case.root / ".codex/workflow/phases.yaml").read_bytes())
        self.assertEqual(state_before, (self.case.root / ".cw/state.json").read_bytes())
        for reference, content in evidence_before.items():
            self.assertEqual(content, (self.case.root / reference).read_bytes())
        view = show_active_review_scope_proposal(self.case.root, proposal["proposal_id"])
        self.assertEqual(proposal["proposal_sha256"], view["proposal_sha256"])
        self.assertEqual("PENDING", view["status"])

    def test_cross_phase_review_rejects_missing_dependency_and_ambiguous_producer(self) -> None:
        from cw.core.plan_amendment import _declared_review_producer
        from cw.core.workflow import workflow_from_document

        path = "src/security/producer-contract.ts"
        for scenario in ("missing_dependency", "ambiguous_producer"):
            document = _read_document(self.case.root / ".codex/workflow/phases.yaml")
            document["phases"][0]["artifacts"].append(path)
            if scenario == "missing_dependency":
                document["phases"][1]["depends_on"] = []
            else:
                document["phases"][1]["artifacts"].append(path)
            workflow = workflow_from_document(self.case.root, document)

            with self.subTest(scenario=scenario), self.assertRaises(CwError) as rejected:
                _declared_review_producer(workflow, "02-phase-2", path)
            self.assertEqual(
                ErrorCode.FORBIDDEN_PLAN_CHANGE if scenario == "missing_dependency" else ErrorCode.INVALID_ARTIFACT,
                rejected.exception.code,
            )

    def test_cross_phase_review_accepts_transitive_declared_dependency(self) -> None:
        from cw.core.plan_amendment import _declared_review_producer
        from cw.core.workflow import workflow_from_document

        repo = TempRepo(name="transitive-review-reference", phases=3)
        try:
            path = "src/security/phase-one-output.ts"
            document = _read_document(repo.root / ".codex/workflow/phases.yaml")
            document["phases"][0]["artifacts"].append(path)
            workflow = workflow_from_document(repo.root, document)
            self.assertEqual(
                "01-phase-1",
                _declared_review_producer(workflow, "03-phase-3", path),
            )
        finally:
            repo.close()

    def test_cross_phase_reference_rejects_symlinked_producer_artifact(self) -> None:
        repo = TempRepo(name="cross-phase-symlink-review", phases=2)
        try:
            workflow_path = repo.root / ".codex/workflow/phases.yaml"
            state_path = repo.root / ".cw/state.json"
            document = _read_document(workflow_path)
            document["phases"][1]["review_paths"] = []
            write_workflow(workflow_path, document)
            state = load_state(repo.root)
            state["workflow_sha256"] = workflow_hash(workflow_path)
            save_state(repo.root, state)
            workflow_before = workflow_path.read_bytes()
            state_before = state_path.read_bytes()
            repo.artifact(1, "producer output\n")
            repo.artifact(2, "target output\n")
            source_path = repo.root / "docs/phase-1.md"
            target_path = repo.root / "docs/phase-2.md"
            source_bytes = source_path.read_bytes()

            proposal = create_active_review_scope_proposal(
                repo.root,
                "01-phase-1",
                [],
                [],
                {},
                workflow_hash(workflow_path),
                sha256_file(state_path),
                "Cover a declared output after its producer phase.",
                future_artifact_review_paths=[
                    ("02-phase-2", "docs/phase-1.md", "Review the producer phase output downstream."),
                    ("02-phase-2", "docs/phase-2.md", "Restore the target phase artifact coverage."),
                ],
            )
            actor = Actor("local-operator", ActorOrigin.HUMAN_CLI, explicit_user_intent=True)
            grant = issue_user_authorization(
                action=ACTIVE_AMENDMENT_AUTHORIZATION,
                resource_id=proposal["proposal_sha256"],
                operation_id=proposal["proposal_id"],
                actor=actor,
            )
            context = OperationContext(
                proposal["proposal_id"], actor, ACTIVE_AMENDMENT_AUTHORIZATION, grant,
            )
            try:
                source_path.unlink()
                source_path.symlink_to(target_path)
            except (NotImplementedError, OSError):
                source_path.write_bytes(source_bytes)
                self.skipTest("symlink creation is unavailable on this platform")
            try:
                with self.assertRaises(CwError) as linked:
                    apply_active_review_scope_amendment(
                        repo.root, proposal["proposal_id"], proposal["proposal_sha256"], context,
                    )
                self.assertEqual(ErrorCode.INVALID_ARTIFACT, linked.exception.code)
                self.assertEqual(workflow_before, workflow_path.read_bytes())
                self.assertEqual(state_before, state_path.read_bytes())
            finally:
                source_path.unlink()
                source_path.write_bytes(source_bytes)
        finally:
            repo.close()

    def test_protected_metadata_cannot_be_added_to_active_review_scope(self) -> None:
        for path in (".codex/workflow/phases.yaml", ".cw/state.json"):
            with self.subTest(path=path), self.assertRaises(CwError) as rejected:
                create_active_review_scope_proposal(
                    self.case.root, self.case.phase_id, [], [path], {path: "Protected metadata is never review scope."},
                    self.case.workflow_sha, self.case.state_sha,
                    "Reject protected metadata as a project review path.",
                )
            self.assertEqual(ErrorCode.INVALID_ARTIFACT, rejected.exception.code)

    def test_review_scope_apply_requires_exact_authorization_and_never_issues_gate(self) -> None:
        self.error_state()
        proposal = self.propose()
        with self.assertRaises(CwError) as missing:
            apply_active_review_scope_amendment(
                self.case.root, proposal["proposal_id"], proposal["proposal_sha256"], None,  # type: ignore[arg-type]
            )
        self.assertEqual(ErrorCode.AUTHORIZATION_REQUIRED, missing.exception.code)
        with self.assertRaises(CwError) as wrong_sha:
            apply_active_review_scope_amendment(
                self.case.root, proposal["proposal_id"], "sha256:" + "0" * 64, self.authorize(proposal),
            )
        self.assertEqual(ErrorCode.AUTHORIZATION_REQUIRED, wrong_sha.exception.code)
        mismatched_grant = self.authorize(proposal)
        other_actor = Actor("other-operator", ActorOrigin.HUMAN_CLI, explicit_user_intent=True)
        with self.assertRaises(CwError) as wrong_actor:
            apply_active_review_scope_amendment(
                self.case.root, proposal["proposal_id"], proposal["proposal_sha256"],
                OperationContext(
                    proposal["proposal_id"], other_actor, ACTIVE_AMENDMENT_AUTHORIZATION,
                    mismatched_grant.authorization,
                ),
            )
        self.assertEqual(ErrorCode.AUTHORIZATION_REQUIRED, wrong_actor.exception.code)
        before_contract = contract_hash(load_workflow(self.case.root).completion_target)
        result = apply_active_review_scope_amendment(
            self.case.root, proposal["proposal_id"], proposal["proposal_sha256"], self.authorize(proposal),
        )
        workflow = load_workflow(self.case.root)
        state = load_state(self.case.root)
        self.assertEqual("ADD_PHASE_REVIEW_SCOPE", result["operation"])
        self.assertEqual("PLAN_PROPOSED", state["status"])
        self.assertEqual("PROPOSED", workflow.status)
        self.assertEqual([self.addition], list(workflow.phase(self.case.phase_id).artifacts[-1:]))
        self.assertEqual([self.addition], list(workflow.phase(self.case.phase_id).review_paths[-1:]))
        self.assertEqual(before_contract, contract_hash(workflow.completion_target))
        self.assertFalse((self.case.root / ".cw/gates" / f"{self.case.phase_id}.approved.json").exists())
        self.assertNotIn("authorization", result)
        operation_record = json.loads(
            (self.case.root / ".cw/plan-amendments" / f"{proposal['proposal_id']}.json").read_text(encoding="utf-8")
        )
        self.assertEqual(ActorOrigin.HUMAN_CLI.value, operation_record["authorization"]["actor_origin"])
        from cw.core.audit import audit_history

        audit_history(self.case.root, workflow, state)
        operation_record["authorization"]["actor_id"] = "tampered-actor"
        atomic_json(
            self.case.root / ".cw/plan-amendments" / f"{proposal['proposal_id']}.json",
            operation_record,
        )
        with self.assertRaises(CwError):
            audit_history(self.case.root, workflow, state)

    def test_plan_revision_preserves_authorization_origin(self) -> None:
        proposal = self.propose()
        actor = Actor("chatgpt-operator", ActorOrigin.CHATGPT_APP, explicit_user_intent=True)
        grant = issue_user_authorization(
            action=ACTIVE_AMENDMENT_AUTHORIZATION,
            resource_id=proposal["proposal_sha256"],
            operation_id=proposal["proposal_id"],
            actor=actor,
        )
        result = apply_active_review_scope_amendment(
            self.case.root,
            proposal["proposal_id"],
            proposal["proposal_sha256"],
            OperationContext(proposal["proposal_id"], actor, ACTIVE_AMENDMENT_AUTHORIZATION, grant),
        )
        from cw.core.revisions import load_revision

        revision = load_revision(self.case.root, result["new_plan_revision"])
        self.assertEqual("chatgpt_app", revision["actor"]["origin"])
        self.assertEqual(actor.actor_id, revision["actor"]["actor_id"])

    def test_dry_run_and_proposal_query_are_read_only_public_contracts(self) -> None:
        previous = Path.cwd()
        os.chdir(self.case.root)
        try:
            plan_path = self.case.root / ".codex/workflow/phases.yaml"
            state_path = self.case.root / ".cw/state.json"
            before = (plan_path.read_bytes(), state_path.read_bytes())
            dry_output = io.StringIO()
            with redirect_stdout(dry_output):
                self.assertEqual(0, main((
                    "plan", "amend", "--phase", self.case.phase_id,
                    "--add-artifact", self.addition, "--add-review-path", self.addition,
                    "--justification", f"{self.addition}=Add the security test to review.",
                    "--expected-workflow-sha256", self.case.workflow_sha,
                    "--expected-state-sha256", self.case.state_sha,
                    "--reason", self.reason, "--dry-run", "--llm",
                )))
            dry = json.loads(dry_output.getvalue())
            self.assertFalse(dry["changed"])
            self.assertEqual(load_workflow(self.case.root).id, dry["data"]["workflow_id"])
            self.assertIn("impact", dry["data"])
            self.assertEqual(before, (plan_path.read_bytes(), state_path.read_bytes()))

            persisted_output = io.StringIO()
            with redirect_stdout(persisted_output):
                self.assertEqual(0, main((
                    "plan", "amend", "--phase", self.case.phase_id,
                    "--add-artifact", self.addition, "--add-review-path", self.addition,
                    "--justification", f"{self.addition}=Add the security test to review.",
                    "--expected-workflow-sha256", self.case.workflow_sha,
                    "--expected-state-sha256", self.case.state_sha,
                    "--reason", self.reason, "--propose", "--llm",
                )))
            persisted = json.loads(persisted_output.getvalue())
            self.assertTrue(persisted["changed"])
            self.assertEqual(before, (plan_path.read_bytes(), state_path.read_bytes()))
            proposal_id = persisted["data"]["proposal_id"]
            self.assertTrue(persisted["data"]["proposal_sha256"].startswith("sha256:"))

            query_output = io.StringIO()
            with redirect_stdout(query_output):
                self.assertEqual(0, main(("plan", "amend", "--proposal-id", proposal_id, "--llm")))
            query = json.loads(query_output.getvalue())
            self.assertFalse(query["changed"])
            self.assertEqual("PENDING", query["data"]["status"])
            self.assertEqual(before, (plan_path.read_bytes(), state_path.read_bytes()))
        finally:
            os.chdir(previous)

    def test_managed_run_blocks_proposal_creation(self) -> None:
        with patch(
            "cw.execution.runs.load_active_run",
            return_value={"supervisor_pid": 99999999, "process_pid": 99999999},
        ), self.assertRaises(CwError) as raised:
            self.propose()
        self.assertEqual(ErrorCode.TRANSACTION_RECOVERY_REQUIRED, raised.exception.code)

    def test_stale_cas_modified_proposal_and_unsafe_paths_fail_closed(self) -> None:
        proposal = self.propose()
        state = load_state(self.case.root)
        state["history"].append({
            "timestamp": "2026-12-19T10:01:00Z", "phase": self.case.phase_id,
            "action": "revision_required", "attempt": 4, "issues": ["new event"],
        })
        save_state(self.case.root, state)
        self.assertEqual("STALE", show_active_review_scope_proposal(self.case.root, proposal["proposal_id"])["status"])

        fresh_case = ActiveArtifactRepo()
        try:
            path = fresh_case.root / "src/security/ipc.test.ts"
            path.parent.mkdir(parents=True)
            path.write_text("test\n", encoding="utf-8")
            fresh = create_active_review_scope_proposal(
                fresh_case.root, fresh_case.phase_id, ["src/security/ipc.test.ts"],
                ["src/security/ipc.test.ts"],
                {"src/security/ipc.test.ts": "Add the boundary test to review."},
                fresh_case.workflow_sha, fresh_case.state_sha, "Expand review scope.",
            )
            path.write_text("changed after proposal\n", encoding="utf-8")
            self.assertEqual(
                "STALE",
                show_active_review_scope_proposal(fresh_case.root, fresh["proposal_id"])["status"],
            )
            path.write_text("test\n", encoding="utf-8")
            proposal_file = fresh_case.root / ".cw/plan-amendment-proposals" / f"{fresh['proposal_id']}.json"
            stored = json.loads(proposal_file.read_text(encoding="utf-8"))
            stored["reason"] = "tampered"
            proposal_file.write_text(json.dumps(stored), encoding="utf-8")
            with self.assertRaises(CwError) as tampered:
                show_active_review_scope_proposal(fresh_case.root, fresh["proposal_id"])
            self.assertEqual(ErrorCode.PLAN_AMEND_INTEGRITY_ERROR, tampered.exception.code)
        finally:
            fresh_case.close()

        for value in ("../escape", "/tmp/outside", ".cw/state.json", "src/**/all.ts"):
            with self.subTest(path=value), self.assertRaises(CwError):
                create_active_review_scope_proposal(
                    self.case.root, self.case.phase_id, [], [value], {value: "unsafe"},
                    self.case.workflow_sha, self.case.state_sha, "Reject unsafe path.",
                )
        with self.assertRaises(CwError) as malformed:
            create_active_review_scope_proposal(
                self.case.root, self.case.phase_id, [[]], [], {},
                self.case.workflow_sha, self.case.state_sha, "Reject malformed API input.",
            )  # type: ignore[list-item]
        self.assertEqual(ErrorCode.USAGE_ERROR, malformed.exception.code)

        symlink_target = self.case.root / "src/security/ipc.test.ts"
        symlink_target.parent.mkdir(parents=True, exist_ok=True)
        symlink_target.write_text("safe target\n", encoding="utf-8")
        symlink = self.case.root / "src/security/linked.test.ts"
        try:
            symlink.symlink_to(symlink_target.name)
        except (NotImplementedError, OSError):
            self.skipTest("symlink creation is unavailable on this platform")
        with self.assertRaises(CwError):
            create_active_review_scope_proposal(
                self.case.root, self.case.phase_id, [], ["src/security/linked.test.ts"],
                {"src/security/linked.test.ts": "Reject symlinked review paths."},
                self.case.workflow_sha, self.case.state_sha, "Reject linked paths.",
            )

    def test_non_retryable_error_is_not_an_authority_to_amend(self) -> None:
        self.error_state(code="PROTECTED_PATH_MODIFIED")
        with self.assertRaises(CwError) as raised:
            self.propose()
        self.assertEqual(ErrorCode.INVALID_STATE, raised.exception.code)

    def test_unfinished_or_mismatched_retry_history_does_not_authorize_amendment(self) -> None:
        self.error_state()
        state = load_state(self.case.root)
        state["history"].append({
            "timestamp": "2026-12-19T10:01:00Z",
            "phase": self.case.phase_id,
            "action": "retry_started",
            "retry_id": "a" * 32,
            "operation": "review",
        })
        save_state(self.case.root, state)
        with self.assertRaises(CwError) as raised:
            self.propose()
        self.assertEqual(ErrorCode.INVALID_STATE, raised.exception.code)

    def test_interrupted_application_restores_workflow_state_and_evidence(self) -> None:
        proposal = self.propose()
        workflow_before = (self.case.root / ".codex/workflow/phases.yaml").read_bytes()
        state_before = (self.case.root / ".cw/state.json").read_bytes()
        readiness_before = (self.case.root / ".cw/runtime/READY_FOR_REVIEW.json").read_bytes()

        def fail(name: str) -> None:
            if name == "state_activated":
                raise RuntimeError("fault injected after state write")

        with self.assertRaises(CwError):
            apply_active_review_scope_amendment(
                self.case.root, proposal["proposal_id"], proposal["proposal_sha256"],
                self.authorize(proposal), failure_injector=fail,
            )
        self.assertEqual(workflow_before, (self.case.root / ".codex/workflow/phases.yaml").read_bytes())
        self.assertEqual(state_before, (self.case.root / ".cw/state.json").read_bytes())
        self.assertEqual(readiness_before, (self.case.root / ".cw/runtime/READY_FOR_REVIEW.json").read_bytes())
        self.assertFalse((self.case.root / TRANSACTION).exists())
        self.assertEqual("PENDING", show_active_review_scope_proposal(self.case.root, proposal["proposal_id"])["status"])

    def test_scoped_file_change_during_apply_fails_before_transaction(self) -> None:
        proposal = self.propose()
        workflow_before = (self.case.root / ".codex/workflow/phases.yaml").read_bytes()
        state_before = (self.case.root / ".cw/state.json").read_bytes()
        from cw.core import plan_amendment

        original = plan_amendment._hash_scope_file
        calls = 0

        def mutate_before_recheck(root: Path, value: str, expected_identity=None) -> str:
            nonlocal calls
            calls += 1
            if calls == 2:
                (root / value).write_text("changed during apply\n", encoding="utf-8")
            return original(root, value, expected_identity)

        with patch("cw.core.plan_amendment._hash_scope_file", side_effect=mutate_before_recheck), self.assertRaises(CwError) as changed:
            apply_active_review_scope_amendment(
                self.case.root, proposal["proposal_id"], proposal["proposal_sha256"],
                self.authorize(proposal),
            )
        self.assertEqual(ErrorCode.OPERATION_CONFLICT, changed.exception.code)
        self.assertEqual(workflow_before, (self.case.root / ".codex/workflow/phases.yaml").read_bytes())
        self.assertEqual(state_before, (self.case.root / ".cw/state.json").read_bytes())
        self.assertFalse((self.case.root / TRANSACTION).exists())

    def test_durable_journal_recovers_after_commit_before_cleanup(self) -> None:
        proposal = self.propose()
        workflow_before = (self.case.root / ".codex/workflow/phases.yaml").read_bytes()
        state_before = (self.case.root / ".cw/state.json").read_bytes()
        evidence_before = {
            path.relative_to(self.case.root).as_posix(): path.read_bytes()
            for path in [
                self.case.root / ".cw/runtime/READY_FOR_REVIEW.json",
                *sorted((self.case.root / ".cw/reviews").glob("*.json")),
            ]
        }
        with patch("cw.core.plan_amendment._remove_transaction", side_effect=RuntimeError("simulated process loss")), self.assertRaises(RuntimeError):
            apply_active_review_scope_amendment(
                self.case.root, proposal["proposal_id"], proposal["proposal_sha256"],
                self.authorize(proposal),
            )
        self.assertTrue((self.case.root / TRANSACTION).is_file())
        self.assertEqual("PLAN_PROPOSED", load_state(self.case.root)["status"])
        self.assertTrue(recover_plan_amendment(self.case.root))
        self.assertFalse((self.case.root / TRANSACTION).exists())
        self.assertEqual(workflow_before, (self.case.root / ".codex/workflow/phases.yaml").read_bytes())
        self.assertEqual(state_before, (self.case.root / ".cw/state.json").read_bytes())
        for reference, content in evidence_before.items():
            self.assertEqual(content, (self.case.root / reference).read_bytes())
        self.assertEqual("PENDING", show_active_review_scope_proposal(self.case.root, proposal["proposal_id"])["status"])




if __name__ == "__main__":
    unittest.main()
