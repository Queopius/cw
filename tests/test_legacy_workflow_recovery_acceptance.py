from __future__ import annotations

import io
import json
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from cw.agents.reviewer import run_review
from cw.cli.main import main
from cw.core.audit import audit_history
from cw.core.authorization import (
    Actor,
    ActorOrigin,
    OperationContext,
    issue_user_authorization,
)
from cw.core.completion import contract_hash
from cw.core.errors import CwError, ErrorCode
from cw.core.models import WorkflowState
from cw.core.plan_amendment import (
    ACTIVE_AMENDMENT_AUTHORIZATION,
    apply_active_review_scope_amendment,
    audit_evidence_supersessions,
    create_active_review_scope_proposal,
    prepare_active_review_scope_amendment,
    show_active_review_scope_proposal,
)
from cw.core.retry_reconciliation import list_retry_reconciliation_candidates
from cw.core.revisions import supersession_index
from cw.core.session import create_session
from cw.core.state import bind_plan, load_state, save_state, transition
from cw.core.utils import atomic_json, load_json, sha256_bytes, sha256_file
from cw.core.workflow import (
    _read_document,
    load_workflow,
    workflow_hash,
    write_workflow,
)
from tests.helpers import FakeAdapter, TempRepo

DESKTOP_ADDITIONAL_PATHS = (
    "docs/engineering/dependencies.md",
    "index.html",
    "src/security/connectivity.ts",
    "src/security/ipc.ts",
    "src/security/ipc.test.ts",
    "src-tauri/permissions/default.toml",
)


class LegacyWorkflowRecoveryAcceptanceTests(unittest.TestCase):
    """Independent, disposable reproduction of the legacy Desktop state class."""

    def setUp(self) -> None:
        self.repo = TempRepo(name="legacy-recovery-acceptance", phases=1)
        self.root = self.repo.root
        self.phase_id = "01-phase-1"
        self.artifacts = tuple(
            f"docs/accepted/area-{index % 12:02d}/artifact-{index:02d}.md"
            for index in range(20)
        )
        self.review_paths = tuple(
            f"docs/accepted/area-{index:02d}/**/*" for index in range(12)
        )
        self.requirement_ids = tuple(f"CW-{index:02d}" for index in range(1, 12))
        self._prepare_approved_contract()
        self._materialize_files()
        self.review_reference = self._create_revise_review()
        self.review_sha = sha256_file(self.root / self.review_reference)
        self.original_review = (self.root / self.review_reference).read_bytes()
        self.original_retry_events = self._record_legacy_error()

    def tearDown(self) -> None:
        self.repo.close()

    def _run_cli(self, arguments: list[str]) -> dict:
        previous = Path.cwd()
        output = io.StringIO()
        errors = io.StringIO()
        try:
            os.chdir(self.root)
            with redirect_stdout(output), redirect_stderr(errors):
                result_code = main([*arguments, "--json"])
        finally:
            os.chdir(previous)
        self.assertEqual(0, result_code, errors.getvalue())
        return json.loads(output.getvalue())

    def _prepare_approved_contract(self) -> None:
        plan_path = self.root / ".codex/workflow/phases.yaml"
        document = _read_document(plan_path)
        phase = document["phases"][0]
        phase["artifacts"] = list(self.artifacts)
        phase["review_paths"] = list(self.review_paths)
        phase["completion_requirements"] = list(self.requirement_ids)
        document["completion_target"] = {
            "id": "desktop-recovery-contract",
            "name": "Controlled desktop recovery",
            "description": "Preserve the completion boundary during legacy recovery.",
            "target_type": "controlled-recovery",
            "requirements": [
                {
                    "id": requirement_id,
                    "description": f"Blocking recovery requirement {index} remains satisfied.",
                    "severity": "blocking",
                    "evidence_expectations": [f"Verified requirement {index} evidence."],
                }
                for index, requirement_id in enumerate(self.requirement_ids, start=1)
            ],
        }
        document["workflow"]["status"] = "PROPOSED"
        write_workflow(plan_path, document)

        state = load_state(self.root)
        state["status"] = WorkflowState.PLANNING.value
        save_state(self.root, state)
        workflow = load_workflow(self.root)
        state = load_state(self.root)
        bind_plan(self.root, state, workflow)
        transition(self.root, state, WorkflowState.PLAN_PROPOSED)
        approved = self._run_cli(["plan", "approve"])
        self.assertEqual("READY", approved["status"])
        state = load_state(self.root)
        transition(self.root, state, WorkflowState.IN_PROGRESS)

    def _materialize_files(self) -> None:
        for index, relative in enumerate((*self.artifacts, *DESKTOP_ADDITIONAL_PATHS)):
            path = self.root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"fixture evidence {index}\n", encoding="utf-8")

    def _create_revise_review(self) -> str:
        workflow = load_workflow(self.root)
        phase = workflow.phase(self.phase_id)
        state = load_state(self.root)
        session = create_session(self.root, workflow, phase)
        atomic_json(self.root / ".cw/runtime/READY_FOR_REVIEW.json", {
            "schema_version": 1,
            "phase": self.phase_id,
            "status": "READY_FOR_REVIEW",
            "artifacts": list(self.artifacts),
            "checks_executed": [],
            "session_id": session["session_id"],
        })
        response = {
            "decision": "REVISE",
            "summary": "The declared review scope omits existing security and dependency files.",
            "blocking_issues": ["Add the existing omitted files to the review scope."],
            "criteria": [{
                "id": phase.acceptance_criteria[0].id,
                "status": "FAIL",
                "evidence": [f"{self.artifacts[0]}:1 scope is incomplete"],
            }],
            "blocking_criteria": [],
        }
        report = run_review(
            self.root,
            workflow,
            phase,
            state,
            FakeAdapter(response),
        )
        self.assertEqual("REVISE", report["decision"])
        review_reference = str(load_state(self.root)["last_review"])
        review = load_json(self.root / review_reference)
        active_state = load_state(self.root)
        self.assertEqual(active_state["active_plan_revision"], review["plan_revision_id"])
        self.assertEqual(
            active_state["active_plan_revision_sha256"], review["canonical_workflow_sha256"],
        )
        self.assertEqual(WorkflowState.REVISION_REQUIRED.value, active_state["status"])
        return review_reference

    def _record_legacy_error(self) -> tuple[dict, ...]:
        state = load_state(self.root)
        state["status"] = WorkflowState.ERROR.value
        state["last_error"] = (
            f"{ErrorCode.IMPLEMENTER_PROCESS_ERROR.value}: legacy implementation process stopped"
        )
        state["infrastructure_error"] = {
            "error_code": ErrorCode.IMPLEMENTER_PROCESS_ERROR.value,
            "retryable": True,
            "operation": "implementation",
            "phase": self.phase_id,
            "occurred_at": "2026-12-19T10:00:00Z",
        }
        retry_events = tuple({
            "timestamp": f"2026-12-19T10:{index:02d}:00Z",
            "phase": self.phase_id,
            "action": "retry_started",
            "operation": "implementation" if index < 4 else "review",
        } for index in range(7))
        state.setdefault("history", []).extend(retry_events)
        save_state(self.root, state)
        return retry_events

    def _assert_legacy_retry_projection(self) -> None:
        report = list_retry_reconciliation_candidates(self.root)
        observed = [
            item for item in report["candidates"]
            if item.get("reason_code") == "LEGACY_RETRY_IDENTITY_MISSING"
        ]
        self.assertEqual(7, len(observed))
        self.assertTrue(all(item["classification"] == "INDETERMINATE" for item in observed))
        self.assertTrue(all(item["retry_id"] is None for item in observed))
        self.assertEqual(WorkflowState.ERROR.value, report["state_status"])

    def _recover_revise_context(self) -> None:
        self._assert_legacy_retry_projection()
        workflow_before = (self.root / ".codex/workflow/phases.yaml").read_bytes()
        state_before_direct_amendment = sha256_file(self.root / ".cw/state.json")
        with self.assertRaises(CwError) as direct_amendment:
            prepare_active_review_scope_amendment(
                self.root,
                self.phase_id,
                list(DESKTOP_ADDITIONAL_PATHS),
                list(DESKTOP_ADDITIONAL_PATHS),
                {path: "Fixture scope addition." for path in DESKTOP_ADDITIONAL_PATHS},
                workflow_hash(self.root / ".codex/workflow/phases.yaml"),
                state_before_direct_amendment,
                "Reject direct amendment with unresolved legacy retry history.",
            )
        self.assertEqual(ErrorCode.INVALID_STATE, direct_amendment.exception.code)
        self.assertEqual(workflow_before, (self.root / ".codex/workflow/phases.yaml").read_bytes())
        self.assertEqual(state_before_direct_amendment, sha256_file(self.root / ".cw/state.json"))

        reopened = self._run_cli(["repair", "--reopen", self.phase_id])
        self.assertEqual(self.phase_id, reopened["reopened"])
        reopened_state = load_state(self.root)
        self.assertEqual(WorkflowState.IN_PROGRESS.value, reopened_state["status"])
        self.assertEqual(0, reopened_state["attempt"])
        self.assertEqual(0, reopened_state["revision_attempt"])
        reopen_event = reopened_state["history"][-1]
        self.assertEqual("reopened", reopen_event["action"])
        self.assertTrue((self.root / reopen_event["receipt"]).is_file())

        base = [
            "plan", "rebaseline", "recover",
            "--phase", self.phase_id,
            "--review-ref", self.review_reference,
            "--expected-review-sha256", self.review_sha,
            "--expected-workflow-sha256", workflow_hash(self.root / ".codex/workflow/phases.yaml"),
            "--expected-state-sha256", sha256_file(self.root / ".cw/state.json"),
            "--no-prior-gate",
            "--reason", "Restore the exact fixture REVISE transition.",
        ]
        preview = self._run_cli([*base, "--dry-run"])
        self.assertEqual("RECOVERY_PREVIEW", preview["status"])
        self.assertFalse(preview["changed"])
        self.assertEqual(WorkflowState.REVISION_REQUIRED.value, preview["resulting_status"])
        recovered = self._run_cli([*base, "--apply"])
        self.assertEqual("RECOVERED", recovered["status"])
        self.assertTrue(recovered["changed"])
        self.assertEqual(WorkflowState.REVISION_REQUIRED.value, recovered["resulting_status"])

        after = load_state(self.root)
        retry_events = tuple(
            event for event in after["history"]
            if isinstance(event, dict)
            and event.get("action") == "retry_started"
            and "retry_id" not in event
        )
        self.assertEqual(self.original_retry_events, retry_events)
        self.assertFalse(any(
            event.get("action") in {"retry_failed", "retry_completed", "retry_reconciled"}
            and event.get("retry_id") is not None
            for event in after["history"] if isinstance(event, dict)
        ))
        self.assertEqual(self.review_reference, after["last_review"])
        self.assertEqual(WorkflowState.REVISION_REQUIRED.value, after["status"])
        self.assertEqual(workflow_before, (self.root / ".codex/workflow/phases.yaml").read_bytes())
        self.assertTrue(self._gate_files() == [])
        workflow = load_workflow(self.root)
        self.assertEqual(11, len(workflow.completion_target.requirements))
        self.assertTrue(all(item.severity.value == "blocking" for item in workflow.completion_target.requirements))

    def _gate_files(self) -> list[Path]:
        gate_directory = self.root / ".cw/gates"
        return sorted(gate_directory.iterdir()) if gate_directory.exists() else []

    def test_exact_legacy_history_recovers_revise_without_synthetic_closures(self) -> None:
        self.assertEqual(20, len(load_workflow(self.root).phase(self.phase_id).artifacts))
        self.assertEqual(12, len(load_workflow(self.root).phase(self.phase_id).review_paths))
        self.assertEqual(6, len(DESKTOP_ADDITIONAL_PATHS))
        self._recover_revise_context()

    def test_additive_amendment_supersedes_incompatible_evidence_only_after_exact_authorization(self) -> None:
        self._recover_revise_context()
        workflow_before = (self.root / ".codex/workflow/phases.yaml").read_bytes()
        state_before = (self.root / ".cw/state.json").read_bytes()
        contract_before = contract_hash(load_workflow(self.root).completion_target)
        review_sha_before = sha256_file(self.root / self.review_reference)
        validation_reference = ".cw/validation/fixture-validation.json"
        atomic_json(self.root / validation_reference, {
            "schema_version": 1,
            "workflow": load_workflow(self.root).id,
            "phase": self.phase_id,
            "operation_id": "fixture-validation-operation",
            "status": "FAILED",
            "artifact_hashes": {},
        })
        justifications = {
            path: f"Include the existing {path} file in the phase review scope."
            for path in DESKTOP_ADDITIONAL_PATHS
        }
        proposal = create_active_review_scope_proposal(
            self.root,
            self.phase_id,
            list(DESKTOP_ADDITIONAL_PATHS),
            list(DESKTOP_ADDITIONAL_PATHS),
            justifications,
            workflow_hash(self.root / ".codex/workflow/phases.yaml"),
            sha256_file(self.root / ".cw/state.json"),
            "Add the six existing omitted files to the authorized phase review scope.",
        )
        self.assertEqual("PENDING", proposal["status"])
        self.assertEqual(6, len(proposal["added_artifacts"]))
        self.assertEqual(6, len(proposal["added_review_paths"]))
        self.assertEqual(contract_before, proposal["completion_contract_sha256"])
        self.assertTrue(proposal["completion_contract_preserved"])
        self.assertTrue(proposal["approval_required"])
        self.assertFalse(proposal["automatic_approval"])
        self.assertEqual(workflow_before, (self.root / ".codex/workflow/phases.yaml").read_bytes())
        self.assertEqual(state_before, (self.root / ".cw/state.json").read_bytes())
        self.assertEqual("PENDING", show_active_review_scope_proposal(self.root, proposal["proposal_id"])["status"])

        with self.assertRaises(CwError) as missing_authorization:
            apply_active_review_scope_amendment(
                self.root, proposal["proposal_id"], proposal["proposal_sha256"], None,  # type: ignore[arg-type]
            )
        self.assertEqual(ErrorCode.AUTHORIZATION_REQUIRED, missing_authorization.exception.code)
        actor = Actor("fixture-human-operator", ActorOrigin.HUMAN_CLI, explicit_user_intent=True)
        grant = issue_user_authorization(
            action=ACTIVE_AMENDMENT_AUTHORIZATION,
            resource_id=proposal["proposal_sha256"],
            operation_id=proposal["proposal_id"],
            actor=actor,
        )
        context = OperationContext(
            proposal["proposal_id"], actor, ACTIVE_AMENDMENT_AUTHORIZATION, grant,
        )
        with self.assertRaises(CwError) as wrong_sha:
            apply_active_review_scope_amendment(
                self.root, proposal["proposal_id"], "sha256:" + "0" * 64, context,
            )
        self.assertEqual(ErrorCode.AUTHORIZATION_REQUIRED, wrong_sha.exception.code)

        applied = apply_active_review_scope_amendment(
            self.root, proposal["proposal_id"], proposal["proposal_sha256"], context,
        )
        workflow_after = load_workflow(self.root)
        state_after = load_state(self.root)
        self.assertEqual("ADD_PHASE_REVIEW_SCOPE", applied["operation"])
        self.assertTrue(applied["approval_required"])
        self.assertFalse(applied["automatic_approval"])
        self.assertEqual(WorkflowState.PLAN_PROPOSED.value, state_after["status"])
        self.assertEqual("PROPOSED", workflow_after.status)
        self.assertTrue(set(DESKTOP_ADDITIONAL_PATHS).issubset(workflow_after.phase(self.phase_id).artifacts))
        self.assertTrue(set(DESKTOP_ADDITIONAL_PATHS).issubset(workflow_after.phase(self.phase_id).review_paths))
        self.assertEqual(contract_before, contract_hash(workflow_after.completion_target))
        self.assertEqual(11, len(workflow_after.completion_target.requirements))
        self.assertEqual([], self._gate_files())
        self.assertEqual(self.original_retry_events, tuple(
            event for event in state_after["history"]
            if isinstance(event, dict)
            and event.get("action") == "retry_started"
            and "retry_id" not in event
        ))

        evidence_supersessions = [
            load_json(path)
            for path in sorted((self.root / ".cw/evidence-supersessions").glob("*.json"))
        ]
        self.assertGreaterEqual(len(evidence_supersessions), 2)
        missing_record_path = (
            self.root / ".cw/evidence-supersessions" /
            f"{evidence_supersessions[0]['supersession_id']}.json"
        )
        missing_record_bytes = missing_record_path.read_bytes()
        missing_record_path.unlink()
        with self.assertRaises(CwError) as incomplete_supersession:
            audit_history(self.root, workflow_after, state_after)
        self.assertEqual(ErrorCode.SUPERSESSION_INVALID, incomplete_supersession.exception.code)
        missing_record_path.write_bytes(missing_record_bytes)
        self.assertIn("events", audit_history(self.root, workflow_after, state_after))
        superseded_review = [
            entry for entry in evidence_supersessions
            if entry.get("original_path") == self.review_reference
        ]
        self.assertEqual(1, len(superseded_review))
        self.assertEqual(review_sha_before, superseded_review[0]["original_sha256"])
        archived_review = self.root / superseded_review[0]["backup_path"]
        self.assertEqual(review_sha_before, sha256_file(archived_review))
        self.assertFalse((self.root / self.review_reference).exists())
        self.assertGreaterEqual(audit_evidence_supersessions(self.root, workflow_after, state_after), 1)
        self.assertEqual({}, supersession_index(self.root))
        self.assertIn("events", audit_history(self.root, workflow_after, state_after))

        history_without_amendment = {
            **state_after,
            "history": [
                event for event in state_after["history"]
                if not (
                    isinstance(event, dict)
                    and event.get("action") == "phase_artifacts_amended"
                    and event.get("proposal_id") == proposal["proposal_id"]
                )
            ],
        }
        with self.assertRaises(CwError) as missing_amendment_event:
            audit_history(self.root, workflow_after, history_without_amendment)
        self.assertEqual(ErrorCode.SUPERSESSION_INVALID, missing_amendment_event.exception.code)

        unlinked_reference = ".cw/reviews/unlinked-review.json"
        unlinked_backup = self.root / ".cw/backups/unlinked-supersession/unlinked-review.json"
        unlinked_backup.parent.mkdir(parents=True, exist_ok=True)
        unlinked_backup.write_bytes(b"unlinked but self-hashed review evidence\n")
        unlinked_proposal_id = "pa-" + "f" * 64
        unlinked_body = {
            "schema_version": 1,
            "kind": "phase_evidence_supersession",
            "project": workflow_after.id,
            "phase": self.phase_id,
            "previous_plan_revision": state_after["superseded_plan_revisions"][-1],
            "new_plan_revision": state_after["active_plan_revision"],
            "original_path": unlinked_reference,
            "original_sha256": sha256_file(unlinked_backup),
            "backup_path": ".cw/backups/unlinked-supersession/unlinked-review.json",
            "evidence_kind": "review",
            "reason": "A self-hashed record without an amendment operation.",
            "operator": "fixture-attacker",
            "created_at": "2026-12-20T12:00:00Z",
            "proposal_id": unlinked_proposal_id,
            "result": {
                "proposal_id": unlinked_proposal_id,
                "operation": "ADD_PHASE_REVIEW_SCOPE",
                "superseded_evidence": [unlinked_reference],
                "previous_plan_revision": state_after["superseded_plan_revisions"][-1],
                "new_plan_revision": state_after["active_plan_revision"],
            },
        }
        unlinked_id = "es-" + sha256_bytes(json.dumps(
            unlinked_body, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        ).encode("utf-8")).removeprefix("sha256:")
        unlinked_body["supersession_id"] = unlinked_id
        unlinked_record_path = self.root / ".cw/evidence-supersessions" / f"{unlinked_id}.json"
        atomic_json(unlinked_record_path, unlinked_body)
        with self.assertRaises(CwError) as unlinked:
            audit_history(self.root, workflow_after, state_after)
        self.assertEqual(ErrorCode.SUPERSESSION_INVALID, unlinked.exception.code)
        unlinked_record_path.unlink()
        unlinked_backup.unlink()
        unlinked_backup.parent.rmdir()
        self.assertIn("events", audit_history(self.root, workflow_after, state_after))

        self.assertTrue(superseded_review[0]["supersession_id"].startswith("es-"))
        supersession_record_path = (
            self.root / ".cw/evidence-supersessions" /
            f"{superseded_review[0]['supersession_id']}.json"
        )
        original_record = supersession_record_path.read_bytes()
        tampered = load_json(supersession_record_path)
        tampered["original_sha256"] = "sha256:" + "0" * 64
        atomic_json(supersession_record_path, tampered)
        with self.assertRaises(CwError):
            audit_history(self.root, workflow_after, state_after)
        supersession_record_path.write_bytes(original_record)
        self.assertIn("events", audit_history(self.root, workflow_after, state_after))


if __name__ == "__main__":
    unittest.main()
