from __future__ import annotations

import json
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from cw.core.audit import audit_history
from cw.core.authorization import (
    Actor,
    ActorOrigin,
    OperationContext,
    issue_user_authorization,
)
from cw.core.errors import CwError, ErrorCode
from cw.core.models import WorkflowState
from cw.core.retry_reconciliation import (
    RETRY_RECONCILIATION_AUTHORIZATION,
    apply_retry_reconciliation,
    preview_retry_reconciliation,
    validate_retry_reconciliation_receipt,
)
from cw.core.state import save_state
from cw.core.utils import atomic_json, sha256_bytes, sha256_file
from cw.core.workflow import workflow_hash
from tests.helpers import TempRepo


class RetryReconciliationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = TempRepo()
        self.phase_id = self.repo.workflow.phases[0].id
        self.retry_id = "rt-" + "a" * 32
        self.reason = "Supervisor stopped before recording a terminal retry result"
        self.started_at = "2026-12-20T01:00:00Z"
        self._prepare_open_retry()

    def tearDown(self) -> None:
        self.repo.close()

    def _prepare_open_retry(
        self,
        *,
        retry_id: str | None = None,
        supervisor_pid: int | None = 2147483000,
        second_open_retry: bool = False,
        diagnosis_retry_id: str | None = None,
        process_tracking: bool = True,
        operation: str = "review",
    ) -> None:
        self.repo.artifact()
        self.repo.ready()
        state = self.repo.state()
        state["history"] = [
            event for event in state.get("history", [])
            if not isinstance(event, dict) or event.get("action") != "retry_started"
        ]
        session_path = self.repo.root / ".cw/runtime/implementer-session.json"
        session = json.loads(session_path.read_text(encoding="utf-8")) if session_path.exists() else None
        selected_id = retry_id or self.retry_id
        state["status"] = WorkflowState.ERROR.value
        state["last_error"] = "REVIEWER_NETWORK_ERROR: reviewer transport failed"
        state["infrastructure_error"] = {
            "error_code": ErrorCode.REVIEWER_NETWORK_ERROR.value,
            "retryable": True,
            "operation": operation,
            "phase": self.phase_id,
            "occurred_at": "2026-12-20T00:59:00Z",
            "retry_started_at": self.started_at,
            "retry_id": diagnosis_retry_id or selected_id,
            "retry_attempt": 1,
            "retry_outcome": "started",
            "retry_started_operation": operation,
            "semantic_attempt": 0,
            "revision_attempt": 0,
        }
        started = {
            "timestamp": self.started_at,
            "phase": self.phase_id,
            "action": "retry_started",
            "operation": operation,
            "retry_id": selected_id,
            "retry_attempt": 1,
            "semantic_attempt": 0,
            "revision_attempt": 0,
        }
        if process_tracking:
            started["process_tracking"] = "cw-managed-run-v1"
        if supervisor_pid is not None:
            started["supervisor_pid"] = supervisor_pid
        if isinstance(session, dict):
            started["session_id"] = session.get("session_id")
            state["infrastructure_error"]["session_id"] = session.get("session_id")
        state["history"].append(started)
        if second_open_retry:
            second_id = "rt-" + "b" * 32
            second_started = {
                **started,
                "timestamp": "2026-12-20T01:01:00Z",
                "retry_id": second_id,
                "retry_attempt": 2,
                "supervisor_pid": 2147483001,
            }
            state["history"].append(second_started)
            state["infrastructure_error"].update({
                "retry_started_at": second_started["timestamp"],
                "retry_id": second_id,
                "retry_attempt": 2,
            })
            self.retry_id = second_id
            self.started_at = second_started["timestamp"]
        else:
            self.retry_id = selected_id
        save_state(self.repo.root, state)

    def _cas(self) -> tuple[str, str]:
        return (
            sha256_file(self.repo.root / ".cw/state.json"),
            workflow_hash(self.repo.root / ".codex/workflow/phases.yaml"),
        )

    def _preview(self) -> dict:
        state_sha, workflow_sha = self._cas()
        return preview_retry_reconciliation(
            self.repo.root,
            self.retry_id,
            self.reason,
            expected_state_sha256=state_sha,
            expected_workflow_sha256=workflow_sha,
        )

    def _apply(self, preview: dict) -> dict:
        actor = Actor("test-operator", ActorOrigin.HUMAN_CLI, explicit_user_intent=True)
        operation = OperationContext(
            self.retry_id,
            actor,
            RETRY_RECONCILIATION_AUTHORIZATION,
            issue_user_authorization(
                action=RETRY_RECONCILIATION_AUTHORIZATION,
                resource_id=preview["proposal_sha256"],
                operation_id=self.retry_id,
                actor=actor,
            ),
        )
        return apply_retry_reconciliation(
            self.repo.root,
            self.retry_id,
            self.reason,
            expected_state_sha256=preview["current_state_sha256"],
            expected_workflow_sha256=preview["current_workflow_sha256"],
            proposal_sha256=preview["proposal_sha256"],
            authorization=operation,
        )

    def test_application_requires_human_authorization_bound_to_proposal(self) -> None:
        with patch("cw.core.retry_reconciliation.process_is_alive", return_value=False):
            preview = self._preview()
            with self.assertRaises(CwError) as raised:
                apply_retry_reconciliation(
                    self.repo.root,
                    self.retry_id,
                    self.reason,
                    expected_state_sha256=preview["current_state_sha256"],
                    expected_workflow_sha256=preview["current_workflow_sha256"],
                    proposal_sha256=preview["proposal_sha256"],
                    authorization=None,
                )
        self.assertEqual(ErrorCode.AUTHORIZATION_REQUIRED, raised.exception.code)

    def test_cli_requires_exact_interactive_proposal_confirmation(self) -> None:
        from cw.cli.commands.execution import command_retry_reconcile
        from cw.ui.console import Console

        class InteractiveInput(StringIO):
            def isatty(self) -> bool:
                return True

        with patch("cw.core.retry_reconciliation.process_is_alive", return_value=False):
            preview = self._preview()
            args = SimpleNamespace(
                dry_run=False,
                apply=True,
                authorize=True,
                retry_id=self.retry_id,
                reason=self.reason,
                expected_state_sha256=preview["current_state_sha256"],
                expected_workflow_sha256=preview["current_workflow_sha256"],
                proposal_sha256=preview["proposal_sha256"],
                json=True,
            )
            output = StringIO()
            errors = StringIO()
            with (
                patch.object(sys, "stdin", InteractiveInput("sha256:" + "0" * 64 + "\n")),
                redirect_stdout(output),
                redirect_stderr(errors),
                self.assertRaises(CwError) as raised,
            ):
                command_retry_reconcile(args, Console(stream=output, quiet=True), self.repo.root)
            self.assertEqual(ErrorCode.AUTHORIZATION_REQUIRED, raised.exception.code)
            self.assertIn(preview["proposal_sha256"], errors.getvalue())
            self.assertFalse(any((self.repo.root / ".cw/retry-reconciliations").glob("*.json")))

            output = StringIO()
            errors = StringIO()
            with (
                patch.object(sys, "stdin", InteractiveInput(preview["proposal_sha256"] + "\n")),
                redirect_stdout(output),
                redirect_stderr(errors),
            ):
                code = command_retry_reconcile(args, Console(stream=output, quiet=True), self.repo.root)
        self.assertEqual(0, code)
        payload = json.loads(output.getvalue())
        self.assertEqual("INTERRUPTED", payload["classification"])
        self.assertTrue(payload["authorization_sha256"].startswith("sha256:"))

        output = StringIO()
        errors = StringIO()
        with (
            patch.object(sys, "stdin", InteractiveInput(preview["proposal_sha256"] + "\n")),
            redirect_stdout(output),
            redirect_stderr(errors),
        ):
            replay_code = command_retry_reconcile(args, Console(stream=output, quiet=True), self.repo.root)
        self.assertEqual(0, replay_code)
        self.assertEqual("ALREADY_RECONCILED", json.loads(output.getvalue())["classification"])

    def test_live_retry_supervisor_is_not_reconciled(self) -> None:
        with patch("cw.core.retry_reconciliation.process_is_alive", return_value=True):
            report = self._preview()
        self.assertEqual("ACTIVE", report["classification"])
        self.assertEqual("RETRY_SUPERVISOR_ALIVE", report["reason_code"])
        self.assertNotIn("proposal_sha256", report)

    def test_live_operation_lock_blocks_reconciliation(self) -> None:
        atomic_json(self.repo.root / ".cw/locks/operation.lock", {
            "pid": 2147483002,
            "operation": "review",
            "started_at": self.started_at,
        })
        with patch("cw.core.retry_reconciliation.process_is_alive", side_effect=lambda pid: pid == 2147483002):
            report = self._preview()
        self.assertEqual("ACTIVE", report["classification"])
        self.assertEqual("OPERATION_LOCK_OWNER_ALIVE", report["reason_code"])

    def test_live_matching_session_owner_blocks_reconciliation(self) -> None:
        state = self.repo.state()
        started = next(
            item for item in state["history"]
            if item.get("action") == "retry_started" and item.get("retry_id") == self.retry_id
        )
        session_id = started.get("session_id")
        self.assertIsInstance(session_id, str)
        session = json.loads(
            (self.repo.root / ".cw/runtime/implementer-session.json").read_text(encoding="utf-8")
        )
        owner_pid = session["owner_pid"]
        with patch(
            "cw.core.retry_reconciliation.process_is_alive",
            side_effect=lambda pid: pid == owner_pid,
        ):
            report = self._preview()
        self.assertEqual("ACTIVE", report["classification"])
        self.assertEqual("IMPLEMENTER_SESSION_OWNER_ALIVE", report["reason_code"])

    def test_live_retry_managed_child_blocks_reconciliation(self) -> None:
        atomic_json(self.repo.root / ".cw/runtime/active-run.json", {
            "schema_version": 1,
            "run_id": "run_" + "a" * 32,
            "role": "review",
            "phase": self.phase_id,
            "retry_id": self.retry_id,
            "supervisor_pid": 2147483000,
            "process_pid": 2147483004,
            "status": "RUNNING",
        })
        with patch(
            "cw.core.retry_reconciliation.process_is_alive",
            side_effect=lambda pid: pid == 2147483004,
        ):
            report = self._preview()
        self.assertEqual("ACTIVE", report["classification"])
        self.assertEqual("ACTIVE_RUN_PROCESS_ALIVE", report["reason_code"])

    def test_orphaned_retry_managed_child_is_interrupted_only_with_identity(self) -> None:
        atomic_json(self.repo.root / ".cw/runtime/active-run.json", {
            "schema_version": 1,
            "run_id": "run_" + "a" * 32,
            "role": "review",
            "phase": self.phase_id,
            "retry_id": self.retry_id,
            "supervisor_pid": 2147483000,
            "process_pid": 2147483004,
            "status": "RUNNING",
        })
        with patch("cw.core.retry_reconciliation.process_is_alive", return_value=False):
            report = self._preview()
        self.assertEqual("INTERRUPTED", report["classification"])
        self.assertEqual("OWNER_AND_MANAGED_PROCESSES_ABSENT", report["reason_code"])
        self.assertEqual(self.retry_id, report["process_observation"]["active_run"]["retry_id"])

    def test_verification_retry_review_handoff_is_correlated_by_run_identity(self) -> None:
        self._prepare_open_retry(operation="verification")
        atomic_json(self.repo.root / ".cw/runtime/active-run.json", {
            "schema_version": 1,
            "run_id": "run_" + "a" * 32,
            "role": "review",
            "phase": self.phase_id,
            "retry_id": self.retry_id,
            "supervisor_pid": 2147483000,
            "process_pid": 2147483004,
            "status": "RUNNING",
        })
        with patch("cw.core.retry_reconciliation.process_is_alive", return_value=False):
            report = self._preview()
        self.assertEqual("INTERRUPTED", report["classification"])
        self.assertEqual("review", report["process_observation"]["active_run"]["role"])

    def test_orphaned_unlinked_run_is_indeterminate(self) -> None:
        atomic_json(self.repo.root / ".cw/runtime/active-run.json", {
            "schema_version": 1,
            "run_id": "run_" + "a" * 32,
            "role": "review",
            "phase": self.phase_id,
            "retry_id": "rt-" + "b" * 32,
            "supervisor_pid": 2147483000,
            "process_pid": 2147483004,
            "status": "RUNNING",
        })
        with patch("cw.core.retry_reconciliation.process_is_alive", return_value=False):
            report = self._preview()
        self.assertEqual("INDETERMINATE", report["classification"])
        self.assertEqual("ORPHANED_RUN_IDENTITY_INSUFFICIENT", report["reason_code"])

    def test_interrupted_retry_requires_exact_authorization_and_preserves_history(self) -> None:
        before = self.repo.state()
        workflow_bytes = (self.repo.root / ".codex/workflow/phases.yaml").read_bytes()
        gate_dir = self.repo.root / ".cw/gates"
        gate_files_before = sorted(path.name for path in gate_dir.iterdir())
        with patch("cw.core.retry_reconciliation.process_is_alive", return_value=False):
            preview = self._preview()
            self.assertEqual("INTERRUPTED", preview["classification"])
            self.assertTrue(preview["proposal_sha256"].startswith("sha256:"))
            result = self._apply(preview)

        self.assertTrue(result["changed"])
        after = self.repo.state()
        self.assertEqual(before["history"], after["history"][:-1])
        self.assertEqual("retry_reconciled", after["history"][-1]["action"])
        self.assertEqual("interrupted", after["infrastructure_error"]["retry_outcome"])
        self.assertEqual(workflow_bytes, (self.repo.root / ".codex/workflow/phases.yaml").read_bytes())
        self.assertEqual(gate_files_before, sorted(path.name for path in gate_dir.iterdir()))
        self.assertEqual(before["last_review"], after["last_review"])
        self.assertEqual(before["last_gate"], after["last_gate"])
        receipt = self.repo.root / result["receipt_reference"]
        self.assertTrue(receipt.is_file())
        backup_state = self.repo.root / result["backup"] / "state.json"
        self.assertEqual(preview["current_state_sha256"], sha256_file(backup_state))
        audit_history(self.repo.root, self.repo.workflow, after)

    def test_multiple_unresolved_retries_are_indeterminate(self) -> None:
        self._prepare_open_retry(second_open_retry=True)
        report = self._preview()
        self.assertEqual("INDETERMINATE", report["classification"])
        self.assertEqual("MULTIPLE_UNRESOLVED_RETRIES", report["reason_code"])
        self.assertEqual(2, len(report["unresolved_retry_ids"]))

    def test_mismatched_durable_diagnosis_is_indeterminate(self) -> None:
        self._prepare_open_retry(diagnosis_retry_id="rt-" + "c" * 32)
        report = self._preview()
        self.assertEqual("INDETERMINATE", report["classification"])
        self.assertEqual("STATE_AND_HISTORY_DIVERGE", report["reason_code"])

    def test_missing_process_identity_is_insufficient_evidence(self) -> None:
        self._prepare_open_retry(supervisor_pid=None)
        report = self._preview()
        self.assertEqual("INDETERMINATE", report["classification"])
        self.assertEqual("OWNER_IDENTITY_MISSING", report["reason_code"])
        self.assertNotIn("proposal_sha256", report)

    def test_verification_retry_without_durable_child_tracking_is_indeterminate(self) -> None:
        self._prepare_open_retry(operation="verification")
        with patch("cw.core.retry_reconciliation.process_is_alive", return_value=False):
            report = self._preview()
        self.assertEqual("INDETERMINATE", report["classification"])
        self.assertEqual("VERIFICATION_CHILD_TRACKING_UNAVAILABLE", report["reason_code"])
        self.assertNotIn("proposal_sha256", report)

    def test_untracked_process_identity_is_insufficient_evidence(self) -> None:
        self._prepare_open_retry(process_tracking=False)
        report = self._preview()
        self.assertEqual("INDETERMINATE", report["classification"])
        self.assertEqual("MANAGED_PROCESS_TRACKING_UNAVAILABLE", report["reason_code"])

    def test_stale_state_cas_rejects_application(self) -> None:
        with patch("cw.core.retry_reconciliation.process_is_alive", return_value=False):
            preview = self._preview()
            state = self.repo.state()
            state["last_error"] += "; concurrent change"
            save_state(self.repo.root, state)
            with self.assertRaises(CwError) as raised:
                self._apply(preview)
        self.assertEqual(ErrorCode.STALE_STATE_SHA, raised.exception.code)
        receipt_dir = self.repo.root / ".cw/retry-reconciliations"
        self.assertEqual([], list(receipt_dir.glob("*.json")))

    def test_state_change_after_backup_leaves_no_receipt_or_reconciliation(self) -> None:
        from cw.core import retry_reconciliation as module

        with patch("cw.core.retry_reconciliation.process_is_alive", return_value=False):
            preview = self._preview()
            original_backup = module.backup_metadata

            def mutate_after_backup(root: Path) -> Path:
                backup = original_backup(root)
                state = self.repo.state()
                state["last_error"] += "; concurrent state change"
                save_state(root, state)
                return backup

            with (
                patch.object(module, "backup_metadata", side_effect=mutate_after_backup),
                self.assertRaises(CwError) as raised,
            ):
                self._apply(preview)
        self.assertEqual(ErrorCode.STALE_STATE_SHA, raised.exception.code)
        self.assertFalse(any(event.get("action") == "retry_reconciled" for event in self.repo.state()["history"]))
        receipt_dir = self.repo.root / ".cw/retry-reconciliations"
        self.assertEqual([], list(receipt_dir.glob("*.json")))

    def test_stale_lock_is_recovered_by_the_official_locking_mechanism(self) -> None:
        with patch("cw.core.retry_reconciliation.process_is_alive", return_value=False):
            atomic_json(self.repo.root / ".cw/locks/operation.lock", {
                "pid": 2147483003,
                "operation": "retry-review",
                "started_at": self.started_at,
            })
            preview = self._preview()
            self.assertEqual("INTERRUPTED", preview["classification"])
            self.assertEqual(
                "stale_owner_not_alive",
                preview["process_observation"]["operation_lock"]["status"],
            )
            result = self._apply(preview)
        self.assertTrue(result["changed"])
        self.assertFalse((self.repo.root / ".cw/locks/operation.lock").exists())

    def test_exact_application_is_idempotent(self) -> None:
        with patch("cw.core.retry_reconciliation.process_is_alive", return_value=False):
            preview = self._preview()
            first = self._apply(preview)
            second = self._apply(preview)
        self.assertTrue(first["changed"])
        self.assertTrue(second["idempotent_replay"])
        self.assertEqual(1, sum(
            event.get("action") == "retry_reconciled"
            and event.get("retry_id") == self.retry_id
            for event in self.repo.state()["history"]
        ))

    def test_receipt_rejects_proposal_fields_that_diverge_from_receipt(self) -> None:
        with patch("cw.core.retry_reconciliation.process_is_alive", return_value=False):
            preview = self._preview()
            result = self._apply(preview)
        receipt_path = self.repo.root / result["receipt_reference"]
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        receipt["proposal"]["reason"] = "different reason with a valid proposal hash"
        receipt["proposal_sha256"] = "sha256:" + sha256_bytes(
            json.dumps(receipt["proposal"], sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
        )
        atomic_json(receipt_path, receipt)
        state = self.repo.state()
        state["history"][-1]["receipt_sha256"] = sha256_file(receipt_path)
        save_state(self.repo.root, state)

        with self.assertRaises(CwError) as raised:
            audit_history(self.repo.root, self.repo.workflow, state)
        self.assertEqual(ErrorCode.INVALID_STATE, raised.exception.code)

    def test_audit_links_durable_diagnostic_to_reconciliation_event(self) -> None:
        with patch("cw.core.retry_reconciliation.process_is_alive", return_value=False):
            preview = self._preview()
            self._apply(preview)
        state = self.repo.state()
        state["infrastructure_error"]["retry_reconciliation"] = ".cw/retry-reconciliations/rt-" + "f" * 32 + ".json"
        save_state(self.repo.root, state)

        with self.assertRaises(CwError) as raised:
            audit_history(self.repo.root, self.repo.workflow, state)
        self.assertEqual(ErrorCode.INVALID_STATE, raised.exception.code)

    def test_audit_rejects_reconciliation_diagnostic_identity_mismatches(self) -> None:
        with patch("cw.core.retry_reconciliation.process_is_alive", return_value=False):
            preview = self._preview()
            self._apply(preview)
        original = self.repo.state()
        mutations = {
            "retry_attempt": 2,
            "phase": "other-phase",
            "retry_started_operation": "implementation",
            "session_id": "f" * 32,
        }
        for field, value in mutations.items():
            with self.subTest(field=field):
                state = json.loads(json.dumps(original))
                state["infrastructure_error"][field] = value
                with self.assertRaises(CwError) as raised:
                    audit_history(self.repo.root, self.repo.workflow, state)
                self.assertEqual(ErrorCode.INVALID_STATE, raised.exception.code)

    def test_receipt_rejects_changed_backup_plan(self) -> None:
        with patch("cw.core.retry_reconciliation.process_is_alive", return_value=False):
            preview = self._preview()
            result = self._apply(preview)
        backup_plan = self.repo.root / result["backup"] / "phases.yaml"
        backup_plan.write_bytes(backup_plan.read_bytes() + b"\n# altered after backup\n")
        receipt_path = self.repo.root / result["receipt_reference"]

        with self.assertRaises(CwError) as raised:
            validate_retry_reconciliation_receipt(
                self.repo.root,
                result["receipt_reference"],
                sha256_file(receipt_path),
                retry_id=self.retry_id,
                retry_attempt=1,
                operation="review",
                phase=self.phase_id,
            )
        self.assertEqual(ErrorCode.INTEGRITY_ERROR, raised.exception.code)

    def test_receipt_rejects_application_process_observation_divergence(self) -> None:
        with patch("cw.core.retry_reconciliation.process_is_alive", return_value=False):
            preview = self._preview()
            result = self._apply(preview)
        receipt_path = self.repo.root / result["receipt_reference"]
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        receipt["application_observation"]["supervisor_pid"] = 2147483999
        atomic_json(receipt_path, receipt)

        with self.assertRaises(CwError) as raised:
            validate_retry_reconciliation_receipt(
                self.repo.root,
                result["receipt_reference"],
                sha256_file(receipt_path),
                retry_id=self.retry_id,
                retry_attempt=1,
                operation="review",
                phase=self.phase_id,
            )
        self.assertEqual(ErrorCode.INVALID_STATE, raised.exception.code)

    def test_receipt_rejects_boolean_integer_fields(self) -> None:
        with patch("cw.core.retry_reconciliation.process_is_alive", return_value=False):
            preview = self._preview()
            result = self._apply(preview)
        receipt_path = self.repo.root / result["receipt_reference"]
        original = json.loads(receipt_path.read_text(encoding="utf-8"))

        def canonical(value: dict) -> str:
            return "sha256:" + sha256_bytes(
                json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
            )

        for field in ("schema_version", "retry_attempt", "retry_start_index"):
            with self.subTest(field=field):
                receipt = json.loads(json.dumps(original))
                if field == "schema_version":
                    receipt[field] = True
                else:
                    receipt[field] = True
                    receipt["proposal"][field] = True
                    receipt["proposal_sha256"] = canonical(receipt["proposal"])
                    receipt["authorization"]["resource_id"] = receipt["proposal_sha256"]
                    receipt["authorization_sha256"] = canonical(receipt["authorization"])
                atomic_json(receipt_path, receipt)
                with self.assertRaises(CwError) as raised:
                    validate_retry_reconciliation_receipt(
                        self.repo.root,
                        result["receipt_reference"],
                        sha256_file(receipt_path),
                        retry_id=self.retry_id,
                        retry_attempt=1,
                        operation="review",
                        phase=self.phase_id,
                    )
                self.assertEqual(ErrorCode.INVALID_STATE, raised.exception.code)

    def test_receipt_written_before_state_failure_can_resume_without_second_backup(self) -> None:
        from cw.core import retry_reconciliation as module

        with patch("cw.core.retry_reconciliation.process_is_alive", return_value=False):
            preview = self._preview()
            with (
                patch.object(module, "save_state", side_effect=OSError("injected state write failure")),
                self.assertRaises(OSError),
            ):
                self._apply(preview)
            receipt_dir = self.repo.root / ".cw/retry-reconciliations"
            self.assertEqual(1, len(list(receipt_dir.glob("*.json"))))
            backup_dir = self.repo.root / ".cw/backups"
            backup_count = len(list(backup_dir.iterdir()))
            atomic_json(self.repo.root / ".cw/locks/operation.lock", {
                "pid": 2147483005,
                "operation": "retry-reconcile",
                "started_at": self.started_at,
            })
            result = self._apply(preview)
        self.assertTrue(result["changed"])
        self.assertEqual(backup_count, len(list(backup_dir.iterdir())))
        audit_history(self.repo.root, self.repo.workflow, self.repo.state())


if __name__ == "__main__":
    unittest.main()
