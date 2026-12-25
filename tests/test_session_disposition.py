from __future__ import annotations

import hashlib
import io
import json
import os
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from cw.cli.main import main
from cw.core.authorization import (
    Actor,
    ActorOrigin,
    OperationContext,
    issue_user_authorization,
)
from cw.core.errors import CwError, ErrorCode
from cw.core.session import create_session, readiness_path, session_path
from cw.core.session_disposition import (
    AUTHORIZATION_ACTION,
    apply_session_disposition,
    create_session_disposition_proposal,
    prepare_session_disposition,
    recover_session_disposition_transaction,
    show_session_disposition_proposal,
)
from cw.core.state import load_state
from cw.core.utils import atomic_json
from cw.core.workflow import load_workflow
from tests.helpers import TempRepo


class SessionDispositionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = TempRepo(phases=2)
        self.previous = Path.cwd()
        os.chdir(self.repo.root)
        self.phase = self.repo.workflow.phases[0]
        self.run_id = "run_" + "a" * 32
        self.session = create_session(self.repo.root, self.repo.workflow, self.phase, run_id=self.run_id)
        self.session["owner_pid"] = 2_000_000_000
        atomic_json(session_path(self.repo.root), self.session)
        self.session_bytes = session_path(self.repo.root).read_bytes()
        self.readiness = {
            "schema_version": 1,
            "session_id": self.session["session_id"],
            "phase": self.phase.id,
            "status": "READY_FOR_REVIEW",
            "artifacts": list(self.phase.artifacts),
            "checks_executed": [],
        }
        atomic_json(readiness_path(self.repo.root), self.readiness)
        self.readiness_bytes = readiness_path(self.repo.root).read_bytes()
        run_directory = self.repo.root / ".cw/logs/runs"
        run_directory.mkdir(parents=True, exist_ok=True)
        self.run_record = {
            "schema_version": 1,
            "run_id": self.run_id,
            "role": "implementation",
            "phase": self.phase.id,
            "session_id": self.session["session_id"],
            "status": "COMPLETED",
            "finished_at": "2026-12-21T12:00:00Z",
            "supervisor_pid": 2_000_000_001,
            "process_pid": 2_000_000_002,
            "project_change_observation": {"status": "unavailable", "reason": "baseline unavailable"},
        }
        atomic_json(run_directory / f"{self.run_id}.json", self.run_record)
        self.run_events = run_directory / f"{self.run_id}.jsonl"
        self.run_events.write_text(
            json.dumps({"run_id": self.run_id, "phase": self.phase.id, "event_type": "PROCESS_COMPLETED"}) + "\n",
            encoding="utf-8",
        )
        self.run_bytes = (run_directory / f"{self.run_id}.json").read_bytes()
        self.run_events_bytes = self.run_events.read_bytes()

    def tearDown(self) -> None:
        os.chdir(self.previous)
        self.repo.close()

    def propose(self) -> dict:
        return create_session_disposition_proposal(self.repo.root)

    def authorization(self, proposal: dict, *, resource_id: str | None = None, lifetime: int = 300) -> OperationContext:
        actor = Actor("test-operator", ActorOrigin.HUMAN_CLI, explicit_user_intent=True)
        grant = issue_user_authorization(
            action=AUTHORIZATION_ACTION,
            resource_id=resource_id or proposal["proposal_sha256"],
            operation_id=proposal["proposal_id"],
            actor=actor,
            lifetime_seconds=lifetime,
        )
        return OperationContext(proposal["proposal_id"], actor, AUTHORIZATION_ACTION, grant)

    def apply(self, proposal: dict, authorization: OperationContext | None = None, **kwargs):
        return apply_session_disposition(
            self.repo.root,
            proposal["proposal_id"],
            proposal["proposal_sha256"],
            authorization or self.authorization(proposal),
            **kwargs,
        )

    def test_preview_and_proposal_bind_identity_revision_inputs_and_effects(self) -> None:
        preview = prepare_session_disposition(self.repo.root)
        self.assertEqual("DRY_RUN", preview["status"])
        self.assertTrue(preview["approval_required"])
        self.assertFalse(preview["persisted"])
        self.assertEqual("unavailable", preview["observation"]["status"])
        self.assertEqual("not_alive", preview["process_observation"]["session_owner_status"])
        self.assertIn("leave workflow phase", " ".join(preview["effects"]))
        self.assertEqual(self.session_bytes, session_path(self.repo.root).read_bytes())
        self.assertEqual(self.readiness_bytes, readiness_path(self.repo.root).read_bytes())

        proposal = self.propose()
        self.assertEqual("PENDING", proposal["status"])
        self.assertEqual(proposal["proposal_sha256"], show_session_disposition_proposal(self.repo.root, proposal["proposal_id"])["proposal_sha256"])
        self.assertEqual(
            "sha256:" + hashlib.sha256(self.run_events_bytes).hexdigest(),
            proposal["inputs"]["run_events"]["sha256"],
        )
        self.assertEqual(proposal["review_identity"]["history_sha256"], preview["review_identity"]["history_sha256"])

    def test_public_cli_preview_and_proposal_modes(self) -> None:
        preview_output = io.StringIO()
        with redirect_stdout(preview_output):
            preview_code = main(["repair", "--dispose-session", "--dry-run", "--json"])
        self.assertEqual(0, preview_code)
        self.assertEqual("DRY_RUN", json.loads(preview_output.getvalue())["status"])

        proposal_output = io.StringIO()
        with redirect_stdout(proposal_output):
            proposal_code = main(["repair", "--dispose-session", "--propose", "--json"])
        self.assertEqual(0, proposal_code)
        self.assertEqual("PENDING", json.loads(proposal_output.getvalue())["status"])

    def test_live_session_and_active_run_are_rejected_without_writes(self) -> None:
        with (
            patch("cw.core.session_disposition.process_is_alive", return_value=True),
            self.assertRaises(CwError) as caught,
        ):
            prepare_session_disposition(self.repo.root)
        self.assertEqual(ErrorCode.LOCKED, caught.exception.code)

        atomic_json(self.repo.root / ".cw/runtime/active-run.json", {"run_id": self.run_id, "schema_version": 1})
        with self.assertRaises(CwError) as caught:
            prepare_session_disposition(self.repo.root)
        self.assertEqual(ErrorCode.LOCKED, caught.exception.code)

    def test_wrong_project_identity_is_rejected(self) -> None:
        identity_path = self.repo.root / ".cw/project.json"
        identity = json.loads(identity_path.read_text(encoding="utf-8"))
        identity["project_id"] = "other-project"
        atomic_json(identity_path, identity)
        with self.assertRaises(CwError) as caught:
            prepare_session_disposition(self.repo.root)
        self.assertEqual(ErrorCode.WORKFLOW_PROJECT_MISMATCH, caught.exception.code)

    def test_only_completed_matching_unavailable_run_is_eligible(self) -> None:
        run_path = self.repo.root / ".cw/logs/runs" / f"{self.run_id}.json"
        run = json.loads(run_path.read_text(encoding="utf-8"))
        run["project_change_observation"] = {"status": "tracking"}
        atomic_json(run_path, run)
        with self.assertRaises(CwError):
            prepare_session_disposition(self.repo.root)

        run["project_change_observation"] = {"status": "unavailable"}
        run["session_id"] = "f" * 32
        atomic_json(run_path, run)
        with self.assertRaises(CwError):
            prepare_session_disposition(self.repo.root)

    def test_stale_input_and_state_cas_are_rejected(self) -> None:
        proposal = self.propose()
        readiness_path(self.repo.root).write_bytes(self.readiness_bytes + b" ")
        with self.assertRaises(CwError) as caught:
            self.apply(proposal)
        self.assertEqual(ErrorCode.OPERATION_CONFLICT, caught.exception.code)
        self.assertTrue(session_path(self.repo.root).exists())

        readiness_path(self.repo.root).write_bytes(self.readiness_bytes)
        proposal = self.propose()
        state = load_state(self.repo.root)
        state["test_concurrent_change"] = True
        atomic_json(self.repo.root / ".cw/state.json", state)
        with self.assertRaises(CwError):
            self.apply(proposal)
        self.assertTrue(session_path(self.repo.root).exists())

    def test_wrong_and_stale_authorization_are_rejected(self) -> None:
        proposal = self.propose()
        with self.assertRaises(CwError) as caught:
            apply_session_disposition(
                self.repo.root, proposal["proposal_id"], "sha256:" + "0" * 64,
                self.authorization(proposal, resource_id="sha256:" + "0" * 64),
            )
        self.assertEqual(ErrorCode.AUTHORIZATION_REQUIRED, caught.exception.code)

        stale = self.authorization(proposal, lifetime=1)
        import time
        time.sleep(1.05)
        with self.assertRaises(CwError) as caught:
            self.apply(proposal, stale)
        self.assertEqual(ErrorCode.AUTHORIZATION_REQUIRED, caught.exception.code)
        self.assertTrue(session_path(self.repo.root).exists())

    def test_apply_preserves_session_readiness_run_and_state_history_in_backup(self) -> None:
        proposal = self.propose()
        state_before = load_state(self.repo.root)
        result = self.apply(proposal)
        self.assertEqual("APPLIED", result["status"])
        self.assertFalse(result["gate_created"])
        self.assertFalse(result["acceptance_granted"])
        self.assertFalse(session_path(self.repo.root).exists())
        self.assertFalse(readiness_path(self.repo.root).exists())
        backup = self.repo.root / result["backup"]
        self.assertEqual(self.session_bytes, (backup / "runtime/implementer-session.json").read_bytes())
        self.assertEqual(self.readiness_bytes, (backup / "runtime/READY_FOR_REVIEW.json").read_bytes())
        self.assertEqual(self.run_bytes, (backup / f"logs/runs/{self.run_id}.json").read_bytes())
        self.assertEqual(self.run_events_bytes, (backup / f"logs/runs/{self.run_id}.jsonl").read_bytes())
        state_after = load_state(self.repo.root)
        for field in ("current_phase", "status", "attempt", "revision_attempt", "last_review", "last_gate", "last_error", "infrastructure_error"):
            self.assertEqual(state_before.get(field), state_after.get(field), field)
        self.assertEqual(state_before["history"] + [state_after["history"][-1]], state_after["history"])
        self.assertEqual("session_disposition_applied", state_after["history"][-1]["action"])
        from cw.core.state import validate_state
        validate_state(self.repo.root, state_after, load_workflow(self.repo.root))
        self.assertEqual(proposal["proposal_id"], show_session_disposition_proposal(self.repo.root, proposal["proposal_id"])["proposal_id"])

        replay = self.apply(proposal)
        self.assertTrue(replay["idempotent_replay"])
        self.assertEqual(state_after["history"], load_state(self.repo.root)["history"])

    def test_interruption_after_transaction_receipt_state_and_cleanup_recovers(self) -> None:
        for stage in ("after_transaction", "after_receipt", "after_state", "after_inputs_removed"):
            with self.subTest(stage=stage):
                if stage != "after_transaction":
                    # A fresh repository is used for every interruption point.
                    self.tearDown()
                    self.setUp()
                proposal = self.propose()

                def interrupt(current: str, expected_stage: str = stage) -> None:
                    if current == expected_stage:
                        raise OSError(f"interrupted at {expected_stage}")

                with self.assertRaises(OSError):
                    self.apply(proposal, failure_injector=interrupt)
                result = recover_session_disposition_transaction(self.repo.root)
                self.assertEqual("RECOVERED", result["status"])
                self.assertFalse((self.repo.root / ".cw/runtime/session-disposition-transaction.json").exists())
                self.assertFalse(session_path(self.repo.root).exists())
                self.assertFalse(readiness_path(self.repo.root).exists())
                self.assertEqual("session_disposition_applied", load_state(self.repo.root)["history"][-1]["action"])

    def test_corrupt_backup_blocks_recovery_and_keeps_transaction(self) -> None:
        proposal = self.propose()

        def interrupt(stage: str) -> None:
            if stage == "after_transaction":
                raise OSError("simulated interruption")

        with self.assertRaises(OSError):
            self.apply(proposal, failure_injector=interrupt)
        transaction = json.loads((self.repo.root / ".cw/runtime/session-disposition-transaction.json").read_text(encoding="utf-8"))
        backup_state = self.repo.root / transaction["backup"] / "state.json"
        backup_state.write_bytes(backup_state.read_bytes() + b" ")
        with self.assertRaises(CwError):
            recover_session_disposition_transaction(self.repo.root)
        self.assertTrue((self.repo.root / ".cw/runtime/session-disposition-transaction.json").exists())
        self.assertTrue(session_path(self.repo.root).exists())

    def test_corrupt_proposal_and_session_fail_closed(self) -> None:
        proposal = self.propose()
        proposal_path = self.repo.root / ".cw/session-disposition-proposals" / f"{proposal['proposal_id']}.json"
        proposal["phase"] = "wrong-phase"
        proposal_path.write_text(json.dumps(proposal), encoding="utf-8")
        with self.assertRaises(CwError):
            show_session_disposition_proposal(self.repo.root, proposal["proposal_id"])

        session_path(self.repo.root).write_bytes(b"not-json")
        with self.assertRaises(CwError):
            prepare_session_disposition(self.repo.root)


if __name__ == "__main__":
    unittest.main()
