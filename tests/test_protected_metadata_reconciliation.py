from __future__ import annotations

import json
import subprocess
import unittest
from dataclasses import replace

from cw.core.audit import audit_history
from cw.core.authorization import (
    Actor,
    ActorOrigin,
    OperationContext,
    issue_user_authorization,
)
from cw.core.errors import CwError
from cw.core.protected_metadata_reconciliation import (
    AUTHORIZATION_ACTION,
    PROTECTED_PATHS,
    TRANSACTION,
    apply_protected_metadata_reconciliation,
    create_protected_metadata_reconciliation_proposal,
    prepare_protected_metadata_reconciliation,
    recover_protected_metadata_reconciliation,
    show_protected_metadata_reconciliation_proposal,
)
from cw.core.revisions import persist_revision, revision_payload
from cw.core.state import load_state, save_state
from cw.core.workflow import _read_document, load_workflow
from tests.helpers import TempRepo


def _revisioned_repo() -> TempRepo:
    repo = TempRepo()
    document = _read_document(repo.root / ".codex/workflow/phases.yaml")
    revision = revision_payload(
        repo.root,
        document,
        parent_revision_id=None,
        actor_id="test-operator",
        actor_origin=ActorOrigin.HUMAN_CLI.value,
    )
    persist_revision(repo.root, revision)
    state = load_state(repo.root)
    state["active_plan_revision"] = revision["plan_revision_id"]
    state["active_plan_revision_sha256"] = revision["canonical_workflow_sha256"]
    save_state(repo.root, state)
    return repo


def _authorization(proposal: dict, *, expired: bool = False) -> OperationContext:
    actor = Actor("test-operator", ActorOrigin.HUMAN_CLI, explicit_user_intent=True)
    grant = issue_user_authorization(
        action=AUTHORIZATION_ACTION,
        resource_id=proposal["proposal_sha256"],
        operation_id=proposal["proposal_id"],
        actor=actor,
    )
    if expired:
        grant = replace(grant, expires_at="2000-01-01T00:00:00Z")
    return OperationContext(proposal["proposal_id"], actor, AUTHORIZATION_ACTION, grant)


class ProtectedMetadataReconciliationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = _revisioned_repo()

    def tearDown(self) -> None:
        self.repo.close()

    def test_exact_metadata_requires_authorization_and_grants_no_gate(self) -> None:
        preview = prepare_protected_metadata_reconciliation(self.repo.root, "Verify generated project metadata")
        self.assertEqual(list(PROTECTED_PATHS), [item["path"] for item in preview["entries"]])
        proposal = create_protected_metadata_reconciliation_proposal(self.repo.root, "Verify generated project metadata")
        with self.assertRaises(CwError):
            apply_protected_metadata_reconciliation(
                self.repo.root, proposal["proposal_id"], proposal["proposal_sha256"],
                OperationContext(proposal["proposal_id"], Actor("test-operator", ActorOrigin.HUMAN_CLI, True), AUTHORIZATION_ACTION),
            )
        result = apply_protected_metadata_reconciliation(
            self.repo.root, proposal["proposal_id"], proposal["proposal_sha256"], _authorization(proposal),
        )
        self.assertEqual("APPLIED", result["status"])
        self.assertFalse(result["gate_created"])
        self.assertFalse(result["acceptance_granted"])
        state = load_state(self.repo.root)
        self.assertEqual("IN_PROGRESS", state["status"])
        self.assertEqual(1, audit_history(self.repo.root, load_workflow(self.repo.root), state)["events"])
        for relative in PROTECTED_PATHS:
            self.assertTrue((self.repo.root / result["backup"] / "protected-codex" / relative.removeprefix(".codex/")).is_file())
        replay = apply_protected_metadata_reconciliation(
            self.repo.root, proposal["proposal_id"], proposal["proposal_sha256"], _authorization(proposal),
        )
        self.assertTrue(replay["idempotent_replay"])

    def test_external_metadata_change_is_never_reconciled_as_managed(self) -> None:
        for relative in PROTECTED_PATHS[:-1]:
            with self.subTest(path=relative):
                fresh = _revisioned_repo()
                try:
                    path = fresh.root / relative
                    path.write_bytes(path.read_bytes() + b"\nexternal change\n")
                    with self.assertRaises(CwError):
                        prepare_protected_metadata_reconciliation(fresh.root, "Reject an external metadata change")
                    self.assertFalse(any((fresh.root / ".cw/protected-metadata-proposals").iterdir()))
                finally:
                    fresh.close()

    def test_workflow_hash_or_identity_mismatch_blocks_proposal(self) -> None:
        plan = self.repo.root / ".codex/workflow/phases.yaml"
        plan.write_text(plan.read_text(encoding="utf-8") + "\n# external\n", encoding="utf-8")
        with self.assertRaises(CwError):
            prepare_protected_metadata_reconciliation(self.repo.root, "Reject an unbound workflow")

    def test_project_identity_mismatch_blocks_proposal(self) -> None:
        identity_path = self.repo.root / ".cw/project.json"
        identity = json.loads(identity_path.read_text(encoding="utf-8"))
        identity["project_id"] = "foreign-project"
        identity_path.write_text(json.dumps(identity), encoding="utf-8")
        with self.assertRaises(CwError):
            prepare_protected_metadata_reconciliation(self.repo.root, "Reject another project identity")

    def test_wrong_digest_authorization_is_rejected(self) -> None:
        proposal = create_protected_metadata_reconciliation_proposal(self.repo.root, "Verify exact digest binding")
        context = _authorization(proposal)
        wrong_digest = "sha256:" + "0" * 64
        with self.assertRaises(CwError):
            apply_protected_metadata_reconciliation(
                self.repo.root, proposal["proposal_id"], wrong_digest, context,
            )

    def test_active_session_blocks_reconciliation(self) -> None:
        from cw.core.session import create_session

        create_session(self.repo.root, self.repo.workflow, self.repo.workflow.phases[0])
        with self.assertRaises(CwError):
            prepare_protected_metadata_reconciliation(self.repo.root, "Do not reconcile while executing")

    def test_stale_proposal_and_expired_authorization_are_rejected(self) -> None:
        proposal = create_protected_metadata_reconciliation_proposal(self.repo.root, "Verify exact generated metadata")
        path = self.repo.root / ".codex/prompts/reviewer.md"
        path.write_text(path.read_text(encoding="utf-8") + "\nchanged\n", encoding="utf-8")
        self.assertEqual("STALE", show_protected_metadata_reconciliation_proposal(self.repo.root, proposal["proposal_id"])["status"])
        with self.assertRaises(CwError):
            apply_protected_metadata_reconciliation(
                self.repo.root, proposal["proposal_id"], proposal["proposal_sha256"], _authorization(proposal, expired=True),
            )

    def test_interruption_after_transaction_aborts_without_authority(self) -> None:
        proposal = create_protected_metadata_reconciliation_proposal(self.repo.root, "Exercise transaction rollback")

        def interrupt(stage: str) -> None:
            if stage == "after_transaction":
                raise RuntimeError("simulated interruption")

        with self.assertRaises(RuntimeError):
            apply_protected_metadata_reconciliation(
                self.repo.root, proposal["proposal_id"], proposal["proposal_sha256"], _authorization(proposal),
                failure_injector=interrupt,
            )
        self.assertTrue((self.repo.root / TRANSACTION).is_file())
        self.assertEqual("IN_PROGRESS", load_state(self.repo.root)["status"])
        self.assertFalse(recover_protected_metadata_reconciliation(self.repo.root)["committed"])
        self.assertEqual("PENDING", show_protected_metadata_reconciliation_proposal(self.repo.root, proposal["proposal_id"])["status"])

    def test_interruption_after_state_recovers_receipt_and_history(self) -> None:
        proposal = create_protected_metadata_reconciliation_proposal(self.repo.root, "Exercise transaction completion")

        def interrupt(stage: str) -> None:
            if stage == "after_state":
                raise RuntimeError("simulated interruption")

        with self.assertRaises(RuntimeError):
            apply_protected_metadata_reconciliation(
                self.repo.root, proposal["proposal_id"], proposal["proposal_sha256"], _authorization(proposal),
                failure_injector=interrupt,
            )
        recovered = recover_protected_metadata_reconciliation(self.repo.root)
        self.assertTrue(recovered["committed"])
        self.assertEqual("APPLIED", show_protected_metadata_reconciliation_proposal(self.repo.root, proposal["proposal_id"])["status"])
        state = load_state(self.repo.root)
        self.assertEqual(1, audit_history(self.repo.root, load_workflow(self.repo.root), state)["events"])

    def test_corrupt_transaction_or_backup_fails_closed(self) -> None:
        proposal = create_protected_metadata_reconciliation_proposal(self.repo.root, "Exercise integrity checks")

        def interrupt(stage: str) -> None:
            if stage == "after_transaction":
                raise RuntimeError("simulated interruption")

        with self.assertRaises(RuntimeError):
            apply_protected_metadata_reconciliation(
                self.repo.root, proposal["proposal_id"], proposal["proposal_sha256"], _authorization(proposal),
                failure_injector=interrupt,
            )
        transaction_path = self.repo.root / TRANSACTION
        transaction_path.write_text("{}", encoding="utf-8")
        with self.assertRaises(CwError):
            recover_protected_metadata_reconciliation(self.repo.root)

    def test_modified_backup_invalidates_receipt(self) -> None:
        proposal = create_protected_metadata_reconciliation_proposal(self.repo.root, "Verify backup integrity")
        applied = apply_protected_metadata_reconciliation(
            self.repo.root, proposal["proposal_id"], proposal["proposal_sha256"], _authorization(proposal),
        )
        backup_file = self.repo.root / applied["backup"] / "protected-codex/hooks.json"
        backup_file.write_text("{}\n", encoding="utf-8")
        with self.assertRaises(CwError):
            audit_history(self.repo.root, load_workflow(self.repo.root), load_state(self.repo.root))

    def test_candidate_inventory_requires_exact_metadata_receipt(self) -> None:
        from cw.core.artifact_adoption import build_candidate_inventory

        subprocess.run(["git", "-C", str(self.repo.root), "add", "AGENTS.md"], check=True)
        subprocess.run([
            "git", "-C", str(self.repo.root),
            "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
            "commit", "-qm", "fixture baseline",
        ], check=True)
        proposal = create_protected_metadata_reconciliation_proposal(self.repo.root, "Bind managed metadata to candidate")
        applied = apply_protected_metadata_reconciliation(
            self.repo.root, proposal["proposal_id"], proposal["proposal_sha256"], _authorization(proposal),
        )
        workflow = load_workflow(self.repo.root)
        state = load_state(self.repo.root)
        phase = workflow.phase(str(state["current_phase"]))
        with self.assertRaises(CwError):
            build_candidate_inventory(self.repo.root, workflow, state, phase)
        inventory = build_candidate_inventory(
            self.repo.root, workflow, state, phase,
            protected_metadata_reconciliation_id=proposal["proposal_id"],
        )
        evidence = inventory["protected_metadata_reconciliation"]
        self.assertEqual(applied["receipt_sha256"], evidence["receipt_sha256"])
        self.assertEqual("inventory_only", evidence["authority_effect"])
        self.assertEqual([], inventory["out_of_scope_changes"])


if __name__ == "__main__":
    unittest.main()
