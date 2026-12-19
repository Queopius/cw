from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from cw.agents.reviewer import run_review
from cw.checks.deterministic import validate_phase
from cw.cli.main import main
from cw.core.errors import CwError, ErrorCode
from cw.core.models import WorkflowState
from cw.core.session import create_session, session_path
from cw.core.state import load_state, transition
from cw.core.utils import atomic_json
from tests.helpers import FakeAdapter, TempRepo, result


class SessionAndHookTests(unittest.TestCase):
    def setUp(self):
        self.repo = TempRepo()
        self.phase = self.repo.workflow.phases[0]

    def tearDown(self):
        self.repo.close()

    def hook(self, environment: dict[str, str], payload: str = "not-json") -> subprocess.CompletedProcess[str]:
        hook = Path(__file__).parents[1] / "cw/templates/.codex/hooks/phase_gate.py"
        return subprocess.run(
            [sys.executable, str(hook)], input=payload, text=True,
            capture_output=True, env=environment, check=False,
        )

    def test_hook_is_inert_outside_cw_implementer(self):
        completed = self.hook(os.environ.copy())
        self.assertEqual(0, completed.returncode)
        self.assertEqual({}, json.loads(completed.stdout))

    def test_hook_is_inert_during_reviewer(self):
        environment = {**os.environ, "CW_IMPLEMENTER_ACTIVE": "1", "CW_REVIEWER_ACTIVE": "1"}
        completed = self.hook(environment)
        self.assertEqual({}, json.loads(completed.stdout))

    def test_phase_gate_never_launches_planning(self):
        hook = Path(__file__).parents[1] / "cw/templates/.codex/hooks/phase_gate.py"
        source = hook.read_text(encoding="utf-8")
        self.assertNotIn('"plan"', source)
        self.assertNotIn("run_planner", source)
        self.assertNotIn('["cw",', source)

    def test_initialized_phase_gate_uses_pinned_controller_command(self):
        import importlib.util
        hook_path = self.repo.root / ".codex/hooks/phase_gate.py"
        specification = importlib.util.spec_from_file_location("initialized_phase_gate", hook_path)
        self.assertIsNotNone(specification)
        module = importlib.util.module_from_spec(specification)
        specification.loader.exec_module(module)
        self.assertTrue(module.CONTROLLER_COMMAND)
        self.assertTrue(Path(module.CONTROLLER_COMMAND[0]).is_absolute())
        completed = subprocess.CompletedProcess(
            args=module.CONTROLLER_COMMAND, returncode=0, stdout='{"continue": true}', stderr="",
        )
        with patch.dict(os.environ, {"CW_IMPLEMENTER_ACTIVE": "1"}, clear=False), \
             patch.dict(os.environ, {"CW_REVIEWER_ACTIVE": "0"}, clear=False), \
             patch.object(module, "subprocess") as subprocess_module, \
             patch.object(module.sys, "stdin", io.StringIO(json.dumps({"hook_event_name": "Stop"}))), \
             patch.object(module, "print") as print_mock:
            subprocess_module.run.return_value = completed
            self.assertEqual(0, module.main())
        command = subprocess_module.run.call_args.args[0]
        self.assertEqual(module.CONTROLLER_COMMAND, command[:-2])
        self.assertEqual(["review", "--hook"], command[-2:])
        print_mock.assert_called_once_with('{"continue": true}')

    def test_hook_stops_recursive_delivery(self):
        environment = {**os.environ, "CW_IMPLEMENTER_ACTIVE": "1"}
        completed = self.hook(environment, json.dumps({
            "hook_event_name": "Stop", "stop_hook_active": True,
        }))
        output = json.loads(completed.stdout)
        self.assertFalse(output["continue"])
        self.assertIn("not recurse", output["stopReason"])

    def test_stop_hook_path_does_not_internal_error_when_legacy_supersessions_are_absent(self):
        shutil.rmtree(self.repo.root / ".cw/supersessions")
        previous = Path.cwd()
        os.chdir(self.repo.root)
        output = io.StringIO()
        try:
            with redirect_stdout(output):
                code = main(("review", "--hook"))
        finally:
            os.chdir(previous)
        self.assertNotIn("INTERNAL_ERROR", output.getvalue())
        self.assertIn(code, {0, 3})
        self.assertFalse((self.repo.root / ".cw/supersessions").exists())

    def test_start_rejects_unpinned_controller_hook_without_mutating_state(self):
        hooks_path = self.repo.root / ".codex/hooks.json"
        hooks = json.loads(hooks_path.read_text(encoding="utf-8"))
        hooks["hooks"]["Stop"][0]["hooks"][0]["command"] = "cw review --hook"
        hooks_path.write_text(json.dumps(hooks), encoding="utf-8")
        state_path = self.repo.root / ".cw/state.json"
        before = state_path.read_bytes()
        previous = Path.cwd()
        output = io.StringIO()
        try:
            os.chdir(self.repo.root)
            with redirect_stdout(output):
                code = main(("start", "--json"))
        finally:
            os.chdir(previous)
        self.assertEqual(1, code)
        self.assertEqual(before, state_path.read_bytes())
        payload = json.loads(output.getvalue().splitlines()[-1])
        self.assertEqual("HOOK_UNTRUSTED", payload["error"]["code"])

    def test_readiness_must_match_active_session(self):
        self.repo.artifact()
        create_session(self.repo.root, self.repo.workflow, self.phase)
        self.repo.ready(session_id="f" * 32)
        validation = validate_phase(self.repo.root, self.repo.workflow, self.phase)
        self.assertFalse(validation.passed)
        self.assertIn("active implementer session", validation.errors[0])

    def test_start_does_not_announce_invalid_readiness_as_ready(self):
        self.repo.artifact()
        extra_path = self.repo.root / "src" / "unplanned.py"
        extra_path.parent.mkdir()
        extra_path.write_text("# unplanned phase change\n", encoding="utf-8")
        state_path = self.repo.root / ".cw" / "state.json"

        def finish_without_contract(root, _prompt, *, session_id, **_kwargs):
            (root / ".cw/runtime/READY_FOR_REVIEW.json").write_text(
                json.dumps({
                    "schema_version": 1,
                    "session_id": session_id,
                    "phase": self.phase.id,
                    "status": "READY_FOR_REVIEW",
                    "artifacts": [*self.phase.artifacts, "src/unplanned.py"],
                    "checks_executed": [],
                }),
                encoding="utf-8",
            )
            return 0

        previous = Path.cwd()
        output = io.StringIO()
        try:
            os.chdir(self.repo.root)
            with (
                patch("cw.cli.main.CodexAdapter.run_implementer", side_effect=finish_without_contract),
                redirect_stdout(output),
            ):
                code = main(("start", "--json"))
        finally:
            os.chdir(previous)

        self.assertNotEqual(0, code)
        payload = json.loads(output.getvalue().splitlines()[-1])
        self.assertNotEqual("READY_FOR_REVIEW", payload.get("status"))
        self.assertIn("readiness", payload.get("error", {}).get("message", "").lower())
        self.assertEqual("ERROR", load_state(self.repo.root)["status"])
        self.assertTrue(state_path.is_file())

    def test_start_derives_readiness_from_plan_when_implementer_omits_marker(self):
        def finish_without_marker(root, _prompt, **_kwargs):
            self.repo.artifact()
            return 0

        previous = Path.cwd()
        output = io.StringIO()
        try:
            os.chdir(self.repo.root)
            with (
                patch("cw.cli.main.CodexAdapter.run_implementer", side_effect=finish_without_marker),
                redirect_stdout(output),
            ):
                code = main(("start", "--json"))
        finally:
            os.chdir(previous)

        self.assertEqual(0, code, output.getvalue())
        payload = json.loads(output.getvalue().splitlines()[-1])
        self.assertEqual("READY_FOR_REVIEW", payload["status"])
        manifest = json.loads((self.repo.root / ".cw/runtime/READY_FOR_REVIEW.json").read_text())
        self.assertEqual(self.phase.id, manifest["phase"])
        self.assertEqual(list(self.phase.artifacts), manifest["artifacts"])
        self.assertEqual([], manifest["checks_executed"])
        self.assertNotIn("verification_receipt", manifest)

    def test_parallel_implementer_session_is_rejected(self):
        create_session(self.repo.root, self.repo.workflow, self.phase)
        with self.assertRaises(CwError) as caught:
            create_session(self.repo.root, self.repo.workflow, self.phase)
        self.assertEqual(ErrorCode.LOCKED, caught.exception.code)

    def test_stale_implementer_session_requires_repair(self):
        create_session(self.repo.root, self.repo.workflow, self.phase)
        path = session_path(self.repo.root)
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["owner_pid"] = 2_147_483_647
        path.write_text(json.dumps(payload), encoding="utf-8")
        with self.assertRaises(CwError) as caught:
            create_session(self.repo.root, self.repo.workflow, self.phase)
        self.assertEqual(ErrorCode.INVALID_STATE, caught.exception.code)
        self.assertIn("repair", caught.exception.hint)

    def test_repair_removes_stale_session_without_readiness(self):
        from cw.core.initialize import repair

        create_session(self.repo.root, self.repo.workflow, self.phase)
        path = session_path(self.repo.root)
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["owner_pid"] = 2_147_483_647
        path.write_text(json.dumps(payload), encoding="utf-8")
        repair(self.repo.root)
        self.assertFalse(path.exists())

    def test_readiness_without_active_session_fails_closed(self):
        self.repo.artifact()
        self.repo.ready()
        session_path(self.repo.root).unlink()
        validation = validate_phase(self.repo.root, self.repo.workflow, self.phase)
        self.assertFalse(validation.passed)
        self.assertIn("no active implementer session", validation.errors[0])

    def test_repair_rebinds_orphan_readiness_after_retained_revision(self):
        from cw.core.initialize import repair

        self.repo.artifact(content="first version\n")
        create_session(self.repo.root, self.repo.workflow, self.phase)
        self.repo.ready()
        report = run_review(
            self.repo.root,
            self.repo.workflow,
            self.phase,
            self.repo.state(),
            FakeAdapter(result(decision="REVISE", status="FAIL")),
        )
        self.assertEqual("REVISE", report["decision"])
        review_path = load_state(self.repo.root)["last_review"]
        review_bytes = (self.repo.root / review_path).read_bytes()

        self.repo.artifact(content="revised implementation\n")
        self.repo.ready()
        orphan = self.repo.root / ".cw/runtime/READY_FOR_REVIEW.json"
        original_orphan = orphan.read_bytes()
        session_path(self.repo.root).unlink()
        state = load_state(self.repo.root)
        state["last_error"] = "PROTECTED_PATH_MODIFIED: Semantic review evidence does not match repository state"
        state.setdefault("history", []).append({
            "timestamp": "2026-08-13T09:42:07Z",
            "phase": self.phase.id,
            "action": "protected_path_violation",
        })
        transition(self.repo.root, state, WorkflowState.ERROR)

        backup = repair(self.repo.root)
        repaired = load_state(self.repo.root)
        readiness = json.loads(orphan.read_text(encoding="utf-8"))
        session = json.loads(session_path(self.repo.root).read_text(encoding="utf-8"))
        self.assertEqual("READY_FOR_REVIEW", repaired["status"])
        self.assertEqual(1, repaired["attempt"])
        self.assertIsNone(repaired["last_error"])
        self.assertEqual(review_path, repaired["last_review"])
        self.assertEqual(session["session_id"], readiness["session_id"])
        self.assertNotEqual(original_orphan, orphan.read_bytes())
        self.assertEqual(review_bytes, (self.repo.root / review_path).read_bytes())
        self.assertEqual(original_orphan, (backup / "runtime/READY_FOR_REVIEW.json").read_bytes())
        self.assertTrue(validate_phase(self.repo.root, self.repo.workflow, self.phase).passed)

        session_before = session_path(self.repo.root).read_bytes()
        # A second repair is a separate CLI process in production. Model the
        # first repair process having exited rather than treating this test
        # runner's still-live PID as an active implementer.
        session = json.loads(session_before)
        session["owner_pid"] = 2_147_483_647
        atomic_json(session_path(self.repo.root), session)
        repair(self.repo.root)
        session_after = json.loads(session_path(self.repo.root).read_text(encoding="utf-8"))
        self.assertEqual(session["session_id"], session_after["session_id"])

    def test_readiness_requires_schema_version(self):
        self.repo.artifact()
        self.repo.ready()
        readiness = self.repo.root / ".cw/runtime/READY_FOR_REVIEW.json"
        payload = json.loads(readiness.read_text(encoding="utf-8"))
        payload.pop("schema_version")
        readiness.write_text(json.dumps(payload), encoding="utf-8")
        validation = validate_phase(self.repo.root, self.repo.workflow, self.phase)
        self.assertFalse(validation.passed)
        self.assertIn("schema version is invalid", validation.errors[0])

    def test_semantic_review_consumes_readiness_and_session(self):
        self.repo.artifact()
        create_session(self.repo.root, self.repo.workflow, self.phase)
        self.repo.ready()
        run_review(self.repo.root, self.repo.workflow, self.phase, self.repo.state(), FakeAdapter(result()))
        self.assertFalse(session_path(self.repo.root).exists())
        self.assertFalse((self.repo.root / ".cw/runtime/READY_FOR_REVIEW.json").exists())

    def test_infrastructure_error_preserves_retryable_session(self):
        self.repo.artifact()
        session = create_session(self.repo.root, self.repo.workflow, self.phase)
        self.repo.ready()
        failure = CwError("network", ErrorCode.REVIEWER_NETWORK_ERROR)
        with self.assertRaises(CwError):
            run_review(
                self.repo.root, self.repo.workflow, self.phase, self.repo.state(),
                FakeAdapter(error=failure),
            )
        self.assertEqual(session["session_id"], json.loads(session_path(self.repo.root).read_text())["session_id"])
        self.assertTrue((self.repo.root / ".cw/runtime/READY_FOR_REVIEW.json").exists())


if __name__ == "__main__":
    unittest.main()
