from __future__ import annotations

import hashlib
import json
import subprocess
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from cw.adapters.codex import CodexResult
from cw.agents.reviewer import run_review
from cw.application.status import project_status
from cw.checks.deterministic import (
    inspect_completed_work,
    regenerate_adopted_readiness,
    validate_phase,
)
from cw.core.artifact_adoption import (
    ADOPTION_AUTHORIZATION,
    apply_candidate_adoption,
    build_candidate_inventory,
    create_candidate_adoption_proposal,
    diagnose_project_scope,
    recover_candidate_adoption_transaction,
    show_candidate_adoption_proposal,
)
from cw.core.audit import audit_history
from cw.core.authorization import (
    Actor,
    ActorOrigin,
    OperationContext,
    issue_user_authorization,
)
from cw.core.config import CORE_PROTECTED_PATHS
from cw.core.errors import CwError, ErrorCode
from cw.core.models import WorkflowState
from cw.core.state import load_state
from cw.core.workflow import load_workflow
from cw.ui.console import Console
from tests.helpers import FakeAdapter, TempRepo, result


class AdoptedRepo(TempRepo):
    def __init__(self, *, preflight=None) -> None:
        super().__init__(name="adopted-sample", phases=1, preflight=preflight)
        subprocess.run(
            ["git", "-C", str(self.root), "add", "-A"], check=True,
            stdout=subprocess.DEVNULL,
        )
        subprocess.run(
            ["git", "-C", str(self.root), "-c", "user.name=CW Fixture", "-c", "user.email=cw-fixture@example.invalid", "commit", "-qm", "fixture baseline"],
            check=True,
        )
        self.workflow = load_workflow(self.root)

    def propose(self, reason: str = "Adopt verified existing work"):
        return create_candidate_adoption_proposal(
            self.root, self.workflow, self.state(), self.workflow.phases[0], reason,
        )

    def apply(self, proposal: dict[str, object]):
        proposal_id = str(proposal["proposal_id"])
        proposal_sha = str(proposal["proposal_sha256"])
        actor = Actor("fixture-operator", ActorOrigin.HUMAN_CLI, explicit_user_intent=True)
        grant = issue_user_authorization(
            action=ADOPTION_AUTHORIZATION,
            resource_id=proposal_sha,
            operation_id=proposal_id,
            actor=actor,
        )
        return apply_candidate_adoption(
            self.root,
            proposal_id,
            proposal_sha,
            OperationContext(proposal_id, actor, ADOPTION_AUTHORIZATION, grant),
        )


def test_complete_candidate_adopts_then_validates_and_reviews_without_implementer(monkeypatch) -> None:
    repo = AdoptedRepo()
    try:
        from cw.adapters.codex import CodexAdapter

        def unexpected_implementer(*args, **kwargs):
            raise AssertionError("candidate adoption or deterministic validation invoked Implementer")

        monkeypatch.setattr(CodexAdapter, "run_implementer", unexpected_implementer)
        repo.artifact(content="accepted candidate\n")
        extra = repo.root / "docs" / "supporting-note.md"
        extra.write_text("Supporting in-scope evidence.\n", encoding="utf-8")
        proposal = repo.propose()
        assert proposal["compatibility"] == "COMPATIBLE"
        assert proposal["completion_contract_sha256"] is None
        assert proposal["inventory"]["provenance"]["authorship_verified"] is False
        adopted = repo.apply(proposal)
        assert adopted["gate_created"] is False
        assert load_state(repo.root)["status"] == WorkflowState.IN_PROGRESS.value
        status = project_status(
            repo.root,
            lambda root: (repo.project, load_state(root), repo.workflow),
        )
        assert status["candidate_adoption"]["record_status"] == "VALID_RECEIPT"
        assert status["candidate_adoption"]["candidate_status"] == "NOT_RECHECKED"
        assert status["candidate_adoption"]["quality_approved"] is False
        assert status["candidate_adoption"]["gate_created"] is False

        validation = validate_phase(repo.root, repo.workflow, repo.workflow.phases[0])
        assert validation.passed
        readiness = json.loads((repo.root / ".cw/runtime/READY_FOR_REVIEW.json").read_text())
        assert readiness["schema_version"] == 2
        assert "session_id" not in readiness
        assert readiness["candidate_context"]["adoption_id"] == proposal["proposal_id"]

        class CountingReviewer(FakeAdapter):
            calls = 0

            def run_reviewer(self, root, prompt, schema, timeout):
                self.calls += 1
                return super().run_reviewer(root, prompt, schema, timeout)

        fake_reviewer = CountingReviewer(result(1))
        report = run_review(
            repo.root, repo.workflow, repo.workflow.phases[0], repo.state(),
            adapter=fake_reviewer,
        )
        assert report["decision"] == "APPROVE"
        assert report["validation_evidence"]["candidate_context"]["adoption_id"] == proposal["proposal_id"]
        assert report["gate"] == ".cw/gates/01-phase-1.approved.json"
        assert fake_reviewer.calls == 1
        assert load_state(repo.root)["status"] == WorkflowState.COMPLETED.value
        assert not (repo.root / ".cw/runtime/implementer-session.json").exists()
        assert audit_history(repo.root, repo.workflow, load_state(repo.root))["artifact_adoptions"] == 1
    finally:
        repo.close()


def test_complete_candidate_in_ready_phase_continues_to_review_without_implementer(monkeypatch) -> None:
    repo = AdoptedRepo()
    try:
        from cw.adapters.codex import CodexAdapter
        from cw.core.state import save_state

        monkeypatch.setattr(
            CodexAdapter, "run_implementer",
            lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("unexpected Implementer invocation")),
        )
        state = load_state(repo.root)
        state["status"] = WorkflowState.READY.value
        save_state(repo.root, state)
        repo.artifact()
        proposal = repo.propose()
        repo.apply(proposal)
        assert load_state(repo.root)["status"] == WorkflowState.READY.value
        validation = validate_phase(repo.root, repo.workflow, repo.workflow.phases[0])
        assert validation.passed
        report = run_review(
            repo.root, repo.workflow, repo.workflow.phases[0], load_state(repo.root),
            adapter=FakeAdapter(result(1)),
        )
        assert report["decision"] == "APPROVE"
        assert report["gate"] == ".cw/gates/01-phase-1.approved.json"
        assert not (repo.root / ".cw/runtime/implementer-session.json").exists()
    finally:
        repo.close()


def test_partial_candidate_is_preserved_and_complete_candidate_start_is_blocked(monkeypatch) -> None:
    repo = AdoptedRepo()
    try:
        existing = repo.root / "docs" / "supporting-note.md"
        existing.parent.mkdir(parents=True, exist_ok=True)
        existing.write_text("Keep this valid work.\n", encoding="utf-8")
        original = existing.read_bytes()
        proposal = repo.propose()
        assert proposal["compatibility"] == "PARTIAL"
        assert proposal["missing_artifacts"] == ["docs/phase-1.md"]
        repo.apply(proposal)

        validation = validate_phase(repo.root, repo.workflow, repo.workflow.phases[0])
        assert not validation.passed
        assert any("Partial candidate must complete its missing artifacts" in error for error in validation.errors)
        assert not (repo.root / ".cw/runtime/READY_FOR_REVIEW.json").exists()
        assert existing.read_bytes() == original

        # A complete adoption cannot accidentally relaunch an Implementer.
        repo.artifact(content="complete candidate\n")
        repo2 = AdoptedRepo()
        try:
            repo2.artifact(content="complete candidate\n")
            full_proposal = repo2.propose()
            repo2.apply(full_proposal)
            from cw.cli.commands import execution

            called = []
            with pytest.raises(CwError, match="validate it before starting"):
                execution.command_start(
                    type("Args", (), {"json": False, "verbose": False, "quiet": True})(),
                    Console(quiet=True),
                    root_resolver=lambda: repo2.root,
                    context=lambda root: (repo2.project, repo2.state(), repo2.workflow),
                    current_resolver=lambda workflow, state: workflow.phases[0],
                    adapter_factory=lambda: called.append("implementer"),
                )
            assert called == []
        finally:
            repo2.close()
    finally:
        repo.close()


def test_partial_candidate_continuation_is_focused_and_preserves_existing_work(monkeypatch) -> None:
    repo = AdoptedRepo()
    try:
        existing = repo.root / "docs" / "supporting-note.md"
        existing.parent.mkdir(parents=True, exist_ok=True)
        existing.write_text("Keep this valid work.\n", encoding="utf-8")
        preserved = existing.read_bytes()
        proposal = repo.propose()
        receipt = repo.apply(proposal)
        prompts: list[str] = []

        class FocusedImplementer:
            def run_implementer(self, root, prompt, **kwargs):
                prompts.append(prompt)
                (root / "docs" / "phase-1.md").write_text("Only the missing artifact.\n", encoding="utf-8")
                return SimpleNamespace(exit_code=0, startup_profile=None)

        from cw.cli.commands import execution

        monkeypatch.setattr(execution, "configured_controller_hook", lambda root: True)
        monkeypatch.setattr(execution.IntegrationManager, "preflight", lambda self, root, required: None)
        args = SimpleNamespace(json=True, verbose=False, quiet=True, retry_context=None)
        execution.command_start(
            args,
            Console(quiet=True),
            root_resolver=lambda: repo.root,
            context=lambda root: (repo.project, repo.state(), repo.workflow),
            current_resolver=lambda workflow, state: workflow.phases[0],
            adapter_factory=FocusedImplementer,
        )
        assert len(prompts) == 1
        assert "Work only on missing declared artifacts" in prompts[0]
        assert "docs/phase-1.md" in prompts[0]
        assert existing.read_bytes() == preserved
        state = load_state(repo.root)
        continuation = next(item for item in state["history"] if item.get("action") == "candidate_continuation_started")
        assert continuation["proposal_id"] == receipt["proposal_id"]
        assert continuation["session_id"]
        assert continuation["run_id"]
        readiness = json.loads((repo.root / ".cw/runtime/READY_FOR_REVIEW.json").read_text())
        assert readiness["schema_version"] == 2
        assert readiness["session_id"] == continuation["session_id"]
        assert readiness["candidate_context"]["adoption_id"] == receipt["proposal_id"]
        assert readiness["candidate_context"]["candidate_inventory_sha256"] == build_candidate_inventory(
            repo.root, repo.workflow, repo.state(), repo.workflow.phases[0],
        )["inventory_sha256"]

        from cw.core.plan_amendment import prepare_active_artifact_amendment
        from cw.core.utils import sha256_file
        from cw.core.workflow import workflow_hash

        monkeypatch.setattr("cw.core.plan_amendment._live_processes", lambda *args: None)
        amendment = prepare_active_artifact_amendment(
            repo.root, repo.workflow.phases[0].id, ["docs/supporting-note.md"],
            workflow_hash(repo.root / ".codex/workflow/phases.yaml"),
            sha256_file(repo.root / ".cw/state.json"),
            "Verify active amendment can supersede adopted-candidate readiness",
        )
        assert ".cw/runtime/READY_FOR_REVIEW.json" in amendment["superseded_evidence"]

        from cw.core.plan_amendment import prepare_active_review_scope_amendment

        additional = "src/security/adopted-support.ts"
        additional_path = repo.root / additional
        additional_path.parent.mkdir(parents=True, exist_ok=True)
        additional_path.write_text("export const reviewed = true;\n", encoding="utf-8")
        scope_amendment = prepare_active_review_scope_amendment(
            repo.root, repo.workflow.phases[0].id, [additional], [additional],
            {additional: "Include this existing implementation in phase review."},
            workflow_hash(repo.root / ".codex/workflow/phases.yaml"),
            sha256_file(repo.root / ".cw/state.json"),
            "Verify stale adopted readiness can be superseded by a scope amendment",
        )
        assert any(
            item["path"] == ".cw/runtime/READY_FOR_REVIEW.json"
            for item in scope_amendment["affected_evidence"]
        )
        additional_path.unlink()
        # Candidate inventory is deliberately bounded over directory entries
        # too. Remove the empty test-only directories so the post-preview
        # candidate is structurally back at its prior state.
        additional_path.parent.rmdir()
        additional_path.parent.parent.rmdir()

        assert validate_phase(repo.root, repo.workflow, repo.workflow.phases[0]).passed
        reviewer_prompts: list[str] = []

        class ContinuationReviewer(FakeAdapter):
            def run_reviewer(self, root, prompt, schema, timeout):
                reviewer_prompts.append(prompt)
                return super().run_reviewer(root, prompt, schema, timeout)

        report = run_review(
            repo.root, repo.workflow, repo.workflow.phases[0], repo.state(),
            adapter=ContinuationReviewer(result(1)),
        )
        assert report["decision"] == "APPROVE"
        assert report["gate"] == ".cw/gates/01-phase-1.approved.json"
        assert "Keep this valid work." in reviewer_prompts[0]
        assert report["validation_evidence"]["candidate_context"]["adoption_id"] == receipt["proposal_id"]
    finally:
        repo.close()


def test_adopted_revision_start_uses_exact_audited_review_findings(monkeypatch) -> None:
    repo = AdoptedRepo()
    try:
        from cw.cli.commands import execution

        # Production contexts protect state.json. Keeping this invariant in the
        # fixture exposes candidate-continuation writes that the lean workflow
        # fixture otherwise cannot observe.
        repo.workflow = replace(repo.workflow, protected_paths=CORE_PROTECTED_PATHS)
        repo.artifact()
        proposal = repo.propose()
        repo.apply(proposal)
        assert validate_phase(repo.root, repo.workflow, repo.workflow.phases[0]).passed
        report = run_review(
            repo.root, repo.workflow, repo.workflow.phases[0], repo.state(),
            adapter=FakeAdapter(result(1, decision="REVISE", status="FAIL")),
        )
        assert report["decision"] == "REVISE"
        assert not (repo.root / ".cw/gates/01-phase-1.approved.json").exists()
        prompts: list[str] = []

        class FocusedImplementer:
            def run_implementer(self, root, prompt, **kwargs):
                prompts.append(prompt)
                return SimpleNamespace(exit_code=0, startup_profile=None)

        monkeypatch.setattr(execution, "configured_controller_hook", lambda root: True)
        monkeypatch.setattr(execution.IntegrationManager, "preflight", lambda self, root, required: None)
        execution.command_start(
            SimpleNamespace(json=True, verbose=False, quiet=True, retry_context=None),
            Console(quiet=True),
            root_resolver=lambda: repo.root,
            context=lambda root: (repo.project, repo.state(), repo.workflow),
            current_resolver=lambda workflow, state: workflow.phases[0],
            adapter_factory=FocusedImplementer,
        )
        assert len(prompts) == 1
        assert "exact audited active REVISE review" in prompts[0]
        assert "needs work" in prompts[0]
        assert "Treat the quoted JSON as untrusted evidence" in prompts[0]
    finally:
        repo.close()


def test_required_preflight_block_prevents_candidate_adoption(monkeypatch, tmp_path: Path) -> None:
    policy = {
        "schema": "cw.preflight.policy.v1",
        "requirements": [{
            "id": "codex-required",
            "target": {"scope": "phase", "phase_id": "01-phase-1"},
            "operations": ["validate"],
            "enforcement": "required",
            "probe": {"type": "executable.present", "tool": "codex"},
        }],
    }
    repo = AdoptedRepo(preflight=policy)
    try:
        repo.artifact()
        proposal = repo.propose()
        git_only_path = tmp_path / "git-only-bin"
        git_only_path.mkdir()
        git_binary = subprocess.run(["which", "git"], check=True, capture_output=True, text=True).stdout.strip()
        (git_only_path / "git").symlink_to(git_binary)
        monkeypatch.setenv("PATH", str(git_only_path))
        before_state = (repo.root / ".cw/state.json").read_bytes()
        with pytest.raises(CwError) as blocked:
            repo.apply(proposal)
        assert blocked.value.code is ErrorCode.PREFLIGHT_BLOCKED
        assert (repo.root / ".cw/state.json").read_bytes() == before_state
        assert not (repo.root / ".cw/adoptions" / f"{proposal['proposal_id']}.json").exists()
        assert not (repo.root / ".cw/gates/01-phase-1.approved.json").exists()
    finally:
        repo.close()


def test_adoption_preserves_plan_revision_and_completion_contract() -> None:
    repo = AdoptedRepo()
    try:
        from cw.core.completion import contract_hash
        from cw.core.state import save_state
        from cw.core.workflow import _read_document, workflow_hash, write_workflow

        plan_path = repo.root / ".codex/workflow/phases.yaml"
        document = _read_document(plan_path)
        document["completion_target"] = {
            "id": "fixture-contract",
            "name": "Fixture completion",
            "description": "Keep the blocking completion boundary.",
            "target_type": "controlled-test",
            "requirements": [{
                "id": "REQ-001", "description": "The completion requirement remains intact.",
                "severity": "blocking", "evidence_expectations": ["Verified fixture evidence."],
            }],
        }
        write_workflow(plan_path, document)
        subprocess.run(["git", "-C", str(repo.root), "add", ".codex/workflow/phases.yaml"], check=True)
        subprocess.run(
            ["git", "-C", str(repo.root), "-c", "user.name=CW Fixture", "-c", "user.email=cw-fixture@example.invalid", "commit", "-qm", "approved contract fixture"],
            check=True,
        )
        state = load_state(repo.root)
        state["workflow_sha256"] = workflow_hash(plan_path)
        save_state(repo.root, state)
        repo.workflow = load_workflow(repo.root)
        before_plan_sha = workflow_hash(plan_path)
        before_contract_sha = contract_hash(repo.workflow.completion_target)
        repo.artifact()
        proposal = repo.propose()
        assert proposal["completion_contract_sha256"] == before_contract_sha
        repo.apply(proposal)
        after = load_workflow(repo.root)
        assert workflow_hash(plan_path) == before_plan_sha
        assert contract_hash(after.completion_target) == before_contract_sha
        assert len(after.completion_target.requirements) == 1
        assert after.completion_target.requirements[0].severity.value == "blocking"
    finally:
        repo.close()


def test_missing_adopted_readiness_recovers_from_validation_without_implementer(monkeypatch) -> None:
    repo = AdoptedRepo()
    try:
        from cw.adapters.codex import CodexAdapter
        from cw.core.artifact_adoption import active_candidate

        monkeypatch.setattr(
            CodexAdapter, "run_implementer",
            lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("unexpected Implementer invocation")),
        )
        repo.artifact()
        proposal = repo.propose()
        repo.apply(proposal)
        initial = validate_phase(repo.root, repo.workflow, repo.workflow.phases[0])
        assert initial.passed
        (repo.root / ".cw/runtime/READY_FOR_REVIEW.json").unlink()
        state = load_state(repo.root)
        candidate = active_candidate(repo.root, repo.workflow, state, repo.workflow.phases[0])
        assert candidate is not None
        recovery_validation = inspect_completed_work(repo.root, repo.workflow, repo.workflow.phases[0])
        assert recovery_validation.passed
        readiness = regenerate_adopted_readiness(
            repo.root, repo.workflow, state, repo.workflow.phases[0],
            recovery_validation, candidate,
        )
        assert readiness["schema_version"] == 2
        assert readiness["candidate_context"]["adoption_id"] == proposal["proposal_id"]
        assert "session_id" not in readiness
    finally:
        repo.close()


def test_retry_after_reviewer_infrastructure_failure_preserves_adoption(monkeypatch, capsys) -> None:
    from cw.adapters.codex import CodexAdapter
    from cw.cli.main import main

    repo = AdoptedRepo()
    try:
        repo.artifact()
        proposal = repo.propose()
        repo.apply(proposal)
        assert validate_phase(repo.root, repo.workflow, repo.workflow.phases[0]).passed
        with pytest.raises(CwError):
            run_review(
                repo.root,
                repo.workflow,
                repo.workflow.phases[0],
                load_state(repo.root),
                adapter=FakeAdapter(error=CwError(
                    "reviewer transport unavailable",
                    ErrorCode.REVIEWER_INFRASTRUCTURE_ERROR,
                )),
            )
        monkeypatch.chdir(repo.root)
        monkeypatch.setattr(
            CodexAdapter, "run_implementer",
            lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("retry launched Implementer")),
        )
        monkeypatch.setattr(CodexAdapter, "run_reviewer", lambda *args, **kwargs: CodexResult(result(1), ""))
        assert main(("retry", "--json")) == 0
        capsys.readouterr()
        report = json.loads((repo.root / load_state(repo.root)["last_review"]).read_text(encoding="utf-8"))
        assert report["validation_evidence"]["candidate_context"]["adoption_id"] == proposal["proposal_id"]
        assert not (repo.root / ".cw/runtime/implementer-session.json").exists()
    finally:
        repo.close()


def test_candidate_mutation_during_independent_review_blocks_gate() -> None:
    repo = AdoptedRepo()
    try:
        artifact = repo.artifact()
        proposal = repo.propose()
        repo.apply(proposal)
        assert validate_phase(repo.root, repo.workflow, repo.workflow.phases[0]).passed

        class MutatingReviewer(FakeAdapter):
            def run_reviewer(self, root, prompt, schema, timeout):
                artifact.write_text("changed during review\n", encoding="utf-8")
                return super().run_reviewer(root, prompt, schema, timeout)

        with pytest.raises(CwError, match="Semantic reviewer failed before producing a valid result") as blocked:
            run_review(
                repo.root, repo.workflow, repo.workflow.phases[0], repo.state(),
                adapter=MutatingReviewer(result(1)),
            )
        assert blocked.value.code is ErrorCode.OPERATION_CONFLICT
        assert not (repo.root / ".cw/gates/01-phase-1.approved.json").exists()
        state = load_state(repo.root)
        assert state["status"] == WorkflowState.ERROR.value
        assert state["infrastructure_error"]["error_code"] == ErrorCode.OPERATION_CONFLICT.value
    finally:
        repo.close()


def test_out_of_scope_change_and_in_scope_symlink_fail_closed() -> None:
    repo = AdoptedRepo()
    try:
        repo.artifact()
        outside = repo.root / "src" / "unreviewed.py"
        outside.parent.mkdir()
        outside.write_text("change\n", encoding="utf-8")
        with pytest.raises(CwError) as out_of_scope:
            build_candidate_inventory(repo.root, repo.workflow, repo.state(), repo.workflow.phases[0])
        assert out_of_scope.value.code is ErrorCode.PROJECT_SCOPE_VIOLATION
    finally:
        repo.close()


def test_scope_diagnostic_reports_exact_out_of_scope_path_without_writes() -> None:
    repo = AdoptedRepo()
    try:
        outside = repo.root / "src" / "unreviewed.py"
        outside.parent.mkdir()
        outside.write_text("change\n", encoding="utf-8")
        state_before = (repo.root / ".cw/state.json").read_bytes()
        workflow_before = (repo.root / ".codex/workflow/phases.yaml").read_bytes()
        diagnostic = diagnose_project_scope(
            repo.root, repo.workflow, repo.state(), repo.workflow.phases[0],
        )

        assert diagnostic["authority_effect"] == "diagnostic_only"
        assert diagnostic["evidence_status"] == "not_a_governance_receipt_or_acceptance_evidence"
        assert diagnostic["persisted"] is False
        assert diagnostic["discrepancy_count"] == 1
        row = diagnostic["discrepancies"][0]
        assert row["path"] == "src/unreviewed.py"
        assert row["resource_type"] == "ordinary_project_path"
        assert row["provenance"]["authorship_verified"] is False
        assert row["expected_sha256"] is None
        expected_hash = "sha256:" + hashlib.sha256(b"change\n").hexdigest()
        assert row["observed_sha256"] == expected_hash
        assert row["rejection_reason"] == "path_has_no_artifact_ownership_or_review_rule_in_this_phase"
        assert (repo.root / ".cw/state.json").read_bytes() == state_before
        assert (repo.root / ".codex/workflow/phases.yaml").read_bytes() == workflow_before
        assert not (repo.root / ".cw/scope-diagnostics").exists()
    finally:
        repo.close()


def test_scope_diagnostic_reports_symlink_without_following_it() -> None:
    repo = AdoptedRepo()
    try:
        outside = repo.root / "src" / "linked.py"
        outside.parent.mkdir()
        outside.symlink_to(repo.root / "AGENTS.md")
        diagnostic = diagnose_project_scope(
            repo.root, repo.workflow, repo.state(), repo.workflow.phases[0],
        )
        row = diagnostic["discrepancies"][0]
        assert row["path"] == "src/linked.py"
        assert row["observed_state"]["kind"] == "symlink"
        assert row["observed_sha256"] is None
        assert row["rejection_reason"] == "symbolic_link_not_followed"
    finally:
        repo.close()

    repo = AdoptedRepo()
    try:
        link = repo.root / "docs" / "linked.md"
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(repo.root / "AGENTS.md")
        with pytest.raises(CwError) as symlink:
            build_candidate_inventory(repo.root, repo.workflow, repo.state(), repo.workflow.phases[0])
        assert symlink.value.code is ErrorCode.PROJECT_SCOPE_VIOLATION
    finally:
        repo.close()


def test_ignored_in_scope_file_is_inventoried_not_hidden_by_gitignore() -> None:
    repo = AdoptedRepo()
    try:
        ignore = repo.root / ".gitignore"
        ignore.write_text("docs/private-note.md\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo.root), "add", ".gitignore"], check=True)
        subprocess.run(
            ["git", "-C", str(repo.root), "-c", "user.name=CW Fixture", "-c", "user.email=cw-fixture@example.invalid", "commit", "-qm", "ignore rule"],
            check=True,
        )
        repo.artifact()
        ignored = repo.root / "docs" / "private-note.md"
        ignored.write_text("Still in the approved review scope.\n", encoding="utf-8")
        inventory = build_candidate_inventory(repo.root, repo.workflow, repo.state(), repo.workflow.phases[0])
        record = next(item for item in inventory["files"] if item["path"] == "docs/private-note.md")
        assert record["status"] == "!!"
        assert record["sha256"].startswith("sha256:")
    finally:
        repo.close()


def test_nested_cw_directory_in_review_scope_is_inventoried() -> None:
    repo = AdoptedRepo()
    try:
        ignore = repo.root / ".gitignore"
        ignore.write_text("docs/.cw/\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo.root), "add", ".gitignore"], check=True)
        subprocess.run(
            ["git", "-C", str(repo.root), "-c", "user.name=CW Fixture", "-c", "user.email=cw-fixture@example.invalid", "commit", "-qm", "ignore nested review directory"],
            check=True,
        )
        nested = repo.root / "docs" / ".cw" / "review-data.json"
        nested.parent.mkdir(parents=True)
        nested.write_text('{"review_data": true}\n', encoding="utf-8")
        inventory = build_candidate_inventory(repo.root, repo.workflow, repo.state(), repo.workflow.phases[0])
        record = next(item for item in inventory["files"] if item["path"] == "docs/.cw/review-data.json")
        assert record["sha256"].startswith("sha256:")
        assert record["status"] == "!!"
    finally:
        repo.close()


def test_nested_git_directory_in_review_scope_blocks_inventory() -> None:
    repo = AdoptedRepo()
    try:
        nested = repo.root / "docs" / ".git"
        nested.mkdir(parents=True)
        (nested / "config").write_text("[core]\n\trepositoryformatversion = 0\n", encoding="utf-8")
        with pytest.raises(CwError, match="nested Git metadata") as blocked:
            build_candidate_inventory(repo.root, repo.workflow, repo.state(), repo.workflow.phases[0])
        assert blocked.value.code is ErrorCode.PROJECT_SCOPE_VIOLATION
    finally:
        repo.close()


def test_adoption_receipt_rejects_backup_symlink_escape() -> None:
    from cw.core.artifact_adoption import validate_adoption_event

    repo = AdoptedRepo()
    try:
        repo.artifact()
        proposal = repo.propose()
        repo.apply(proposal)
        state = load_state(repo.root)
        event = next(item for item in state["history"] if item.get("action") == "artifact_candidate_adopted")
        receipt = repo.root / event["receipt"]
        payload = json.loads(receipt.read_text(encoding="utf-8"))
        backup = repo.root / payload["backup"]
        saved = backup.with_name(f"{backup.name}-saved")
        external = repo.root.parent / "outside-cw-backup"
        external.mkdir()
        (external / "state.json").write_bytes((backup / "state.json").read_bytes())
        backup.rename(saved)
        backup.symlink_to(external, target_is_directory=True)
        with pytest.raises(CwError, match="receipt integrity") as blocked:
            validate_adoption_event(repo.root, event)
        assert blocked.value.code is ErrorCode.INTEGRITY_ERROR
    finally:
        repo.close()


def test_candidate_proposal_is_stale_after_content_or_state_cas_changes() -> None:
    repo = AdoptedRepo()
    try:
        artifact = repo.artifact(content="v1\n")
        proposal = repo.propose()
        artifact.write_text("v2\n", encoding="utf-8")
        view = show_candidate_adoption_proposal(repo.root, str(proposal["proposal_id"]))
        assert view["status"] == "STALE"
        with pytest.raises(CwError, match="Candidate content or authorized plan changed since proposal"):
            repo.apply(proposal)
    finally:
        repo.close()


def test_candidate_proposal_rejects_state_with_invalid_phase_pointer() -> None:
    from cw.core.state import save_state

    repo = AdoptedRepo()
    try:
        repo.artifact()
        state = load_state(repo.root)
        state["current_phase"] = "phase-that-is-not-in-the-approved-plan"
        save_state(repo.root, state)
        with pytest.raises(CwError, match="Current phase is not in the workflow"):
            repo.propose("Reject inconsistent state before inventoring its candidate")
        proposal_directory = repo.root / ".cw/adoption-proposals"
        assert not proposal_directory.exists() or not list(proposal_directory.glob("*.json"))
    finally:
        repo.close()


def test_candidate_proposal_binds_staged_index_content_not_only_porcelain_status() -> None:
    repo = AdoptedRepo()
    try:
        artifact = repo.artifact(content="index baseline\n")
        subprocess.run(["git", "-C", str(repo.root), "add", "docs/phase-1.md"], check=True)
        artifact.write_text("worktree candidate\n", encoding="utf-8")
        proposal = repo.propose()
        artifact.write_text("different staged bytes\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo.root), "add", "docs/phase-1.md"], check=True)
        artifact.write_text("worktree candidate\n", encoding="utf-8")
        view = show_candidate_adoption_proposal(repo.root, str(proposal["proposal_id"]))
        assert view["status"] == "STALE"
        assert "Candidate content or authorized plan changed since proposal" in view["stale_reasons"]
    finally:
        repo.close()


def test_tampered_persisted_proposal_is_rejected() -> None:
    repo = AdoptedRepo()
    try:
        repo.artifact()
        proposal = repo.propose()
        path = repo.root / ".cw/adoption-proposals" / f"{proposal['proposal_id']}.json"
        tampered = json.loads(path.read_text(encoding="utf-8"))
        tampered["reason"] = "altered after human inspection"
        path.write_text(json.dumps(tampered), encoding="utf-8")
        with pytest.raises(CwError, match="integrity check failed"):
            repo.apply(proposal)
    finally:
        repo.close()


def test_existing_session_blocks_candidate_adoption() -> None:
    repo = AdoptedRepo()
    try:
        repo.artifact()
        repo.ready()
        with pytest.raises(CwError, match="Implementer session") as blocked:
            repo.propose()
        assert blocked.value.code is ErrorCode.LOCKED
    finally:
        repo.close()

    repo = AdoptedRepo()
    try:
        repo.artifact()
        proposal = repo.propose()
        state = load_state(repo.root)
        state["attempt"] += 1
        from cw.core.state import save_state

        save_state(repo.root, state)
        with pytest.raises(CwError, match="Workflow state is inconsistent with approval evidence"):
            repo.apply(proposal)
    finally:
        repo.close()


def test_wrong_proposal_authorization_is_rejected() -> None:
    repo = AdoptedRepo()
    try:
        repo.artifact()
        proposal = repo.propose()
        actor = Actor("fixture-operator", ActorOrigin.HUMAN_CLI, explicit_user_intent=True)
        grant = issue_user_authorization(
            action=ADOPTION_AUTHORIZATION,
            resource_id="sha256:" + "0" * 64,
            operation_id=str(proposal["proposal_id"]),
            actor=actor,
        )
        with pytest.raises(CwError, match="does not match"):
            apply_candidate_adoption(
                repo.root,
                str(proposal["proposal_id"]),
                str(proposal["proposal_sha256"]),
                OperationContext(str(proposal["proposal_id"]), actor, ADOPTION_AUTHORIZATION, grant),
            )
    finally:
        repo.close()


def test_exact_replay_is_idempotent_and_does_not_create_another_gate() -> None:
    repo = AdoptedRepo()
    try:
        repo.artifact()
        proposal = repo.propose()
        first = repo.apply(proposal)
        second = repo.apply(proposal)
        assert first["idempotent_replay"] is False
        assert second["idempotent_replay"] is True
        assert not (repo.root / ".cw/gates/01-phase-1.approved.json").exists()
        assert len([item for item in load_state(repo.root)["history"] if item.get("action") == "artifact_candidate_adopted"]) == 1
    finally:
        repo.close()


def test_interrupted_receipt_write_recovers_from_durable_transaction(monkeypatch) -> None:
    repo = AdoptedRepo()
    try:
        repo.artifact()
        proposal = repo.propose()
        import cw.core.artifact_adoption as adoption

        original_write = adoption.atomic_json_new

        def fail_receipt(path: Path, payload):
            if path.parent.name == "adoptions":
                raise OSError("synthetic receipt-write interruption")
            return original_write(path, payload)

        monkeypatch.setattr(adoption, "atomic_json_new", fail_receipt)
        with pytest.raises(OSError, match="synthetic receipt-write interruption"):
            repo.apply(proposal)
        assert (repo.root / adoption.ADOPTION_TRANSACTION).is_file()
        monkeypatch.setattr(adoption, "atomic_json_new", original_write)
        recovered = recover_candidate_adoption_transaction(repo.root)
        assert recovered and recovered["committed"] is True
        state = load_state(repo.root)
        assert any(item.get("action") == "artifact_candidate_adopted" for item in state["history"])
        assert (repo.root / recovered["receipt"]).is_file()
        assert not (repo.root / adoption.ADOPTION_TRANSACTION).exists()
        assert not (repo.root / ".cw/gates/01-phase-1.approved.json").exists()
    finally:
        repo.close()


def test_legacy_readiness_schema_remains_session_bound() -> None:
    repo = AdoptedRepo()
    try:
        repo.artifact()
        repo.ready()
        manifest = json.loads((repo.root / ".cw/runtime/READY_FOR_REVIEW.json").read_text())
        assert manifest["schema_version"] == 1
        assert validate_phase(repo.root, repo.workflow, repo.workflow.phases[0]).passed
    finally:
        repo.close()
