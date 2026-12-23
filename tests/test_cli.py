from __future__ import annotations

import io
import json
import os
import re
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from cw import __version__
from cw.adapters.codex import CodexResult
from cw.cli.main import _context, main
from cw.core.diagnostics import load_diagnostic
from cw.core.errors import CwError, ErrorCode
from cw.core.models import WorkflowState
from cw.core.state import save_state, transition
from cw.core.utils import atomic_json
from cw.execution.events import ExecutionEvent, ExecutionEventType, ExecutionState
from cw.execution.runs import RunRecorder, new_run_id
from cw.planning.planner import Planner
from cw.ui.console import Console
from tests.helpers import TempRepo, result

HAS_REMOTE_CRYPTO = __import__("importlib").util.find_spec("cryptography") is not None


class Tty(io.StringIO):
    def isatty(self): return True


class CliTests(unittest.TestCase):
    def setUp(self):
        self.repo = TempRepo()
        self.previous = Path.cwd()
        os.chdir(self.repo.root)

    def tearDown(self):
        os.chdir(self.previous)
        self.repo.close()

    def invoke(self, *args):
        stream = io.StringIO()
        with redirect_stdout(stream):
            code = main(args)
        return code, stream.getvalue()

    def test_status_healthy(self):
        code, output = self.invoke("status")
        self.assertEqual(0, code)
        self.assertIn("IN PROGRESS", output)
        self.assertIn("01  Phase 1", output)

    def test_candidate_scope_diagnostic_is_public_and_read_only(self):
        subprocess.run(["git", "-C", str(self.repo.root), "add", "-A"], check=True)
        subprocess.run(
            ["git", "-C", str(self.repo.root), "-c", "user.name=CW Fixture", "-c", "user.email=cw-fixture@example.invalid", "commit", "-qm", "fixture baseline"],
            check=True,
        )
        outside = self.repo.root / "src" / "unreviewed.py"
        outside.parent.mkdir()
        outside.write_text("unreviewed\n", encoding="utf-8")
        state_path = self.repo.root / ".cw/state.json"
        state_before = state_path.read_bytes()
        workflow_path = self.repo.root / ".codex/workflow/phases.yaml"
        workflow_before = workflow_path.read_bytes()

        code, output = self.invoke("candidate", "diagnose-scope", "--phase", self.repo.workflow.phases[0].id, "--json")

        self.assertEqual(0, code, output)
        payload = json.loads(output)
        self.assertEqual("diagnostic_only", payload["authority_effect"])
        self.assertEqual("src/unreviewed.py", payload["discrepancies"][0]["path"])
        self.assertFalse(payload["persisted"])
        self.assertEqual(state_before, state_path.read_bytes())
        self.assertEqual(workflow_before, workflow_path.read_bytes())
        self.assertFalse((self.repo.root / ".cw/scope-diagnostics").exists())

    def test_candidate_runtime_bind_dry_run_does_not_persist_proposal(self):
        hooks_path = self.repo.root / ".codex/hooks.json"
        document = json.loads(hooks_path.read_text(encoding="utf-8"))
        for group in document["hooks"]["Stop"]:
            for entry in group["hooks"]:
                if entry.get("type") == "command":
                    entry["command"] = "cw review --hook"
        hooks_path.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
        phase_gate = self.repo.root / ".codex/hooks/phase_gate.py"
        source = phase_gate.read_text(encoding="utf-8")
        source = re.sub(
            r"(?m)^CONTROLLER_COMMAND: list\[str\] = .+$",
            "CONTROLLER_COMMAND: list[str] = []",
            source,
            count=1,
        )
        phase_gate.write_text(source, encoding="utf-8")
        before = (hooks_path.read_bytes(), phase_gate.read_bytes())

        code, output = self.invoke("candidate", "runtime-bind", "--reason", "Pin the fixture runtime", "--dry-run", "--json")

        self.assertEqual(0, code, output)
        payload = json.loads(output)
        self.assertEqual("DRY_RUN", payload["status"])
        self.assertEqual("controller_binding_only", payload["authority_effect"])
        self.assertFalse(payload["persisted"])
        self.assertEqual(before, (hooks_path.read_bytes(), phase_gate.read_bytes()))
        self.assertFalse((self.repo.root / ".cw/runtime/runtime-binding-proposals").exists())

    def test_bounded_review_plan_requires_sha_bound_explicit_approval(self):
        from cw.core.state import load_state
        from cw.core.workflow import set_plan_status, workflow_hash, write_workflow

        workflow_path = self.repo.root / ".codex/workflow/phases.yaml"
        document = json.loads(workflow_path.read_text(encoding="utf-8"))
        phase = document["phases"][0]
        phase["review_paths"].append("vendor/**")
        phase["review_content_policy"] = {
            "schema": "cw.review-content-policy.v1",
            "default": "individual",
            "rules": [{
                "review_path": "vendor/**",
                "mode": "governed-hierarchical",
                "reference_kind": "cargo-vendor",
            }],
        }
        write_workflow(workflow_path, document)
        set_plan_status(self.repo.root, "PROPOSED")
        state = load_state(self.repo.root)
        state["status"] = "PLAN_PROPOSED"
        state["workflow_sha256"] = workflow_hash(workflow_path)
        save_state(self.repo.root, state)

        workflow_sha = workflow_hash(workflow_path)
        code, _ = self.invoke("plan", "approve", "--json")
        self.assertNotEqual(0, code)
        self.assertEqual("PLAN_PROPOSED", load_state(self.repo.root)["status"])
        approval_records = list((self.repo.root / ".cw/plan-approvals").glob("*.json"))
        self.assertEqual([], approval_records)

        code, _ = self.invoke(
            "plan", "approve", "--json", "--yes",
            "--expected-workflow-sha256", "sha256:" + "0" * 64,
        )
        self.assertNotEqual(0, code)
        self.assertEqual("PLAN_PROPOSED", load_state(self.repo.root)["status"])

        code, output = self.invoke(
            "plan", "approve", "--json", "--yes",
            "--expected-workflow-sha256", workflow_sha,
        )
        self.assertEqual(0, code, output)
        self.assertEqual("READY", load_state(self.repo.root)["status"])
        self.assertEqual({"status": "READY", "phases": len(self.repo.workflow.phases)}, json.loads(output))
        self.assertTrue((self.repo.root / ".cw/plan-approvals").is_dir())
        self.assertEqual(workflow_sha, load_state(self.repo.root)["history"][-1]["proposal_workflow_sha256"])

    def test_interactive_bounded_review_approval_displays_omitted_content_and_requires_exact_hash(self):
        from cw.core.state import load_state
        from cw.core.workflow import set_plan_status, workflow_hash, write_workflow

        workflow_path = self.repo.root / ".codex/workflow/phases.yaml"
        document = json.loads(workflow_path.read_text(encoding="utf-8"))
        phase = document["phases"][0]
        phase["review_paths"].append("vendor/**")
        phase["review_content_policy"] = {
            "schema": "cw.review-content-policy.v1",
            "default": "individual",
            "rules": [{
                "review_path": "vendor/**",
                "mode": "governed-hierarchical",
                "reference_kind": "cargo-vendor",
            }],
        }
        write_workflow(workflow_path, document)
        set_plan_status(self.repo.root, "PROPOSED")
        state = load_state(self.repo.root)
        state["status"] = "PLAN_PROPOSED"
        state["workflow_sha256"] = workflow_hash(workflow_path)
        save_state(self.repo.root, state)

        expected = workflow_hash(workflow_path)
        with patch("sys.stdin", Tty()), patch("builtins.input", return_value="sha256:" + "0" * 64):
            code, output = self.invoke("plan", "approve")
        self.assertNotEqual(0, code)
        self.assertIn("individual file contents are omitted from the Reviewer", output)
        self.assertEqual("PLAN_PROPOSED", load_state(self.repo.root)["status"])

        with patch("sys.stdin", Tty()), patch("builtins.input", return_value=expected):
            code, _ = self.invoke("plan", "approve")
        self.assertEqual(0, code)
        self.assertEqual("READY", load_state(self.repo.root)["status"])

    def test_bounded_review_approval_rejects_plan_change_after_confirmation(self):
        from cw.core.state import load_state
        from cw.core.workflow import (
            load_workflow_document_snapshot,
            set_plan_status,
            workflow_hash,
            write_workflow,
        )

        workflow_path = self.repo.root / ".codex/workflow/phases.yaml"
        document = json.loads(workflow_path.read_text(encoding="utf-8"))
        phase = document["phases"][0]
        phase["review_paths"].append("vendor/**")
        phase["review_content_policy"] = {
            "schema": "cw.review-content-policy.v1",
            "default": "individual",
            "rules": [{
                "review_path": "vendor/**",
                "mode": "governed-hierarchical",
                "reference_kind": "cargo-vendor",
            }],
        }
        write_workflow(workflow_path, document)
        set_plan_status(self.repo.root, "PROPOSED")
        state = load_state(self.repo.root)
        state["status"] = "PLAN_PROPOSED"
        state["workflow_sha256"] = workflow_hash(workflow_path)
        save_state(self.repo.root, state)
        expected = workflow_hash(workflow_path)

        original_snapshot = load_workflow_document_snapshot
        snapshot_calls = 0

        def mutate_before_confirmation_recheck(root):
            nonlocal snapshot_calls
            snapshot_calls += 1
            if snapshot_calls == 3:
                changed = json.loads(workflow_path.read_text(encoding="utf-8"))
                changed["phases"][0]["objective"] = "Changed after the operator confirmation"
                write_workflow(workflow_path, changed)
            return original_snapshot(root)

        with patch(
            "cw.cli.commands.lifecycle.load_workflow_document_snapshot",
            side_effect=mutate_before_confirmation_recheck,
        ):
            code, _ = self.invoke(
                "plan", "approve", "--json", "--yes",
                "--expected-workflow-sha256", expected,
            )
        self.assertNotEqual(0, code)
        self.assertEqual("PLAN_PROPOSED", load_state(self.repo.root)["status"])
        state = load_state(self.repo.root)
        self.assertFalse(any(
            item.get("action") == "plan_approved"
            for item in state.get("history", [])
            if isinstance(item, dict)
        ))
        approved_document = json.loads(workflow_path.read_text(encoding="utf-8"))
        self.assertEqual("Changed after the operator confirmation", approved_document["phases"][0]["objective"])
        self.assertEqual("PROPOSED", approved_document["workflow"]["status"])

    def test_status_readiness_distinguishes_marker_from_validation(self):
        from cw.checks.verification import VerificationExecutor

        artifact = self.repo.artifact()
        artifact_before = artifact.read_bytes()
        self.repo.ready()
        code, output = self.invoke("status", "--json")
        self.assertEqual(0, code)
        status = json.loads(output)
        self.assertTrue(status["ready"])
        self.assertEqual({
            "marker_present": True,
            "validity": "UNKNOWN",
            "checked": False,
            "reason_code": "DETERMINISTIC_VALIDATION_PENDING",
        }, status["readiness"])
        code, output = self.invoke("status", "--output=json")
        self.assertEqual(0, code)
        envelope = json.loads(output)
        self.assertEqual("UNKNOWN", envelope["data"]["readiness"]["validity"])

        phase = self.repo.workflow.phases[0]
        validation = VerificationExecutor().execute(self.repo.root, self.repo.workflow, phase)
        self.assertTrue(validation.passed, (validation.errors, validation.checks))
        marker = self.repo.root / ".cw/runtime/READY_FOR_REVIEW.json"
        manifest = json.loads(marker.read_text(encoding="utf-8"))
        manifest["verification_receipt"] = validation.receipt
        atomic_json(marker, manifest)
        with patch("cw.checks.verification.VerificationExecutor.execute", side_effect=AssertionError):
            code, output = self.invoke("status", "--json")
            self.assertEqual(0, code)
            self.assertEqual("VALID", json.loads(output)["readiness"]["validity"])

            with patch(
                "cw.checks.verification.artifact_hashes",
                side_effect=OSError("artifact storage unavailable"),
            ):
                code, output = self.invoke("status", "--json")
                self.assertEqual(0, code)
                readiness = json.loads(output)["readiness"]
                self.assertEqual("UNKNOWN", readiness["validity"])
                self.assertEqual("READINESS_EVIDENCE_UNAVAILABLE", readiness["reason_code"])

            artifact.write_text("changed after validation\n", encoding="utf-8")
            code, output = self.invoke("status", "--json")
            self.assertEqual(0, code)
            self.assertEqual("STALE", json.loads(output)["readiness"]["validity"])

            artifact.unlink()
            code, output = self.invoke("status", "--json")
            self.assertEqual(0, code)
            readiness = json.loads(output)["readiness"]
            self.assertEqual("STALE", readiness["validity"])
            self.assertEqual("ARTIFACT_MISSING", readiness["reason_code"])

            artifact.write_bytes(artifact_before)
            marker.write_text("{\"unexpected\":true}\n", encoding="utf-8")
            code, output = self.invoke("status", "--json")
            self.assertIn(code, {0, 1})
            self.assertEqual("INCOMPATIBLE", json.loads(output)["readiness"]["validity"])

    def test_default_command_is_start(self):
        def implement(*_args, **_kwargs):
            self.repo.artifact(); self.repo.ready(); return 0

        with patch("cw.cli.main.CodexAdapter.run_implementer", side_effect=implement) as implementer:
            code, output = self.invoke()
        self.assertEqual(0, code)
        self.assertIn("Phase 1", output)
        implementer.assert_called_once()

    def test_start_passes_effective_network_policy(self):
        (self.repo.root / ".cw/config.toml").write_text("allow_network = true\n", encoding="utf-8")
        def implement(*_args, **_kwargs):
            self.repo.artifact(); self.repo.ready(); return 0

        with patch("cw.cli.main.CodexAdapter.run_implementer", side_effect=implement) as implementer:
            code, _ = self.invoke("start")
        self.assertEqual(0, code)
        self.assertTrue(implementer.call_args.kwargs["allow_network"])

    def test_start_allows_review_and_gate_created_by_hook(self):
        def implement(root, prompt, **kwargs):
            from cw.agents.reviewer import run_review
            from tests.helpers import FakeAdapter, result
            self.repo.artifact()
            self.repo.ready()
            run_review(root, self.repo.workflow, self.repo.workflow.phases[0], self.repo.state(), FakeAdapter(result()))
            return 0

        with patch("cw.cli.main.CodexAdapter.run_implementer", side_effect=implement):
            code, _ = self.invoke("start")
        self.assertEqual(0, code)
        self.assertEqual("IN_PROGRESS", self.repo.state()["status"])
        self.assertEqual("02-phase-2", self.repo.state()["current_phase"])
        self.assertTrue((self.repo.root / ".cw/gates/01-phase-1.approved.json").is_file())

    def test_start_fails_closed_when_implementer_mutates_state(self):
        def implement(root, prompt, **kwargs):
            state = self.repo.state()
            state["status"] = "APPROVED"
            save_state(root, state)
            return 0

        with patch("cw.cli.main.CodexAdapter.run_implementer", side_effect=implement):
            code, output = self.invoke("start")
        self.assertEqual(1, code)
        self.assertIn("Protected workflow metadata changed", output)
        self.assertEqual("ERROR", self.repo.state()["status"])
        self.assertIn("PROTECTED_PATH_MODIFIED", self.repo.state()["last_error"])

    def test_start_recovers_known_good_state_when_implementer_corrupts_json(self):
        def implement(root, prompt, **kwargs):
            (root / ".cw/state.json").write_text("{", encoding="utf-8")
            return 0

        with patch("cw.cli.main.CodexAdapter.run_implementer", side_effect=implement):
            code, output = self.invoke("start")
        self.assertEqual(1, code)
        self.assertIn("Protected workflow metadata changed", output)
        state = self.repo.state()
        self.assertEqual("ERROR", state["status"])
        self.assertEqual("protected_path_violation", state["history"][-1]["action"])

    def test_implementer_failure_enters_retryable_error_state(self):
        failure = CwError("implementer failed", ErrorCode.IMPLEMENTER_PROCESS_ERROR, "Run: cw retry", details="exit 9")
        with patch("cw.cli.main.CodexAdapter.run_implementer", side_effect=failure):
            code, output = self.invoke("start")
        self.assertEqual(1, code)
        self.assertIn("Implementer stopped unexpectedly", output)
        self.assertNotIn("exit 9", output)
        state = self.repo.state()
        self.assertEqual("ERROR", state["status"])
        self.assertIn("IMPLEMENTER_PROCESS_ERROR", state["last_error"])

    def test_retry_restarts_only_failed_implementer(self):
        state = self.repo.state()
        state["last_error"] = "IMPLEMENTER_PROCESS_ERROR: exited"
        transition(self.repo.root, state, WorkflowState.ERROR, force_error=True)
        def implement(*_args, **_kwargs):
            self.repo.artifact(); self.repo.ready(); return 0

        with patch("cw.cli.main.CodexAdapter.run_implementer", side_effect=implement) as implementer:
            code, _ = self.invoke("retry")
        self.assertEqual(0, code)
        implementer.assert_called_once()
        self.assertEqual("IN_PROGRESS", self.repo.state()["status"])

    def test_start_without_readiness_enters_retryable_error(self):
        with patch("cw.cli.main.CodexAdapter.run_implementer", return_value=0):
            code, output = self.invoke("start")
        self.assertEqual(1, code)
        self.assertIn("Implementer stopped unexpectedly", output)
        self.assertEqual("ERROR", self.repo.state()["status"])
        self.assertFalse((self.repo.root / ".cw/runtime/implementer-session.json").exists())

    def test_start_json_emits_machine_events_without_human_formatting(self):
        def implement(*_args, **_kwargs):
            self.repo.artifact()
            self.repo.ready()
            return 0

        with patch("cw.cli.main.CodexAdapter.run_implementer", side_effect=implement):
            code, output = self.invoke("start", "--json")
        self.assertEqual(0, code)
        events = [json.loads(line) for line in output.splitlines()]
        self.assertEqual("RUN_STARTED", events[0]["event_type"])
        self.assertEqual("RUN_COMPLETED", events[-1]["event_type"])
        self.assertNotIn("\033[", output)
        self.assertNotIn("Starting Codex", output)

    def test_active_managed_run_blocks_duplicate_implementer(self):
        recorder = RunRecorder(
            self.repo.root,
            run_id=new_run_id(),
            phase_id="01-phase-1",
            role="implementation",
        )
        with patch("cw.cli.main.CodexAdapter.run_implementer") as implementer:
            code, output = self.invoke("start")
        self.assertEqual(1, code)
        self.assertIn("Another CW operation is active", output)
        self.assertIn("Existing CW execution detected", output)
        implementer.assert_not_called()
        recorder.finish(status=ExecutionState.STOPPING, elapsed_seconds=0)

    def test_stale_managed_run_is_visible_and_requires_repair(self):
        recorder = RunRecorder(
            self.repo.root,
            run_id=new_run_id(),
            phase_id="01-phase-1",
            role="implementation",
        )
        active = json.loads((self.repo.root / ".cw/runtime/active-run.json").read_text())
        active["supervisor_pid"] = 999_999_999
        active["process_pid"] = 999_999_998
        atomic_json(self.repo.root / ".cw/runtime/active-run.json", active)
        code, output = self.invoke("status")
        self.assertEqual(0, code)
        self.assertIn("INTERRUPTED", output)
        self.assertIn("cw repair", output)
        recorder.payload = active
        recorder.finish(status=ExecutionState.STOPPING, elapsed_seconds=0)

    def test_inspect_logs_and_performance_use_structured_run_record(self):
        recorder = RunRecorder(
            self.repo.root,
            run_id=new_run_id(),
            phase_id="01-phase-1",
            role="implementation",
        )
        recorder.record(
            ExecutionEvent(ExecutionEventType.COMMAND_STARTED, command="composer check"),
            ExecutionState.RUNNING_COMMAND,
        )
        recorder.finish(status=ExecutionState.COMPLETED, elapsed_seconds=1.5)
        code, inspect_output = self.invoke("inspect", "run", recorder.run_id)
        self.assertEqual(0, code)
        self.assertIn(recorder.run_id, inspect_output)
        code, log_output = self.invoke("logs", "--run", recorder.run_id)
        self.assertEqual(0, code)
        self.assertIn("COMMAND_STARTED", log_output)
        self.assertIn("composer check", log_output)
        code, performance_output = self.invoke("doctor", "--performance")
        self.assertEqual(0, code)
        self.assertIn("Performance", performance_output)
        self.assertIn(recorder.run_id, performance_output)

    def test_retry_reviews_existing_readiness_after_implementer_exit(self):
        failure = CwError("exited after readiness", ErrorCode.IMPLEMENTER_PROCESS_ERROR, "Run: cw retry")

        def implement(root, prompt, **kwargs):
            self.repo.artifact()
            self.repo.ready()
            raise failure

        with patch("cw.cli.main.CodexAdapter.run_implementer", side_effect=implement):
            code, _ = self.invoke("start")
        self.assertEqual(1, code)
        with patch("cw.cli.main.CodexAdapter.run_implementer") as implementer, patch(
            "cw.agents.reviewer.CodexAdapter.run_reviewer", return_value=CodexResult(result(), "")
        ):
            code, _ = self.invoke("retry")
        self.assertEqual(0, code)
        implementer.assert_not_called()
        self.assertEqual("IN_PROGRESS", self.repo.state()["status"])
        self.assertEqual("02-phase-2", self.repo.state()["current_phase"])

    def test_retry_verification_failure_replaces_stale_durable_diagnosis(self):
        from cw.core.audit import audit_history

        repo = self.repo
        repo.artifact()
        repo.ready()
        state = repo.state()
        state["status"] = WorkflowState.ERROR.value
        state["last_error"] = "IMPLEMENTER_PROCESS_ERROR: old implementer failure"
        state["infrastructure_error"] = {
            "error_code": ErrorCode.IMPLEMENTER_PROCESS_ERROR.value,
            "retryable": True,
            "operation": "implementation",
            "phase": repo.workflow.phases[0].id,
            "occurred_at": "2026-12-19T00:00:00Z",
        }
        save_state(repo.root, state)
        session_id = json.loads(
            (repo.root / ".cw/runtime/implementer-session.json").read_text(encoding="utf-8")
        )["session_id"]
        failure = CwError(
            "verification could not execute",
            ErrorCode.VERIFICATION_INFRASTRUCTURE_ERROR,
            "Run: cw retry",
        )

        with patch("cw.cli.commands.execution.readiness_is_valid", return_value=False), patch(
            "cw.cli.commands.execution.inspect_completed_work", side_effect=failure,
        ):
            code, output = self.invoke("retry", "--output=json")

        self.assertEqual(1, code)
        self.assertEqual("VERIFICATION_INFRASTRUCTURE_ERROR", json.loads(output)["error"]["code"])
        persisted = repo.state()
        started = next(
            event for event in reversed(persisted["history"])
            if event["action"] == "retry_started"
        )
        failed = next(
            event for event in reversed(persisted["history"])
            if event["action"] == "retry_failed"
        )
        metadata = persisted["infrastructure_error"]
        self.assertEqual(started["retry_id"], failed["retry_id"])
        self.assertEqual(started["retry_id"], metadata["retry_id"])
        self.assertEqual(session_id, failed["session_id"])
        self.assertEqual(session_id, metadata["session_id"])
        self.assertEqual("verification", failed["operation"])
        self.assertEqual("verification", metadata["operation"])
        self.assertEqual("VERIFICATION_INFRASTRUCTURE_ERROR", metadata["error_code"])
        self.assertEqual("failed", metadata["retry_outcome"])
        self.assertIn("VERIFICATION_INFRASTRUCTURE_ERROR", persisted["last_error"])
        audit_history(repo.root, repo.workflow, persisted)
        error_log = (repo.root / ".cw/logs/errors.jsonl").read_text(encoding="utf-8")
        self.assertIn(f"retry_id={metadata['retry_id']}", error_log)

        code, explain_output = self.invoke("explain", "--json")
        self.assertEqual(0, code)
        explained = json.loads(explain_output)
        self.assertEqual("verification", explained["failed_operation"])
        self.assertEqual(metadata["retry_id"], explained["retry_id"])
        self.assertEqual("failed", explained["retry_outcome"])

    def test_interrupted_retry_keeps_atomic_started_identity_for_recovery(self):
        self.repo.artifact()
        self.repo.ready()
        state = self.repo.state()
        state["status"] = WorkflowState.ERROR.value
        state["last_error"] = "IMPLEMENTER_PROCESS_ERROR: old implementer failure"
        state["infrastructure_error"] = {
            "error_code": ErrorCode.IMPLEMENTER_PROCESS_ERROR.value,
            "retryable": True,
            "operation": "implementation",
            "phase": self.repo.workflow.phases[0].id,
            "occurred_at": "2026-12-19T00:00:00Z",
            "retry_id": "rt-" + "d" * 32,
            "retry_attempt": 3,
            "retry_outcome": "interrupted",
            "retry_started_operation": "review",
            "retry_started_at": "2026-12-18T23:59:00Z",
            "semantic_attempt": 0,
            "revision_attempt": 0,
            "session_id": "e" * 32,
            "retry_reconciliation": ".cw/retry-reconciliations/rt-" + "d" * 32 + ".json",
            "retry_reconciled_at": "2026-12-18T23:59:05Z",
        }
        (self.repo.root / ".cw/runtime/implementer-session.json").unlink(missing_ok=True)
        save_state(self.repo.root, state)

        with patch("cw.cli.commands.execution.readiness_is_valid", return_value=False), patch(
            "cw.cli.commands.execution.inspect_completed_work", side_effect=KeyboardInterrupt,
        ):
            code, output = self.invoke("retry")

        self.assertNotEqual(0, code, output)
        persisted = self.repo.state()
        started = next(
            event for event in reversed(persisted["history"])
            if event["action"] == "retry_started"
        )
        self.assertEqual("started", persisted["infrastructure_error"]["retry_outcome"])
        self.assertEqual(started["retry_id"], persisted["infrastructure_error"]["retry_id"])
        self.assertNotEqual("rt-" + "d" * 32, started["retry_id"])
        self.assertNotIn("session_id", started)
        self.assertNotIn("session_id", persisted["infrastructure_error"])
        self.assertNotIn("retry_reconciliation", persisted["infrastructure_error"])
        self.assertNotIn("retry_reconciled_at", persisted["infrastructure_error"])
        self.assertEqual("retry_started", started["action"])
        code, output = self.invoke("explain", "--json")
        self.assertIn(code, {0, 1})
        explained = json.loads(output)
        self.assertEqual(started["retry_id"], explained["retry_id"])
        self.assertEqual("started", explained["retry_outcome"])
        self.assertEqual("review", explained["retry_operation"])

    def test_retry_failed_validation_persists_non_retryable_diagnosis(self):
        from cw.core.audit import audit_history
        from cw.core.models import ValidationResult

        self.repo.artifact()
        self.repo.ready()
        state = self.repo.state()
        state["status"] = WorkflowState.ERROR.value
        state["last_error"] = "IMPLEMENTER_PROCESS_ERROR: old implementer failure"
        state["infrastructure_error"] = {
            "error_code": ErrorCode.IMPLEMENTER_PROCESS_ERROR.value,
            "retryable": True,
            "operation": "implementation",
            "phase": self.repo.workflow.phases[0].id,
            "occurred_at": "2026-12-19T00:00:00Z",
        }
        save_state(self.repo.root, state)

        failed_validation = ValidationResult(
            passed=False,
            errors=["Required command failed: unit-tests"],
            error_code=ErrorCode.VERIFICATION_COMMAND_FAILED.value,
        )
        with patch("cw.cli.commands.execution.readiness_is_valid", return_value=False), patch(
            "cw.cli.commands.execution.inspect_completed_work", return_value=failed_validation,
        ):
            code, output = self.invoke("retry", "--output=json")

        self.assertEqual(1, code)
        self.assertEqual("VERIFICATION_COMMAND_FAILED", json.loads(output)["error"]["code"])
        persisted = self.repo.state()
        failed = next(
            event for event in reversed(persisted["history"])
            if event["action"] == "retry_failed"
        )
        self.assertEqual(failed["retry_id"], persisted["infrastructure_error"]["retry_id"])
        self.assertEqual("VERIFICATION_COMMAND_FAILED", persisted["infrastructure_error"]["error_code"])
        self.assertFalse(persisted["infrastructure_error"]["retryable"])
        self.assertIn("Required command failed: unit-tests", persisted["last_error"])
        audit_history(self.repo.root, self.repo.workflow, persisted)

    def test_retry_reviewer_failure_records_terminal_retry_identity(self):
        from cw.core.audit import audit_history

        self.repo.artifact()
        self.repo.ready()
        state = self.repo.state()
        state["status"] = WorkflowState.ERROR.value
        state["last_error"] = "IMPLEMENTER_PROCESS_ERROR: old implementer failure"
        state["infrastructure_error"] = {
            "error_code": ErrorCode.IMPLEMENTER_PROCESS_ERROR.value,
            "retryable": True,
            "operation": "implementation",
            "phase": self.repo.workflow.phases[0].id,
            "occurred_at": "2026-12-19T00:00:00Z",
        }
        save_state(self.repo.root, state)
        reviewer_error = CwError(
            "reviewer transport failed",
            ErrorCode.REVIEWER_NETWORK_ERROR,
            "Run: cw retry",
        )

        def fail_review(*_args, **_kwargs):
            from cw.execution.runs import load_active_run

            active_run = load_active_run(self.repo.root)
            self.assertIsNotNone(active_run)
            self.assertEqual("review", active_run["role"])
            self.assertTrue(active_run.get("retry_id"))
            raise reviewer_error

        with patch("cw.cli.commands.execution.readiness_is_valid", return_value=True), patch(
            "cw.agents.reviewer.CodexAdapter.run_reviewer", side_effect=fail_review,
        ):
            code, output = self.invoke("retry", "--output=json")

        self.assertEqual(1, code)
        self.assertEqual("REVIEWER_NETWORK_ERROR", json.loads(output)["error"]["code"])
        persisted = self.repo.state()
        started = next(event for event in reversed(persisted["history"]) if event["action"] == "retry_started")
        terminal = next(
            event for event in reversed(persisted["history"])
            if event.get("retry_id") == started["retry_id"]
            and event["action"] == "retry_failed"
        )
        self.assertEqual(started["retry_id"], persisted["infrastructure_error"]["retry_id"])
        self.assertEqual("failed", persisted["infrastructure_error"]["retry_outcome"])
        self.assertEqual("REVIEWER_NETWORK_ERROR", persisted["infrastructure_error"]["error_code"])
        self.assertNotIn("retry_reconciliation", persisted["infrastructure_error"])
        self.assertNotIn("retry_reconciled_at", persisted["infrastructure_error"])
        self.assertEqual("review", terminal["operation"])
        self.assertTrue(any(
            event.get("action") == "infrastructure_error"
            and event.get("error_code") == "REVIEWER_NETWORK_ERROR"
            for event in persisted["history"]
        ))
        audit_history(self.repo.root, self.repo.workflow, persisted)

    def test_retry_archive_failure_persists_durable_diagnosis(self):
        from cw.core.models import ValidationResult
        from cw.core.session import readiness_path, session_path

        self.repo.artifact()
        self.repo.ready()
        marker = readiness_path(self.repo.root)
        session = session_path(self.repo.root)
        marker_before = marker.read_bytes()
        session_before = session.read_bytes()
        state = self.repo.state()
        state["status"] = WorkflowState.ERROR.value
        state["last_error"] = "IMPLEMENTER_PROCESS_ERROR: old implementer failure"
        state["infrastructure_error"] = {
            "error_code": ErrorCode.IMPLEMENTER_PROCESS_ERROR.value,
            "retryable": True,
            "operation": "implementation",
            "phase": self.repo.workflow.phases[0].id,
            "occurred_at": "2026-12-19T00:00:00Z",
        }
        save_state(self.repo.root, state)

        with patch("cw.cli.commands.execution.readiness_is_valid", return_value=False), patch(
            "cw.cli.commands.execution.inspect_completed_work",
            return_value=ValidationResult(passed=True),
        ), patch(
            "cw.cli.commands.execution.archive_readiness_inputs_for_recovery",
            side_effect=OSError("archive device unavailable"),
        ):
            code, output = self.invoke("retry", "--output=json")

        self.assertEqual(1, code)
        self.assertEqual("VERIFICATION_INFRASTRUCTURE_ERROR", json.loads(output)["error"]["code"])
        persisted = self.repo.state()
        self.assertEqual("failed", persisted["infrastructure_error"]["retry_outcome"])
        self.assertEqual("VERIFICATION_INFRASTRUCTURE_ERROR", persisted["infrastructure_error"]["error_code"])
        self.assertEqual(marker_before, marker.read_bytes())
        self.assertEqual(session_before, session.read_bytes())

    def test_retry_live_session_lock_does_not_consume_later_retry(self):
        from cw.core.audit import audit_history
        from cw.core.models import ValidationResult

        self.repo.artifact()
        self.repo.ready()
        state = self.repo.state()
        state["status"] = WorkflowState.ERROR.value
        state["last_error"] = "IMPLEMENTER_PROCESS_ERROR: old implementer failure"
        state["infrastructure_error"] = {
            "error_code": ErrorCode.IMPLEMENTER_PROCESS_ERROR.value,
            "retryable": True,
            "operation": "implementation",
            "phase": self.repo.workflow.phases[0].id,
            "occurred_at": "2026-12-19T00:00:00Z",
        }
        save_state(self.repo.root, state)

        with patch("cw.cli.commands.execution.readiness_is_valid", return_value=False), patch(
            "cw.cli.commands.execution.inspect_completed_work",
            return_value=ValidationResult(passed=True),
        ), patch("cw.core.platform.process_is_alive", return_value=True):
            first_code, first_output = self.invoke("retry", "--output=json")

        self.assertEqual(1, first_code)
        self.assertEqual("LOCKED", json.loads(first_output)["error"]["code"])
        first_state = self.repo.state()
        first_id = first_state["infrastructure_error"]["retry_id"]
        self.assertTrue(first_state["infrastructure_error"]["retryable"])
        self.assertEqual("failed", first_state["infrastructure_error"]["retry_outcome"])

        later_failure = CwError(
            "verification could not execute",
            ErrorCode.VERIFICATION_INFRASTRUCTURE_ERROR,
            "Run: cw retry",
        )
        with patch("cw.cli.commands.execution.readiness_is_valid", return_value=False), patch(
            "cw.cli.commands.execution.inspect_completed_work", side_effect=later_failure,
        ), patch("cw.core.platform.process_is_alive", return_value=False):
            second_code, second_output = self.invoke("retry", "--output=json")

        self.assertEqual(1, second_code)
        self.assertEqual("VERIFICATION_INFRASTRUCTURE_ERROR", json.loads(second_output)["error"]["code"])
        second_state = self.repo.state()
        self.assertNotEqual(first_id, second_state["infrastructure_error"]["retry_id"])
        self.assertEqual("VERIFICATION_INFRASTRUCTURE_ERROR", second_state["infrastructure_error"]["error_code"])
        audit_history(self.repo.root, self.repo.workflow, second_state)

    def test_retry_readiness_regeneration_failure_restores_inputs_and_records_error(self):
        from cw.core.audit import audit_history
        from cw.core.models import ValidationResult
        from cw.core.session import readiness_path, session_path

        self.repo.artifact()
        self.repo.ready()
        marker = readiness_path(self.repo.root)
        session = session_path(self.repo.root)
        marker_before = marker.read_bytes()
        session_before = session.read_bytes()
        state = self.repo.state()
        state["status"] = WorkflowState.ERROR.value
        state["last_error"] = "IMPLEMENTER_PROCESS_ERROR: old implementer failure"
        state["infrastructure_error"] = {
            "error_code": ErrorCode.IMPLEMENTER_PROCESS_ERROR.value,
            "retryable": True,
            "operation": "implementation",
            "phase": self.repo.workflow.phases[0].id,
            "occurred_at": "2026-12-19T00:00:00Z",
        }
        save_state(self.repo.root, state)
        recovery_error = CwError(
            "readiness receipt could not be persisted",
            ErrorCode.VERIFICATION_INFRASTRUCTURE_ERROR,
            "Run: cw retry",
        )

        with patch("cw.cli.commands.execution.readiness_is_valid", return_value=False), patch(
            "cw.cli.commands.execution.inspect_completed_work",
            return_value=ValidationResult(passed=True),
        ), patch(
            "cw.cli.commands.execution.regenerate_readiness", side_effect=recovery_error,
        ), patch("cw.core.platform.process_is_alive", return_value=False):
            code, output = self.invoke("retry", "--output=json")

        self.assertEqual(1, code)
        self.assertEqual("VERIFICATION_INFRASTRUCTURE_ERROR", json.loads(output)["error"]["code"])
        persisted = self.repo.state()
        self.assertEqual("ERROR", persisted["status"])
        self.assertEqual("failed", persisted["infrastructure_error"]["retry_outcome"])
        self.assertEqual("VERIFICATION_INFRASTRUCTURE_ERROR", persisted["infrastructure_error"]["error_code"])
        self.assertEqual(marker_before, marker.read_bytes())
        self.assertEqual(session_before, session.read_bytes())
        audit_history(self.repo.root, self.repo.workflow, persisted)

    def test_hook_review_rejects_wrong_session_environment(self):
        from cw.core.session import create_session
        session = create_session(self.repo.root, self.repo.workflow, self.repo.workflow.phases[0])
        self.repo.artifact()
        self.repo.ready()
        with patch.dict(os.environ, {
            "CW_IMPLEMENTER_ACTIVE": "1", "CW_IMPLEMENTER_SESSION": "f" * 32,
        }), patch("cw.cli.main.run_review") as reviewer:
            code, output = self.invoke("review", "--hook")
        self.assertEqual(0, code)
        self.assertEqual({}, json.loads(output))
        reviewer.assert_not_called()
        self.assertNotEqual("f" * 32, session["session_id"])

    def test_hook_revision_stops_instead_of_requesting_continuation(self):
        from cw.core.session import create_session
        session = create_session(self.repo.root, self.repo.workflow, self.repo.workflow.phases[0])
        self.repo.artifact()
        self.repo.ready()

        def revise(root, _workflow, _phase, state):
            state["status"] = WorkflowState.REVISION_REQUIRED.value
            save_state(root, state)
            (root / ".cw/runtime/READY_FOR_REVIEW.json").unlink()
            return {"decision": "REVISE", "blocking_issues": ["fix"]}

        with patch.dict(os.environ, {
            "CW_IMPLEMENTER_ACTIVE": "1", "CW_IMPLEMENTER_SESSION": session["session_id"],
        }), patch("cw.cli.main.run_review", side_effect=revise):
            code, output = self.invoke("review", "--hook")
        self.assertEqual(0, code)
        payload = json.loads(output)
        self.assertFalse(payload["continue"])
        self.assertNotIn("decision", payload)

    def test_hook_approve_requires_a_durable_gate_and_state_advance(self):
        from cw.core.session import create_session

        session = create_session(self.repo.root, self.repo.workflow, self.repo.workflow.phases[0])
        self.repo.artifact()
        self.repo.ready()
        with patch.dict(os.environ, {
            "CW_IMPLEMENTER_ACTIVE": "1", "CW_IMPLEMENTER_SESSION": session["session_id"],
        }), patch(
            "cw.cli.main.run_review",
            return_value={"decision": "APPROVE"},
        ):
            code, output = self.invoke("review", "--hook")
        self.assertEqual(0, code)
        self.assertNotIn("CW phase review completed", output)
        self.assertIn("Review hook durable postcondition failed", output)

    def test_hook_approve_emits_success_after_real_durable_advance(self):
        from cw.core.session import create_session

        session = create_session(self.repo.root, self.repo.workflow, self.repo.workflow.phases[0])
        self.repo.artifact()
        self.repo.ready()
        with patch.dict(os.environ, {
            "CW_IMPLEMENTER_ACTIVE": "1", "CW_IMPLEMENTER_SESSION": session["session_id"],
        }), patch(
            "cw.agents.reviewer.CodexAdapter.run_reviewer",
            return_value=CodexResult(result(), ""),
        ):
            code, output = self.invoke("review", "--hook")
        self.assertEqual(0, code)
        self.assertFalse(json.loads(output)["continue"])
        self.assertEqual("02-phase-2", self.repo.state()["current_phase"])
        self.assertFalse((self.repo.root / ".cw/runtime/READY_FOR_REVIEW.json").exists())
        self.assertTrue((self.repo.root / ".cw/gates/01-phase-1.approved.json").is_file())

    def test_hook_human_review_requires_its_durable_state(self):
        from cw.core.session import create_session

        session = create_session(self.repo.root, self.repo.workflow, self.repo.workflow.phases[0])
        self.repo.artifact()
        self.repo.ready()

        def require_human(root, _workflow, _phase, state):
            state["status"] = WorkflowState.HUMAN_REVIEW_REQUIRED.value
            save_state(root, state)
            (root / ".cw/runtime/READY_FOR_REVIEW.json").unlink()
            return {"decision": "HUMAN_REVIEW_REQUIRED"}

        with patch.dict(os.environ, {
            "CW_IMPLEMENTER_ACTIVE": "1", "CW_IMPLEMENTER_SESSION": session["session_id"],
        }), patch("cw.cli.main.run_review", side_effect=require_human):
            code, output = self.invoke("review", "--hook")
        self.assertEqual(0, code)
        self.assertFalse(json.loads(output)["continue"])
        self.assertEqual(
            WorkflowState.HUMAN_REVIEW_REQUIRED.value,
            self.repo.state()["status"],
        )

    def test_hook_approve_accepts_a_durable_last_phase_transition(self):
        from cw.core.session import create_session

        previous = Path.cwd()
        single = TempRepo("single-phase", phases=1)
        try:
            os.chdir(single.root)
            session = create_session(single.root, single.workflow, single.workflow.phases[0])
            single.artifact()
            single.ready()
            stream = io.StringIO()
            with patch.dict(os.environ, {
                "CW_IMPLEMENTER_ACTIVE": "1",
                "CW_IMPLEMENTER_SESSION": session["session_id"],
            }), patch(
                "cw.agents.reviewer.CodexAdapter.run_reviewer",
                return_value=CodexResult(result(), ""),
            ), redirect_stdout(stream):
                code = main(("review", "--hook"))
            self.assertEqual(0, code)
            self.assertFalse(json.loads(stream.getvalue())["continue"])
            self.assertEqual("COMPLETED", single.state()["status"])
            self.assertIsNone(single.state()["current_phase"])
        finally:
            os.chdir(previous)
            single.close()

    def test_human_review_command_reports_created_gate(self):
        gate = self.repo.root / ".cw/gates/01-phase-1.approved.json"
        with patch("cw.cli.main.human_approve", return_value=gate) as approver:
            code, output = self.invoke("review", "--human-approve", "--json")
        self.assertEqual(0, code)
        self.assertEqual({
            "decision": "APPROVE",
            "gate": ".cw/gates/01-phase-1.approved.json",
            "human": True,
            "next_phase": "02-phase-2",
            "workflow_completed": False,
        }, json.loads(output))
        approver.assert_called_once()

    def test_plan_dry_run_without_preview_action_is_rejected_without_state_change(self):

        def snapshot():
            selected = [
                self.repo.root / ".codex/workflow/phases.yaml",
                *(self.repo.root / ".cw").rglob("*.json"),
            ]
            return {
                path.relative_to(self.repo.root).as_posix(): path.read_bytes()
                for path in sorted(set(selected))
                if path.is_file() and not path.is_symlink()
                and not path.relative_to(self.repo.root).as_posix().startswith(".cw/logs/")
            }

        before = snapshot()
        with patch("cw.cli.main.CodexAdapter.run_planner") as planner:
            code, output = self.invoke("plan", "--dry-run", "--goal", "Build an API", "--output=json")
        self.assertEqual(2, code)
        self.assertIn("--dry-run is supported only", output)
        self.assertEqual(before, snapshot())
        planner.assert_not_called()

    def test_human_approval_rejects_dry_run_without_mutation(self):
        import yaml

        from cw.agents.reviewer import run_review
        from cw.core.workflow import load_workflow, workflow_hash, write_workflow
        from tests.helpers import FakeAdapter

        workflow_path = self.repo.root / ".codex/workflow/phases.yaml"
        payload = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
        payload["phases"][0]["requires_human_approval"] = True
        write_workflow(workflow_path, payload)
        self.repo.workflow = load_workflow(self.repo.root)
        state = self.repo.state()
        state["workflow_sha256"] = workflow_hash(workflow_path)
        save_state(self.repo.root, state)
        self.repo.artifact()
        self.repo.ready()
        run_review(
            self.repo.root, self.repo.workflow, self.repo.workflow.phases[0],
            self.repo.state(), FakeAdapter(result()),
        )

        def snapshot():
            return {
                path.relative_to(self.repo.root).as_posix(): path.read_bytes()
                for path in sorted((self.repo.root / ".cw").rglob("*"))
                if path.is_file() and not path.is_symlink()
                and not path.relative_to(self.repo.root).as_posix().startswith(".cw/logs/")
            }

        before = snapshot()
        code, output = self.invoke(
            "review", "--human-approve", "--dry-run", "--output=json", "--expand",
        )
        self.assertEqual(before, snapshot())
        self.assertEqual(2, code, output)
        self.assertIn("--dry-run cannot be combined with --human-approve", output)

    def test_help_flag_uses_public_help(self):
        code, output = self.invoke("--help")
        self.assertEqual(0, code)
        self.assertIn("CW by Queopius · Codex Workflow", output)

    def test_status_json_valid(self):
        code, output = self.invoke("status", "--json")
        self.assertEqual(0, code)
        self.assertEqual("sample-app", json.loads(output)["project"])
        self.assertNotIn("\033[", output)

    def test_validate_command_failure_does_not_change_workflow_counters(self):
        before = self.repo.state()
        code, output = self.invoke("validate", "--json")
        validation = json.loads(output)
        self.assertEqual(1, code)
        self.assertFalse(validation["passed"])
        self.assertIn("Readiness manifest is missing", validation["errors"][0])
        self.assertEqual(before, self.repo.state())
        self.assertIsNotNone(load_diagnostic(self.repo.root))

        status_code, status_output = self.invoke("status", "--json")
        status = json.loads(status_output)
        self.assertEqual(0, status_code)
        self.assertEqual(0, status["validation_attempt"])
        self.assertIsNone(status["last_error"])
        self.assertEqual([], list((self.repo.root / ".cw/validation").glob("*.json")))

    def test_status_error_is_compact(self):
        state = self.repo.state(); state["last_error"] = "REVIEWER_NETWORK_ERROR: failed\n" + "trace\n" * 50
        transition(self.repo.root, state, WorkflowState.ERROR, force_error=True)
        code, output = self.invoke("status")
        self.assertEqual(1, code)
        self.assertIn("Reviewer unavailable", output)
        self.assertNotIn("trace", output)

    def test_error_full_detail(self):
        state = self.repo.state(); state["last_error"] = "REVIEWER_NETWORK_ERROR: failed\nfull diagnostic"
        save_state(self.repo.root, state)
        code, output = self.invoke("error")
        self.assertEqual(1, code)
        self.assertIn("full diagnostic", output)

    def test_doctor_healthy(self):
        with patch("cw.cli.commands.read.shutil.which", side_effect=lambda name: f"/usr/bin/{name}"):
            code, output = self.invoke("doctor")
        self.assertEqual(0, code)
        self.assertIn("checks passed", output)
        self.assertIn("Implementer session", output)

    def test_doctor_json(self):
        _code, output = self.invoke("doctor", "--json")
        self.assertIn("checks", json.loads(output))

    def test_doctor_codex_verbose_shows_sanitized_argv_without_mcp_override(self):
        path = self.repo.root / ".cw/logs/codex-invocations.jsonl"
        path.write_text(json.dumps({
            "timestamp": "2026-08-13T00:00:00Z",
            "role": "implementer",
            "command": "codex --strict-config exec '[PROMPT sha256:abc]'",
            "environment": {"HOME": "/home/user"},
        }) + "\n", encoding="utf-8")
        with patch("cw.cli.commands.read.shutil.which", side_effect=lambda name: f"/usr/bin/{name}"):
            code, output = self.invoke("doctor", "--codex", "--verbose")
        self.assertEqual(0, code)
        self.assertIn("Sanitized argv", output)
        self.assertIn("codex --strict-config exec", output)
        self.assertIn("MCP overrides", output)
        self.assertNotIn("mcp_servers.", output)

    def test_doctor_warning(self):
        checks = [{"section": "Security", "name": "Hook trust", "status": "warning", "detail": "review required"}]
        with patch("cw.cli.main._doctor", return_value=checks):
            code, output = self.invoke("doctor")
        self.assertEqual(0, code)
        self.assertIn("1 warnings", output)

    def test_doctor_failure(self):
        checks = [{"section": "Workflow", "name": "State", "status": "error", "detail": "invalid"}]
        with patch("cw.cli.main._doctor", return_value=checks):
            code, output = self.invoke("doctor")
        self.assertEqual(1, code)
        self.assertIn("1 errors", output)

    def test_history_empty(self):
        code, output = self.invoke("history")
        self.assertEqual(0, code)
        self.assertIn("Current", output)

    def test_version_json(self):
        _code, output = self.invoke("version", "--json")
        payload = json.loads(output)
        self.assertEqual(__version__, payload["version"])
        self.assertEqual("CW by Queopius", payload["brand"])

    def test_global_json_flag_before_command(self):
        code, output = self.invoke("--json", "version")
        self.assertEqual(0, code)
        self.assertEqual("CW by Queopius", json.loads(output)["brand"])

    def test_config_set_updates_project_policy_atomically(self):
        code, output = self.invoke("config", "set", "allow_network", "true", "--json")
        payload = json.loads(output)
        self.assertEqual(0, code)
        self.assertEqual("project", payload["scope"])
        self.assertTrue(payload["value"])
        self.assertIn("allow_network = true", (self.repo.root / ".cw/config.toml").read_text(encoding="utf-8"))
        self.assertTrue(_context(self.repo.root)[2].allow_network)

    def test_config_set_accepts_string_lists(self):
        value = '["payments", "cryptography"]'
        code, output = self.invoke("config", "set", "human_gate_categories", value, "--json")
        self.assertEqual(0, code)
        self.assertEqual(["payments", "cryptography"], json.loads(output)["value"])
        self.assertEqual(("payments", "cryptography"), _context(self.repo.root)[2].human_gate_categories)

    def test_config_set_rejects_unknown_key_without_modifying_file(self):
        path = self.repo.root / ".cw/config.toml"
        before = path.read_bytes()
        code, output = self.invoke("config", "set", "secret_mode", "true")
        self.assertEqual(2, code)
        self.assertIn("Unknown configuration setting", output)
        self.assertEqual(before, path.read_bytes())

    def test_config_set_rejects_unsafe_path_without_modifying_file(self):
        path = self.repo.root / ".cw/config.toml"
        before = path.read_bytes()
        code, output = self.invoke("config", "set", "protected_paths", '["../outside"]')
        self.assertEqual(2, code)
        self.assertIn("must be repository-relative", output)
        self.assertEqual(before, path.read_bytes())

    def test_config_set_rejects_non_positive_integer_without_modifying_file(self):
        path = self.repo.root / ".cw/config.toml"
        before = path.read_bytes()
        code, output = self.invoke("config", "set", "review_timeout", "0")
        self.assertEqual(2, code)
        self.assertIn("must be a positive integer", output)
        self.assertEqual(before, path.read_bytes())

    def test_config_set_requires_key_and_value(self):
        code, output = self.invoke("config", "set")
        self.assertEqual(2, code)
        self.assertIn("setting and value are required", output)

    def test_no_color_environment(self):
        stream = Tty()
        with patch.dict(os.environ, {"NO_COLOR": "1"}):
            console = Console(stream=stream); console.item("✓", "ok")
        self.assertNotIn("\033[", stream.getvalue())

    def test_tty_color(self):
        stream = Tty()
        with patch.dict(os.environ, {}, clear=True):
            console = Console(stream=stream); console.item("✓", "ok")
        self.assertIn("\033[", stream.getvalue())

    def test_non_tty_no_color(self):
        stream = io.StringIO(); Console(stream=stream).item("✓", "ok")
        self.assertNotIn("\033[", stream.getvalue())

    def test_verbose_status(self):
        _, output = self.invoke("status", "--verbose")
        self.assertIn(str(self.repo.root), output)
        self.assertIn(".cw/state.json", output)

    def test_unclear_plan_can_be_retried_with_goal(self):
        # Reset the fixture to the initialized/no-plan lifecycle.
        from cw.core.state import initial_state
        from cw.core.workflow import write_workflow
        project_id = "sample-app"
        write_workflow(self.repo.root / ".codex/workflow/phases.yaml", {
            "schema_version": 1,
            "workflow": {"id": project_id, "repository": project_id, "version": 1, "status": "NOT_CREATED", "goal": None},
            "settings": {}, "reviewer": {}, "phases": [],
        })
        save_state(self.repo.root, initial_state(project_id))
        code, output = self.invoke("plan")
        self.assertEqual(3, code)
        self.assertIn("Project goal is unclear", output)
        proposal = Planner().propose_plan(self.repo.root, project_id, "Build a webhook handler")
        with patch("cw.cli.main.CodexAdapter.run_planner", return_value=CodexResult({"phases": proposal["phases"]}, "")):
            code, output = self.invoke("plan", "--goal", "Build a webhook handler", "--json")
        self.assertEqual(0, code)
        self.assertEqual("PROPOSED", json.loads(output)["status"])

    def test_retry_output_distinguishes_semantic_result_from_recovered_infra_error(self):
        import yaml

        from cw.core.workflow import load_workflow, workflow_hash, write_workflow

        workflow_path = self.repo.root / ".codex/workflow/phases.yaml"
        payload = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
        payload["phases"][0]["requires_human_approval"] = True
        write_workflow(workflow_path, payload)
        self.repo.workflow = load_workflow(self.repo.root)
        self.repo.artifact()
        self.repo.ready()
        state = self.repo.state()
        state["workflow_sha256"] = workflow_hash(workflow_path)
        state["status"] = WorkflowState.ERROR.value
        state["last_error"] = "REVIEWER_INFRASTRUCTURE_ERROR: prior reviewer transport failure"
        state["infrastructure_error"] = {
            "error_code": "REVIEWER_INFRASTRUCTURE_ERROR",
            "retryable": True,
            "operation": "review",
            "phase": self.repo.workflow.phases[0].id,
            "occurred_at": "2026-12-14T12:00:00Z",
            "legacy": False,
        }
        save_state(self.repo.root, state)
        response = {
            "decision": "HUMAN_REVIEW_REQUIRED",
            "summary": "The phase review is valid and requires the human gate.",
            "blocking_issues": [],
            "criteria": [{
                "id": "P1-001", "status": "PASS", "evidence": ["docs/phase-1.md:1 evidence"],
            }],
            "blocking_criteria": [],
        }
        with patch("cw.cli.main.CodexAdapter.run_reviewer", return_value=CodexResult(response, "")):
            code, output = self.invoke("retry", "--output=json", "--expand")
        self.assertEqual(3, code)
        envelope = json.loads(output)
        self.assertEqual("blocked", envelope.get("status"), output)
        report = envelope["data"]
        self.assertEqual("HUMAN_REVIEW_REQUIRED", report["decision"])
        self.assertEqual("SEMANTIC_REVIEW", report["classification"])
        self.assertEqual("REVIEWER_INFRASTRUCTURE_ERROR", report["recovered_error_code"])
        self.assertEqual("HUMAN_REVIEW_REQUIRED", self.repo.state()["status"])
        self.assertIsNone(self.repo.state()["infrastructure_error"])
        self.assertIn("human_review_required", [event["action"] for event in self.repo.state()["history"]])

    def test_planner_infrastructure_failure_is_retryable_without_losing_goal(self):
        from cw.core.state import initial_state
        from cw.core.workflow import write_workflow
        project_id = "sample-app"
        write_workflow(self.repo.root / ".codex/workflow/phases.yaml", {
            "schema_version": 1,
            "workflow": {"id": project_id, "repository": project_id, "version": 1, "status": "NOT_CREATED", "goal": None},
            "settings": {}, "reviewer": {}, "phases": [],
        })
        save_state(self.repo.root, initial_state(project_id))
        failure = CwError("planner offline", ErrorCode.PLANNER_NETWORK_ERROR, "Run: cw retry")
        with patch("cw.cli.main.CodexAdapter.run_planner", side_effect=failure):
            code, output = self.invoke("plan", "--goal", "Build a webhook handler")
        self.assertEqual(1, code)
        self.assertIn("Planner unavailable", output)
        self.assertEqual("ERROR", self.repo.state()["status"])
        self.assertEqual(0, self.repo.state()["attempt"])
        self.assertEqual("Build a webhook handler", self.repo.state()["pending_goal"])
        from cw.core.workflow import load_workflow
        self.assertEqual((), load_workflow(self.repo.root).phases)

        proposal = Planner().propose_plan(self.repo.root, project_id, "Build a webhook handler")
        with patch("cw.cli.main.CodexAdapter.run_planner", return_value=CodexResult({"phases": proposal["phases"]}, "")):
            code, output = self.invoke("retry", "--json")
        self.assertEqual(0, code)
        self.assertEqual("PROPOSED", json.loads(output)["status"])
        self.assertIsNone(self.repo.state()["pending_goal"])

    def test_explicit_reopen_backs_up_and_invalidates_dependent_gates(self):
        from cw.core.gates import create_gate
        self.repo.artifact(1); self.repo.artifact(2)
        review_1 = self.repo.approved_review(1)
        review_2 = self.repo.approved_review(2)
        create_gate(self.repo.root, self.repo.workflow, self.repo.workflow.phases[0], review_1)
        create_gate(self.repo.root, self.repo.workflow, self.repo.workflow.phases[1], review_2)
        code, output = self.invoke("repair", "--reopen", "01-phase-1")
        self.assertEqual(0, code)
        self.assertIn("Phase reopened", output)
        self.assertFalse((self.repo.root / ".cw/gates/01-phase-1.approved.json").exists())
        self.assertFalse((self.repo.root / ".cw/gates/02-phase-2.approved.json").exists())
        self.assertEqual("01-phase-1", self.repo.state()["current_phase"])
        self.assertTrue(list((self.repo.root / ".cw/backups").glob("*/gates/01-phase-1.approved.json")))

    def test_reopen_preserves_prior_review_when_attempt_number_restarts(self):
        from cw.agents.reviewer import run_review
        from cw.core.audit import audit_history
        from cw.core.gates import validate_gate
        from tests.helpers import FakeAdapter

        self.repo.artifact()
        self.repo.ready()
        run_review(
            self.repo.root, self.repo.workflow, self.repo.workflow.phases[0],
            self.repo.state(), FakeAdapter(result()),
        )
        original_reference = self.repo.state()["last_review"]
        original_path = self.repo.root / original_reference
        original_bytes = original_path.read_bytes()

        code, _ = self.invoke("repair", "--reopen", "01-phase-1")
        self.assertEqual(0, code)
        self.repo.ready()
        run_review(
            self.repo.root, self.repo.workflow, self.repo.workflow.phases[0],
            self.repo.state(), FakeAdapter(result()),
        )

        current_reference = self.repo.state()["last_review"]
        self.assertNotEqual(original_reference, current_reference)
        self.assertEqual(original_bytes, original_path.read_bytes())
        self.assertEqual(2, len(list((self.repo.root / ".cw/reviews").glob("*.json"))))
        self.assertEqual(2, audit_history(self.repo.root, self.repo.workflow, self.repo.state())["reviews"])
        validate_gate(self.repo.root, self.repo.workflow, "01-phase-1")

    def test_repair_backs_up_then_removes_corrupt_session(self):
        session = self.repo.root / ".cw/runtime/implementer-session.json"
        ready = self.repo.root / ".cw/runtime/READY_FOR_REVIEW.json"
        session.write_text("{}\n", encoding="utf-8")
        ready.write_text("{}\n", encoding="utf-8")
        code, _ = self.invoke("repair")
        self.assertEqual(0, code)
        self.assertFalse(session.exists())
        self.assertFalse(ready.exists())
        self.assertTrue(list((self.repo.root / ".cw/backups").glob("*/runtime/implementer-session.json")))

    @unittest.skipUnless(HAS_REMOTE_CRYPTO, "remote cryptography dependency unavailable")
    def test_remote_pair_command_prints_verification_url_without_secrets(self) -> None:
        payload = {
            "device_id": "cwd_remotepair00000000000000",
            "user_code": "ABCD-EFGH",
            "challenge_id": "pairing-test",
            "expires_at": "2030-01-01T00:00:00Z",
            "access_token": "remote-access-token-should-not-leak",
            "authorization_code": "oauth-authorization-code-should-not-leak",
        }
        with tempfile.TemporaryDirectory() as temporary:
            remote_root = Path(temporary)
            with patch("cw.core.platform.global_config_dir", return_value=remote_root), \
                    patch("cw.remote.agent.request_pairing", return_value=payload):
                code, output = self.invoke(
                    "remote", "pair", "--gateway-url", "https://staging-mcp.cwcli.dev/",
                )
        self.assertEqual(0, code)
        self.assertIn("Open: https://staging-mcp.cwcli.dev/remote/pair", output)
        self.assertIn("Enter code: ABCD-EFGH", output)
        self.assertNotIn("/remote/pair/callback", output)
        self.assertNotIn("remote-access-token-should-not-leak", output)
        self.assertNotIn("oauth-authorization-code-should-not-leak", output)
        self.assertNotIn("Bearer ", output)


if __name__ == "__main__":
    unittest.main()
