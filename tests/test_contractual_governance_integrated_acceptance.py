from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
from contextlib import redirect_stdout
from dataclasses import asdict
from io import StringIO
from pathlib import Path

from cw.agents.reviewer import run_review
from cw.checks.cargo_vendor_inventory import (
    CARGO_REFERENCE_SCHEMA,
    cargo_reference_sha256,
)
from cw.checks.deterministic import validate_phase
from cw.cli.main import main
from cw.core.artifact_adoption import (
    ADOPTION_AUTHORIZATION,
    apply_candidate_adoption,
    create_candidate_adoption_proposal,
    diagnose_project_scope,
)
from cw.core.audit import audit_history
from cw.core.authorization import (
    Actor,
    ActorOrigin,
    OperationContext,
    issue_user_authorization,
)
from cw.core.build import controller_command_prefix, controller_hook_command
from cw.core.completion import contract_hash
from cw.core.content_inventory import inventory_content_tree, reference_manifest_sha256
from cw.core.errors import CwError
from cw.core.governed_content_references import (
    CONTENT_REFERENCE_AUTHORIZATION,
    CONTENT_REFERENCE_INPUT_SCHEMA,
    apply_content_reference_proposal,
    create_content_reference_proposal,
)
from cw.core.initialize import initialize
from cw.core.models import WorkflowState
from cw.core.plan_amendment import (
    ACTIVE_AMENDMENT_AUTHORIZATION,
    apply_active_review_scope_amendment,
    create_active_review_scope_proposal,
)
from cw.core.protected_metadata_reconciliation import (
    AUTHORIZATION_ACTION,
    RUNTIME_BINDING_AUTHORIZATION,
    apply_protected_metadata_reconciliation,
    apply_runtime_binding,
    create_protected_metadata_reconciliation_proposal,
    create_runtime_binding_proposal,
    recover_protected_metadata_reconciliation,
)
from cw.core.revisions import active_revision
from cw.core.state import bind_plan, load_state, transition
from cw.core.utils import sha256_file
from cw.core.workflow import (
    load_workflow,
    workflow_hash,
    write_workflow,
)
from tests.helpers import FakeAdapter

FIXTURE = Path(__file__).parent / "fixtures" / "contractual-governance" / "legacy-approved-plan.json"


def _authorize(action: str, proposal: dict) -> OperationContext:
    actor = Actor("fixture-human", ActorOrigin.HUMAN_CLI, explicit_user_intent=True)
    grant = issue_user_authorization(
        action=action,
        resource_id=proposal["proposal_sha256"],
        operation_id=proposal["proposal_id"],
        actor=actor,
    )
    return OperationContext(proposal["proposal_id"], actor, action, grant)


def _cargo_reference_bundle(root: Path, destination: Path) -> None:
    registry = "registry+https://github.com/rust-lang/crates.io-index"
    checksum = "a" * 64
    manifest = (
        '[package]\nname = "fixture"\nversion = "1.0.0"\nedition = "2021"\n\n'
        '[dependencies]\nserde = { version = "1.0", features = ["derive"] }\n'
    )
    (root / "Cargo.toml").write_text(manifest, encoding="utf-8")
    (root / ".cargo").mkdir(parents=True, exist_ok=True)
    (root / ".cargo/config.toml").write_text(
        '[source.crates-io]\nreplace-with = "vendored-sources"\n'
        '[source.vendored-sources]\ndirectory = "vendor/registry"\n',
        encoding="utf-8",
    )
    (root / "vendor/registry/serde-1.0.0/src").mkdir(parents=True)
    source = b"pub fn fixture_serialize() {}\n"
    (root / "vendor/registry/serde-1.0.0/src/lib.rs").write_bytes(source)
    package_files = {"src/lib.rs": hashlib.sha256(source).hexdigest()}
    (root / "vendor/registry/serde-1.0.0/.cargo-checksum.json").write_text(
        json.dumps({"package": checksum, "files": package_files}, sort_keys=True),
        encoding="utf-8",
    )
    (root / "Cargo.lock").write_text(
        'version = 4\n\n[[package]]\nname = "fixture"\nversion = "1.0.0"\n'
        f'dependencies = ["serde 1.0.0 ({registry})"]\n\n'
        '[[package]]\nname = "serde"\nversion = "1.0.0"\n'
        f'source = "{registry}"\nchecksum = "{checksum}"\n',
        encoding="utf-8",
    )
    entries = []
    inventory = inventory_content_tree(root / "vendor/registry", root_reference="vendor/registry", entry_sink=entries.append)
    reference = {
        "schema": CARGO_REFERENCE_SCHEMA,
        "reference_id": "integrated-synthetic-cargo-reference",
        "manifest_path": "Cargo.toml",
        "manifest_sha256": hashlib.sha256((root / "Cargo.toml").read_bytes()).hexdigest(),
        "lock_path": "Cargo.lock",
        "lock_sha256": hashlib.sha256((root / "Cargo.lock").read_bytes()).hexdigest(),
        "config_path": ".cargo/config.toml",
        "config_sha256": hashlib.sha256((root / ".cargo/config.toml").read_bytes()).hexdigest(),
        "vendor_path": "vendor/registry",
        "vendor_root_sha256": inventory["root"]["sha256"],
        "vendor_manifest_sha256": reference_manifest_sha256(entries, root_sha256=inventory["root"]["sha256"]),
        "packages": [{"name": "serde", "version": "1.0.0", "source": registry, "checksum": checksum}],
    }
    reference["reference_sha256"] = cargo_reference_sha256(reference)
    destination.write_text(json.dumps({
        "schema": CONTENT_REFERENCE_INPUT_SCHEMA,
        "reference": reference,
        "expected_entries": [asdict(item) for item in entries],
        "source_claim": "synthetic regression fixture; authenticity and provenance are not asserted",
    }, sort_keys=True), encoding="utf-8")


def _legacy_hooks(root: Path) -> None:
    hooks = root / ".codex/hooks.json"
    data = json.loads(hooks.read_text(encoding="utf-8"))
    for group in data["hooks"]["Stop"]:
        for item in group["hooks"]:
            if item.get("type") == "command":
                item["command"] = "cw review --hook"
    hooks.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    phase_gate = root / ".codex/hooks/phase_gate.py"
    source = phase_gate.read_text(encoding="utf-8")
    source = source.replace(
        next(line for line in source.splitlines() if line.startswith("CONTROLLER_COMMAND:")),
        "CONTROLLER_COMMAND: list[str] = []",
        1,
    )
    phase_gate.write_text(source, encoding="utf-8")


def _set_fixture_controller_to_current_runtime(root: Path) -> None:
    hooks = root / ".codex/hooks.json"
    document = json.loads(hooks.read_text(encoding="utf-8"))
    for group in document["hooks"]["Stop"]:
        for item in group["hooks"]:
            if item.get("type") == "command":
                item["command"] = controller_hook_command()
    hooks.write_text(json.dumps(document, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    phase_gate = root / ".codex/hooks/phase_gate.py"
    source = phase_gate.read_text(encoding="utf-8")
    current_line = next(line for line in source.splitlines() if line.startswith("CONTROLLER_COMMAND:"))
    source = source.replace(
        current_line,
        f"CONTROLLER_COMMAND: list[str] = {json.dumps(controller_command_prefix())}",
        1,
    )
    phase_gate.write_text(source, encoding="utf-8")


def test_legacy_amendment_reference_runtime_scope_and_adoption_integrate_without_gate() -> None:
    temporary = tempfile.TemporaryDirectory(prefix="cw-integrated-contractual-")
    root = Path(temporary.name) / "contractual-legacy-fixture"
    root.mkdir()
    previous_cwd = Path.cwd()
    try:
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        initialize(root)
        plan = json.loads(FIXTURE.read_text(encoding="utf-8"))
        plan["phases"][0]["review_paths"].extend([
            "Cargo.toml", "Cargo.lock", ".cargo/config.toml", "vendor/**", "vendor/registry/**",
        ])
        plan["phases"][0]["review_content_policy"] = {
            "schema": "cw.review-content-policy.v1",
            "default": "individual",
            "rules": [{
                "review_path": "vendor/registry/**",
                "mode": "governed-hierarchical",
                "reference_kind": "cargo-vendor",
            }],
        }
        plan["phases"][1]["review_content_policy"] = None
        write_workflow(root / ".codex/workflow/phases.yaml", plan)
        workflow = load_workflow(root)
        state = load_state(root)
        transition(root, state, WorkflowState.PLANNING)
        bind_plan(root, state, workflow)
        state = load_state(root)
        transition(root, state, WorkflowState.PLAN_PROPOSED)
        transition(root, state, WorkflowState.READY)
        transition(root, load_state(root), WorkflowState.IN_PROGRESS)

        (root / "src/assets/branding").mkdir(parents=True)
        (root / "src/assets/branding/cw-lockup-dark.png").write_bytes(b"synthetic branding artifact\n")
        (root / "vendor").mkdir()
        (root / "vendor/release-index.json").write_text('{"fixture": true}\n', encoding="utf-8")
        reference_source = root.parent / "cargo-reference.json"
        _cargo_reference_bundle(root, reference_source)
        subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
        subprocess.run([
            "git", "-C", str(root), "-c", "user.name=CW Fixture", "-c", "user.email=cw-fixture@example.invalid",
            "commit", "-qm", "historical approved plan baseline",
        ], check=True)

        workflow = load_workflow(root)
        state = load_state(root)
        contract_sha = contract_hash(workflow.completion_target)
        criteria_before = [[criterion.id for criterion in phase.acceptance_criteria] for phase in workflow.phases]
        artifacts_before = [phase.artifacts for phase in workflow.phases]
        amendment = create_active_review_scope_proposal(
            root,
            workflow.phases[0].id,
            [],
            [],
            {},
            workflow_hash(root / ".codex/workflow/phases.yaml"),
            sha256_file(root / ".cw/state.json"),
            "Restore the historic review coverage and add the explicit D1-to-D2 review reference.",
            future_artifact_review_paths=[
                ("02-reviewer", "vendor/release-index.json", "Restore review coverage for D2's declared output."),
                ("02-reviewer", "src/assets/branding/cw-lockup-dark.png", "D2 reads the exact artifact produced by D1."),
            ],
        )
        applied_amendment = apply_active_review_scope_amendment(
            root,
            amendment["proposal_id"],
            amendment["proposal_sha256"],
            _authorize(ACTIVE_AMENDMENT_AUTHORIZATION, amendment),
        )
        assert applied_amendment["status"] == "PLAN_PROPOSED"
        amended = load_workflow(root)
        assert amended.phase("02-reviewer").artifacts == artifacts_before[1]
        assert "src/assets/branding/cw-lockup-dark.png" in amended.phase("02-reviewer").review_paths
        assert "src/assets/branding/cw-lockup-dark.png" not in amended.phase("02-reviewer").artifacts
        assert contract_hash(amended.completion_target) == contract_sha
        assert [[criterion.id for criterion in phase.acceptance_criteria] for phase in amended.phases] == criteria_before

        os.chdir(root)
        output = StringIO()
        with redirect_stdout(output):
            code = main((
                "plan", "approve", "--yes", "--expected-workflow-sha256",
                workflow_hash(root / ".codex/workflow/phases.yaml"), "--json",
            ))
        assert code == 0, output.getvalue()
        workflow = load_workflow(root)
        state = load_state(root)
        assert workflow.status == "APPROVED"
        assert state["status"] == "READY"
        assert contract_hash(workflow.completion_target) == contract_sha

        reference_proposal = create_content_reference_proposal(
            root, "01-producer", reference_source,
            "Authorize the exact synthetic Cargo vendor comparison reference.",
        )
        reference_receipt = apply_content_reference_proposal(
            root,
            reference_proposal["proposal_id"],
            reference_proposal["proposal_sha256"],
            _authorize(CONTENT_REFERENCE_AUTHORIZATION, reference_proposal),
        )
        assert reference_receipt["authority_effect"] == "none"

        _legacy_hooks(root)
        runtime_proposal = create_runtime_binding_proposal(root, "Bind the synthetic project to this verified runtime.")

        if runtime_proposal["target_runtime"].get("filesystem_identity") == "descriptor_relative_nofollow":
            def interrupt_after_first_protected_file(point: str) -> None:
                if point == "after_file:.codex/hooks.json":
                    raise RuntimeError("synthetic process interruption")

            try:
                apply_runtime_binding(
                    root,
                    runtime_proposal["proposal_id"],
                    runtime_proposal["proposal_sha256"],
                    _authorize(RUNTIME_BINDING_AUTHORIZATION, runtime_proposal),
                    failure_injector=interrupt_after_first_protected_file,
                )
            except RuntimeError as exc:
                assert str(exc) == "synthetic process interruption"
            else:
                raise AssertionError("runtime binding interruption fixture did not interrupt")
            runtime_recovery = recover_protected_metadata_reconciliation(root)
            assert runtime_recovery["committed"] is True
            assert runtime_recovery["proposal_id"] == runtime_proposal["proposal_id"]
            assert not (root / ".cw/gates/01-producer.approved.json").exists()
        else:
            before_hooks = (root / ".codex/hooks.json").read_bytes()
            before_gate = (root / ".codex/hooks/phase_gate.py").read_bytes()
            try:
                apply_runtime_binding(
                    root,
                    runtime_proposal["proposal_id"],
                    runtime_proposal["proposal_sha256"],
                    _authorize(RUNTIME_BINDING_AUTHORIZATION, runtime_proposal),
                )
            except CwError as exc:
                assert "descriptor-relative no-follow" in exc.message
            else:
                raise AssertionError("unsupported runtime binding did not fail closed")
            assert (root / ".codex/hooks.json").read_bytes() == before_hooks
            assert (root / ".codex/hooks/phase_gate.py").read_bytes() == before_gate
            assert not (root / ".cw/runtime/protected-metadata-reconciliation-transaction.json").exists()
            _set_fixture_controller_to_current_runtime(root)

        metadata_proposal = create_protected_metadata_reconciliation_proposal(
            root, "Reconcile the exact current Core-generated protected metadata after runtime binding.",
        )
        metadata_receipt = apply_protected_metadata_reconciliation(
            root,
            metadata_proposal["proposal_id"],
            metadata_proposal["proposal_sha256"],
            _authorize(AUTHORIZATION_ACTION, metadata_proposal),
        )
        assert metadata_receipt["status"] == "APPLIED"

        outside = root / "unreviewed/diagnostic-only.txt"
        outside.parent.mkdir()
        outside.write_text("diagnostic fixture\n", encoding="utf-8")
        diagnostic = diagnose_project_scope(
            root, workflow, load_state(root), workflow.phase("01-producer"),
            content_reference_id=reference_receipt["reference_id"],
            protected_metadata_reconciliation_id=metadata_proposal["proposal_id"],
        )
        assert [item["path"] for item in diagnostic["discrepancies"]] == ["unreviewed/diagnostic-only.txt"]
        assert diagnostic["authority_effect"] == "diagnostic_only"
        outside.unlink()

        adoption = create_candidate_adoption_proposal(
            root,
            workflow,
            load_state(root),
            workflow.phase("01-producer"),
            "Adopt eligible existing F1 fixture work after the exact governed amendments.",
            content_reference_id=reference_receipt["reference_id"],
            protected_metadata_reconciliation_id=metadata_proposal["proposal_id"],
        )
        assert adoption["compatibility"] == "COMPATIBLE"
        assert adoption["inventory"]["provenance"]["authorship_verified"] is False
        adopted = apply_candidate_adoption(
            root, adoption["proposal_id"], adoption["proposal_sha256"],
            _authorize(ADOPTION_AUTHORIZATION, adoption),
        )
        assert adopted["gate_created"] is False
        assert not (root / ".cw/gates/01-producer.approved.json").exists()
        validation = validate_phase(root, workflow, workflow.phase("01-producer"))
        assert validation.passed
        review_result = {
            "decision": "REVISE",
            "summary": "Synthetic regression review; not a formal CW review or gate.",
            "blocking_issues": ["Keep the fixture review historical and gate-free."],
            "blocking_criteria": [],
            "criteria": [{
                "id": "PRODUCER-C01",
                "status": "FAIL",
                "evidence": ["src/assets/branding/cw-lockup-dark.png"],
            }],
        }
        review = run_review(
            root, load_workflow(root), workflow.phase("01-producer"), load_state(root),
            adapter=FakeAdapter(review_result),
        )
        assert review["decision"] == "REVISE"
        assert "gate" not in review
        audited = audit_history(root, load_workflow(root), load_state(root))
        assert audited["reviews"] == 1
        assert audited["artifact_adoptions"] == 1
        assert audited["protected_metadata_reconciliations"] == 1
        assert not (root / ".cw/gates/01-producer.approved.json").exists()
        assert contract_hash(load_workflow(root).completion_target) == contract_sha
        assert active_revision(root, load_state(root), load_workflow(root))[0] is not None
    finally:
        os.chdir(previous_cwd)
        temporary.cleanup()
