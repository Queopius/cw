from __future__ import annotations

import hashlib
import io
import json
import os
import re
import subprocess
import time
from contextlib import redirect_stdout
from dataclasses import asdict
from pathlib import Path

import pytest

import cw.core.governed_content_references as governed
from cw.checks.cargo_vendor_inventory import (
    CARGO_REFERENCE_SCHEMA,
    cargo_reference_sha256,
)
from cw.cli.main import main
from cw.core.authorization import (
    Actor,
    ActorOrigin,
    OperationContext,
    issue_user_authorization,
)
from cw.core.content_inventory import inventory_content_tree, reference_manifest_sha256
from cw.core.errors import CwError, ErrorCode
from cw.core.state import bind_plan, load_state
from cw.core.utils import sha256_file
from cw.core.workflow import load_workflow, write_workflow
from tests.helpers import TempRepo


class GovernedReferenceRepo:
    registry = "registry+https://github.com/rust-lang/crates.io-index"
    package_checksum = "a" * 64

    def __init__(self) -> None:
        self.repo = TempRepo(name="governed-reference-fixture", phases=1)
        self.root = self.repo.root
        self._write_project()
        document = json.loads((self.root / ".codex/workflow/phases.yaml").read_text(encoding="utf-8"))
        phase = document["phases"][0]
        phase["artifacts"].extend(["Cargo.toml", "Cargo.lock", ".cargo/config.toml"])
        phase["review_paths"].extend(["Cargo.toml", "Cargo.lock", ".cargo/config.toml", "vendor/**"])
        requirement_ids = [f"DESKTOP_{index:02d}" for index in range(1, 12)]
        phase["completion_requirements"] = requirement_ids
        document["completion_target"] = {
            "id": "desktop-reference-fixture",
            "name": "Desktop reference recovery fixture",
            "description": "Preserve the blocking acceptance contract while adopting existing work.",
            "target_type": "desktop-recovery",
            "requirements": [
                {
                    "id": requirement_id,
                    "description": f"Blocking Desktop recovery requirement {index} remains unchanged.",
                    "severity": "blocking",
                    "evidence_expectations": [f"Evidence for Desktop requirement {index} is preserved."],
                }
                for index, requirement_id in enumerate(requirement_ids, start=1)
            ],
        }
        write_workflow(self.root / ".codex/workflow/phases.yaml", document)
        self.workflow = load_workflow(self.root)
        bind_plan(self.root, load_state(self.root), self.workflow)
        self.workflow = load_workflow(self.root)
        self.source = self.root.parent / "cargo-reference.json"
        self.reference_document = self._reference_document()

    def _write_project(self) -> None:
        self.package_specs = [
            ("serde", "1.0.0", self.package_checksum),
            ("tauri", "2.0.0", "b" * 64),
            ("tauri-build", "2.0.0", "c" * 64),
        ]
        (self.root / ".cargo").mkdir()
        (self.root / ".cargo/config.toml").write_text(
            '[source.crates-io]\nreplace-with = "vendored-sources"\n'
            '[source.vendored-sources]\ndirectory = "vendor"\n', encoding="utf-8",
        )

        self._write_cargo_manifest_and_lock()

    def _write_cargo_manifest_and_lock(self) -> None:
        (self.root / "Cargo.toml").write_text(
            '[package]\nname = "fixture"\nversion = "1.0.0"\n'
            'description = "Tauri-shaped governed reference fixture"\n'
            'authors = ["CW Test"]\nedition = "2021"\n\n'
            '[lib]\nname = "fixture_lib"\ncrate-type = ["staticlib", "cdylib", "rlib"]\n\n'
            '[build-dependencies]\ntauri-build = { version = "2", features = [] }\n\n'
            '[dependencies]\nserde = { version = "1.0", features = ["derive"] }\n'
            'tauri = { version = "2", features = [] }\n\n'
            '[dev-dependencies]\ntauri = { version = "2", features = ["test"] }\n',
            encoding="utf-8",
        )
        root_dependencies = ", ".join(
            f'"{name} {version} ({self.registry})"'
            for name, version, _ in self.package_specs
        )
        dependency_lines = "".join(
            f'\n[[package]]\nname = "{name}"\nversion = "{version}"\n'
            f'source = "{self.registry}"\nchecksum = "{checksum}"\n'
            for name, version, checksum in self.package_specs
        )
        (self.root / "Cargo.lock").write_text(
            'version = 4\n\n[[package]]\nname = "fixture"\nversion = "1.0.0"\n'
            f"dependencies = [{root_dependencies}]\n{dependency_lines}", encoding="utf-8",
        )
        for name, version, checksum in self.package_specs:
            package = self.root / f"vendor/{name}-{version}"
            (package / "src").mkdir(parents=True, exist_ok=True)
            file_path = package / "src/lib.rs"
            file_path.write_text(f"pub fn {name.replace('-', '_')}_fixture() {{}}\n", encoding="utf-8")
            package_files = {
                path.relative_to(package).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
                for path in sorted(package.rglob("*"))
                if path.is_file() and path.name != ".cargo-checksum.json"
            }
            (package / ".cargo-checksum.json").write_text(
                json.dumps({"package": checksum, "files": package_files}, sort_keys=True),
                encoding="utf-8",
            )

    def _reference_document(self) -> dict[str, object]:
        self._write_cargo_manifest_and_lock()
        vendor_root = self.root / "vendor"
        entries = []
        inventory = inventory_content_tree(vendor_root, root_reference="vendor", entry_sink=entries.append)
        assert inventory["status"] == "COMPLETE"
        reference: dict[str, object] = {
            "schema": CARGO_REFERENCE_SCHEMA,
            "reference_id": "operator-supplied-synthetic-reference",
            "manifest_path": "Cargo.toml",
            "manifest_sha256": hashlib.sha256((self.root / "Cargo.toml").read_bytes()).hexdigest(),
            "lock_path": "Cargo.lock",
            "lock_sha256": hashlib.sha256((self.root / "Cargo.lock").read_bytes()).hexdigest(),
            "config_path": ".cargo/config.toml",
            "config_sha256": hashlib.sha256((self.root / ".cargo/config.toml").read_bytes()).hexdigest(),
            "vendor_path": "vendor",
            "vendor_root_sha256": inventory["root"]["sha256"],
            "vendor_manifest_sha256": reference_manifest_sha256(entries, root_sha256=inventory["root"]["sha256"]),
            "packages": [
                {"name": name, "version": version, "source": self.registry, "checksum": checksum}
                for name, version, checksum in self.package_specs
            ],
        }
        reference["reference_sha256"] = cargo_reference_sha256(reference)
        self.source.write_text(json.dumps({
            "schema": governed.CONTENT_REFERENCE_INPUT_SCHEMA,
            "reference": reference,
            "expected_entries": [asdict(item) for item in entries],
            "source_claim": "synthetic fixture only; authenticity is not asserted",
        }, sort_keys=True), encoding="utf-8")
        return reference

    def propose(self):
        return governed.create_content_reference_proposal(
            self.root, self.workflow.phases[0].id, self.source, "Authorize this exact synthetic comparison baseline",
        )

    def authorize(self, proposal, *, lifetime_seconds: int = 300):
        actor = Actor("fixture-operator", ActorOrigin.HUMAN_CLI, explicit_user_intent=True)
        grant = issue_user_authorization(
            action=governed.CONTENT_REFERENCE_AUTHORIZATION,
            resource_id=proposal["proposal_sha256"],
            operation_id=proposal["proposal_id"],
            actor=actor,
            lifetime_seconds=lifetime_seconds,
        )
        return OperationContext(
            proposal["proposal_id"], actor, governed.CONTENT_REFERENCE_AUTHORIZATION, grant,
        )

    def apply_reference(self):
        proposal = self.propose()
        return governed.apply_content_reference_proposal(
            self.root, proposal["proposal_id"], proposal["proposal_sha256"], self.authorize(proposal),
        )

    def set_review_content_policy(self, mode: str = "governed-hierarchical") -> None:
        workflow_document = json.loads(
            (self.root / ".codex/workflow/phases.yaml").read_text(encoding="utf-8"),
        )
        workflow_document["phases"][0]["review_content_policy"] = {
            "schema": "cw.review-content-policy.v1",
            "default": "individual",
            "rules": [{
                "review_path": "vendor/**",
                "mode": mode,
                "reference_kind": "cargo-vendor" if mode == "governed-hierarchical" else None,
            }],
        }
        write_workflow(self.root / ".codex/workflow/phases.yaml", workflow_document)
        self.workflow = load_workflow(self.root)
        bind_plan(self.root, load_state(self.root), self.workflow)
        self.workflow = load_workflow(self.root)

    def close(self) -> None:
        self.repo.close()


def test_proposal_binds_external_reference_to_exact_plan_context_without_state_change() -> None:
    repo = GovernedReferenceRepo()
    try:
        before_state = sha256_file(repo.root / ".cw/state.json")
        before_workflow = sha256_file(repo.root / ".codex/workflow/phases.yaml")
        proposal = repo.propose()
        assert proposal["schema"] == governed.CONTENT_REFERENCE_PROPOSAL_SCHEMA
        assert proposal["reference_kind"] == "cargo-vendor"
        assert proposal["scope"]["review_paths"][-1] == "vendor/**"
        assert proposal["reference_paths"] == [".cargo/config.toml", "Cargo.lock", "Cargo.toml", "vendor"]
        assert proposal["source"]["authenticity"] == "NOT_ASSESSED"
        assert proposal["source"]["provenance"] == "OPERATOR_DECLARED_ONLY"
        assert proposal["authority_effect"] == "none"
        assert proposal["approval_required"] is True
        assert proposal["persisted"] is True
        assert sha256_file(repo.root / ".cw/state.json") == before_state
        assert sha256_file(repo.root / ".codex/workflow/phases.yaml") == before_workflow
        assert governed.show_content_reference_proposal(repo.root, proposal["proposal_id"])["status"] == "PENDING"
    finally:
        repo.close()


def test_external_reference_inside_project_and_symlink_are_rejected() -> None:
    repo = GovernedReferenceRepo()
    try:
        inside = repo.root / "reference.json"
        inside.write_bytes(repo.source.read_bytes())
        with pytest.raises(CwError) as error:
            governed.prepare_content_reference_proposal(repo.root, repo.workflow.phases[0].id, inside, "test")
        assert error.value.code is ErrorCode.PROJECT_SCOPE_VIOLATION
        if hasattr(os, "symlink"):
            linked = repo.root.parent / "linked-reference.json"
            linked.symlink_to(repo.source)
            with pytest.raises(CwError) as error:
                governed.prepare_content_reference_proposal(repo.root, repo.workflow.phases[0].id, linked, "test")
            assert error.value.code is ErrorCode.PROJECT_SCOPE_VIOLATION
    finally:
        repo.close()


def test_apply_requires_exact_human_authorization_and_creates_receipt_without_gate() -> None:
    repo = GovernedReferenceRepo()
    try:
        proposal = repo.propose()
        actor = Actor("fixture-operator", ActorOrigin.HUMAN_CLI, explicit_user_intent=True)
        with pytest.raises(CwError) as error:
            governed.apply_content_reference_proposal(
                repo.root, proposal["proposal_id"], proposal["proposal_sha256"],
                OperationContext(proposal["proposal_id"], actor, governed.CONTENT_REFERENCE_AUTHORIZATION, None),
            )
        assert error.value.code is ErrorCode.AUTHORIZATION_REQUIRED

        before_state = sha256_file(repo.root / ".cw/state.json")
        applied = governed.apply_content_reference_proposal(
            repo.root, proposal["proposal_id"], proposal["proposal_sha256"], repo.authorize(proposal),
        )
        assert applied["status"] == "AUTHORIZED_REFERENCE"
        assert applied["authority_effect"] == "none"
        assert applied["receipt_sha256"].startswith("sha256:")
        assert not (repo.root / ".cw/gates" / f"{repo.workflow.phases[0].id}.approved.json").exists()
        assert sha256_file(repo.root / ".cw/state.json") == before_state
        reference = governed.show_governed_content_reference(repo.root, applied["reference_id"])
        assert reference["status"] == "CURRENT"
        assert reference["receipt"]["backup_state_sha256"] == before_state
        assert reference["receipt"]["authority_effect"] == "none"
        loaded = governed.load_current_governed_content_reference(
            repo.root, applied["reference_id"],
            project_id=reference["context"]["project_id"],
            phase_id=reference["context"]["phase_id"],
            workflow_sha256=reference["context"]["workflow_sha256"],
            plan_revision_id=reference["context"]["plan_revision_id"],
            plan_revision_sha256=reference["context"]["plan_revision_sha256"],
            completion_contract_sha256=reference["context"]["completion_contract_sha256"],
            scope=reference["context"]["scope"],
        )
        assert loaded["reference_id"] == applied["reference_id"]
    finally:
        repo.close()


def test_history_audit_accepts_pending_and_applied_governed_reference_evidence() -> None:
    from cw.core.audit import audit_history
    from cw.core.state import load_state

    repo = GovernedReferenceRepo()
    try:
        proposal = repo.propose()
        initial_events = len(load_state(repo.root)["history"])
        pending_audit = audit_history(repo.root, repo.workflow, load_state(repo.root))
        assert pending_audit["events"] == initial_events

        applied = governed.apply_content_reference_proposal(
            repo.root, proposal["proposal_id"], proposal["proposal_sha256"], repo.authorize(proposal),
        )
        assert applied["status"] == "AUTHORIZED_REFERENCE"
        audit = audit_history(repo.root, repo.workflow, load_state(repo.root))
        assert audit["events"] == initial_events
    finally:
        repo.close()


def test_history_audit_rejects_tampered_or_orphaned_reference_receipts() -> None:
    from cw.core.audit import audit_history
    from cw.core.state import load_state

    repo = GovernedReferenceRepo()
    try:
        applied = repo.apply_reference()
        reference_path = repo.root / governed.REFERENCES / f"{applied['reference_id']}.json"
        record = json.loads(reference_path.read_text(encoding="utf-8"))
        record["receipt"]["authority_effect"] = "acceptance"
        reference_path.write_text(json.dumps(record), encoding="utf-8")
        with pytest.raises(CwError) as tampered:
            audit_history(repo.root, repo.workflow, load_state(repo.root))
        assert tampered.value.code is ErrorCode.INTEGRITY_ERROR

        # A fresh fixture proves that deleting the exact source proposal cannot
        # leave an apparently valid, orphaned governed reference.
    finally:
        repo.close()

    repo = GovernedReferenceRepo()
    try:
        applied = repo.apply_reference()
        proposal_id = "gcrp-" + applied["reference_id"].removeprefix("gcr-")
        proposal_path = repo.root / governed.REFERENCE_PROPOSALS / f"{proposal_id}.json"
        proposal_path.unlink()
        with pytest.raises(CwError) as orphaned:
            audit_history(repo.root, repo.workflow, load_state(repo.root))
        assert orphaned.value.code in {ErrorCode.INTEGRITY_ERROR, ErrorCode.SCHEMA_VALIDATION_ERROR}
    finally:
        repo.close()


def test_history_audit_rejects_unknown_adoption_subdirectories() -> None:
    from cw.core.audit import audit_history
    from cw.core.state import load_state

    repo = GovernedReferenceRepo()
    try:
        repo.apply_reference()
        (repo.root / ".cw/adoptions/unexpected").mkdir()
        with pytest.raises(CwError) as unknown:
            audit_history(repo.root, repo.workflow, load_state(repo.root))
        assert unknown.value.code is ErrorCode.INTEGRITY_ERROR
    finally:
        repo.close()


def test_exact_authorized_replay_is_idempotent() -> None:
    repo = GovernedReferenceRepo()
    try:
        proposal = repo.propose()
        authorization = repo.authorize(proposal)
        first = governed.apply_content_reference_proposal(
            repo.root, proposal["proposal_id"], proposal["proposal_sha256"], authorization,
        )
        second = governed.apply_content_reference_proposal(
            repo.root, proposal["proposal_id"], proposal["proposal_sha256"], authorization,
        )
        assert first["status"] == "AUTHORIZED_REFERENCE"
        assert second["status"] == "ALREADY_AUTHORIZED"
        assert second["idempotent_replay"] is True
        assert first["receipt_sha256"] == second["receipt_sha256"]
    finally:
        repo.close()


def test_stale_state_and_wrong_proposal_authorization_fail_closed() -> None:
    repo = GovernedReferenceRepo()
    try:
        proposal = repo.propose()
        authorization = repo.authorize(proposal)
        wrong = governed.create_content_reference_proposal(
            repo.root, repo.workflow.phases[0].id, repo.source, "Different exact proposal reason",
        )
        with pytest.raises(CwError) as error:
            governed.apply_content_reference_proposal(
                repo.root, proposal["proposal_id"], wrong["proposal_sha256"], authorization,
            )
        assert error.value.code in {ErrorCode.AUTHORIZATION_REQUIRED, ErrorCode.OPERATION_CONFLICT}
        from cw.core.state import save_state

        state = load_state(repo.root)
        state["test_observation"] = "state changed after proposal"
        save_state(repo.root, state)
        with pytest.raises(CwError) as error:
            governed.apply_content_reference_proposal(
                repo.root, proposal["proposal_id"], proposal["proposal_sha256"], authorization,
            )
        assert error.value.code is ErrorCode.OPERATION_CONFLICT
        assert not list((repo.root / ".cw/adoptions/content-references").glob("*.json"))
    finally:
        repo.close()


def test_missing_recursive_scope_blocks_reference_proposal() -> None:
    repo = GovernedReferenceRepo()
    try:
        document = json.loads((repo.root / ".codex/workflow/phases.yaml").read_text(encoding="utf-8"))
        document["phases"][0]["review_paths"].remove("vendor/**")
        write_workflow(repo.root / ".codex/workflow/phases.yaml", document)
        repo.workflow = load_workflow(repo.root)
        bind_plan(repo.root, load_state(repo.root), repo.workflow)
        repo.workflow = load_workflow(repo.root)
        with pytest.raises(CwError) as error:
            governed.prepare_content_reference_proposal(repo.root, repo.workflow.phases[0].id, repo.source, "missing scope")
        assert error.value.code is ErrorCode.PROJECT_SCOPE_VIOLATION
    finally:
        repo.close()


def test_nested_cargo_metadata_requires_explicit_phase_scope() -> None:
    repo = GovernedReferenceRepo()
    try:
        nested = repo.root / "src-tauri"
        nested.mkdir()
        manifest_path = nested / "Cargo.toml"
        lock_path = nested / "Cargo.lock"
        manifest_path.write_bytes((repo.root / "Cargo.toml").read_bytes())
        lock_path.write_bytes((repo.root / "Cargo.lock").read_bytes())

        document = json.loads(repo.source.read_text(encoding="utf-8"))
        reference = document["reference"]
        reference["manifest_path"] = "src-tauri/Cargo.toml"
        reference["manifest_sha256"] = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
        reference["lock_path"] = "src-tauri/Cargo.lock"
        reference["lock_sha256"] = hashlib.sha256(lock_path.read_bytes()).hexdigest()
        reference["reference_sha256"] = cargo_reference_sha256(reference)
        repo.source.write_text(json.dumps(document, sort_keys=True), encoding="utf-8")

        with pytest.raises(CwError) as error:
            repo.propose()
        assert error.value.code is ErrorCode.PROJECT_SCOPE_VIOLATION

        workflow_document = json.loads(
            (repo.root / ".codex/workflow/phases.yaml").read_text(encoding="utf-8"),
        )
        phase = workflow_document["phases"][0]
        phase["artifacts"].extend(["src-tauri/Cargo.toml", "src-tauri/Cargo.lock"])
        phase["review_paths"].extend(["src-tauri/Cargo.toml", "src-tauri/Cargo.lock"])
        write_workflow(repo.root / ".codex/workflow/phases.yaml", workflow_document)
        repo.workflow = load_workflow(repo.root)
        bind_plan(repo.root, load_state(repo.root), repo.workflow)
        repo.workflow = load_workflow(repo.root)

        proposal = repo.propose()
        assert proposal["reference_paths"] == [
            ".cargo/config.toml", "src-tauri/Cargo.lock", "src-tauri/Cargo.toml", "vendor",
        ]
        assert {"src-tauri/Cargo.toml", "src-tauri/Cargo.lock"}.issubset(
            proposal["scope"]["artifacts"],
        )
    finally:
        repo.close()


def test_mismatched_nested_cargo_metadata_is_rejected_before_proposal_persistence() -> None:
    repo = GovernedReferenceRepo()
    try:
        nested = repo.root / "src-tauri"
        nested.mkdir()
        manifest_path = nested / "Cargo.toml"
        manifest_path.write_bytes((repo.root / "Cargo.toml").read_bytes())

        document = json.loads(repo.source.read_text(encoding="utf-8"))
        reference = document["reference"]
        reference["manifest_path"] = "src-tauri/Cargo.toml"
        reference["manifest_sha256"] = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
        reference["lock_path"] = "Cargo.lock"
        repo.source.write_text(json.dumps(document, sort_keys=True), encoding="utf-8")

        with pytest.raises(CwError) as error:
            repo.propose()
        assert error.value.code is ErrorCode.INTEGRITY_ERROR
        proposal_dir = repo.root / governed.REFERENCE_PROPOSALS
        assert not proposal_dir.exists() or not list(proposal_dir.glob("*.json"))
    finally:
        repo.close()


def test_reference_entry_cannot_escape_its_vendor_root() -> None:
    repo = GovernedReferenceRepo()
    try:
        document = json.loads(repo.source.read_text(encoding="utf-8"))
        document["expected_entries"][0]["path"] = "../Cargo.toml"
        with pytest.raises(CwError) as error:
            governed._validate_input_document(document)
        assert error.value.code is ErrorCode.INTEGRITY_ERROR
    finally:
        repo.close()


def test_interrupted_apply_recovers_from_exact_durable_transaction(monkeypatch) -> None:
    repo = GovernedReferenceRepo()
    try:
        proposal = repo.propose()
        authorization = repo.authorize(proposal)
        original_atomic_json_new = governed.atomic_json_new

        def fail_record_creation(path, payload):
            if Path(path).parent.name == "content-references":
                raise OSError("synthetic interruption before record link")
            return original_atomic_json_new(path, payload)

        monkeypatch.setattr(governed, "atomic_json_new", fail_record_creation)
        with pytest.raises(OSError):
            governed.apply_content_reference_proposal(
                repo.root, proposal["proposal_id"], proposal["proposal_sha256"], authorization,
            )
        assert (repo.root / ".cw/runtime/content-reference-transaction.json").is_file()
        monkeypatch.setattr(governed, "atomic_json_new", original_atomic_json_new)
        recovered = governed.recover_content_reference_transaction(repo.root)
        assert recovered is not None
        assert recovered["status"] == "RECOVERED"
        assert not (repo.root / ".cw/runtime/content-reference-transaction.json").exists()
        assert governed.show_governed_content_reference(repo.root, recovered["reference_id"])["status"] == "CURRENT"
        assert governed.recover_content_reference_transaction(repo.root) is None
    finally:
        repo.close()


@pytest.mark.parametrize("mutation", ("authorization", "previous_state", "applied_at"))
def test_recovery_rejects_inconsistent_durable_transaction(monkeypatch, mutation: str) -> None:
    repo = GovernedReferenceRepo()
    try:
        proposal = repo.propose()
        authorization = repo.authorize(proposal)
        original_atomic_json_new = governed.atomic_json_new

        def fail_record_creation(path, payload):
            if Path(path).parent.name == "content-references":
                raise OSError("synthetic interruption before record link")
            return original_atomic_json_new(path, payload)

        monkeypatch.setattr(governed, "atomic_json_new", fail_record_creation)
        with pytest.raises(OSError):
            governed.apply_content_reference_proposal(
                repo.root, proposal["proposal_id"], proposal["proposal_sha256"], authorization,
            )
        transaction_path = repo.root / ".cw/runtime/content-reference-transaction.json"
        transaction = json.loads(transaction_path.read_text(encoding="utf-8"))
        if mutation == "authorization":
            transaction["authorization"]["actor_origin"] = "reviewer"
        elif mutation == "previous_state":
            transaction["previous_state_sha256"] = "sha256:" + "0" * 64
        else:
            transaction["applied_at"] = "not-a-date-time"
        transaction["transaction_sha256"] = governed._digest({
            key: value for key, value in transaction.items() if key != "transaction_sha256"
        })
        transaction_path.write_text(json.dumps(transaction), encoding="utf-8")
        monkeypatch.setattr(governed, "atomic_json_new", original_atomic_json_new)
        with pytest.raises(CwError) as error:
            governed.recover_content_reference_transaction(repo.root)
        assert error.value.code is ErrorCode.TRANSACTION_RECOVERY_REQUIRED
        assert transaction_path.exists()
        assert not list((repo.root / ".cw/adoptions/content-references").glob("*.json"))
    finally:
        repo.close()


def test_authorization_expiring_during_backup_is_rejected(monkeypatch) -> None:
    repo = GovernedReferenceRepo()
    try:
        proposal = repo.propose()
        authorization = repo.authorize(proposal, lifetime_seconds=1)
        original_backup = governed.backup_metadata

        def delayed_backup(root):
            backup = original_backup(root)
            time.sleep(1.05)
            return backup

        monkeypatch.setattr(governed, "backup_metadata", delayed_backup)
        with pytest.raises(CwError) as error:
            governed.apply_content_reference_proposal(
                repo.root, proposal["proposal_id"], proposal["proposal_sha256"], authorization,
            )
        assert error.value.code is ErrorCode.AUTHORIZATION_REQUIRED
        assert not (repo.root / ".cw/runtime/content-reference-transaction.json").exists()
        assert not list((repo.root / ".cw/adoptions/content-references").glob("*.json"))
    finally:
        repo.close()


def test_record_rejects_content_rewritten_after_reference_authorization() -> None:
    repo = GovernedReferenceRepo()
    try:
        proposal = repo.propose()
        applied = governed.apply_content_reference_proposal(
            repo.root, proposal["proposal_id"], proposal["proposal_sha256"], repo.authorize(proposal),
        )
        path = repo.root / ".cw/adoptions/content-references" / f"{applied['reference_id']}.json"
        record = json.loads(path.read_text(encoding="utf-8"))
        record["source"]["source_claim"] = "rewritten after authorization"
        record["record_sha256"] = governed._record_digest(record)
        record["receipt"]["record_sha256"] = record["record_sha256"]
        record["receipt"]["receipt_sha256"] = governed._receipt_digest(record["receipt"])
        path.write_text(json.dumps(record), encoding="utf-8")
        with pytest.raises(CwError) as error:
            governed.show_governed_content_reference(repo.root, applied["reference_id"])
        assert error.value.code is ErrorCode.INTEGRITY_ERROR
    finally:
        repo.close()


def test_public_reference_schemas_are_discoverable_in_output_envelope(monkeypatch) -> None:
    repo = GovernedReferenceRepo()
    try:
        monkeypatch.chdir(repo.root)
        output = io.StringIO()
        with redirect_stdout(output):
            code = main(("capabilities", "--output=json"))
        assert code == 0
        envelope = json.loads(output.getvalue())
        assert envelope["schema"] == "cw.output.v1"
        schemas = envelope["data"]["schemas"]
        assert schemas["content_reference_input"] == governed.CONTENT_REFERENCE_INPUT_SCHEMA
        assert schemas["content_reference_proposal"] == governed.CONTENT_REFERENCE_PROPOSAL_SCHEMA
        assert schemas["governed_content_reference"] == governed.GOVERNED_CONTENT_REFERENCE_SCHEMA
        assert schemas["content_reference_receipt"] == governed.CONTENT_REFERENCE_RECEIPT_SCHEMA
        assert schemas["review_content_policy"] == "cw.review-content-policy.v1"

        for name in (
            governed.CONTENT_REFERENCE_INPUT_SCHEMA,
            governed.CONTENT_REFERENCE_PROPOSAL_SCHEMA,
            governed.GOVERNED_CONTENT_REFERENCE_SCHEMA,
            governed.CONTENT_REFERENCE_RECEIPT_SCHEMA,
            "cw.review-content-policy.v1",
        ):
            output = io.StringIO()
            with redirect_stdout(output):
                code = main(("schema", "show", name, "--output=json"))
            assert code == 0
            schema_envelope = json.loads(output.getvalue())
            assert schema_envelope["schema"] == "cw.output.v1"
            assert schema_envelope["data"]["name"] == name
            schema = schema_envelope["data"]["schema"]
            assert schema["$id"].startswith("https://cwcli.dev/schemas/")
            pending = [schema]
            refs = []
            while pending:
                value = pending.pop()
                if isinstance(value, dict):
                    if "$ref" in value:
                        refs.append(value["$ref"])
                    pending.extend(value.values())
                elif isinstance(value, list):
                    pending.extend(value)
            assert all(ref.startswith("#/") for ref in refs)
    finally:
        repo.close()


def test_reference_becomes_stale_after_plan_context_changes() -> None:
    repo = GovernedReferenceRepo()
    try:
        proposal = repo.propose()
        applied = governed.apply_content_reference_proposal(
            repo.root, proposal["proposal_id"], proposal["proposal_sha256"], repo.authorize(proposal),
        )
        document = json.loads((repo.root / ".codex/workflow/phases.yaml").read_text(encoding="utf-8"))
        document["phases"][0]["name"] = "Changed after reference authorization"
        write_workflow(repo.root / ".codex/workflow/phases.yaml", document)
        repo.workflow = load_workflow(repo.root)
        bind_plan(repo.root, load_state(repo.root), repo.workflow)
        assert governed.show_governed_content_reference(repo.root, applied["reference_id"])["status"] == "STALE"
    finally:
        repo.close()


def test_reference_becomes_stale_when_approved_review_representation_changes() -> None:
    repo = GovernedReferenceRepo()
    try:
        repo.repo.artifact()
        repo.set_review_content_policy()
        _stage_candidate_tree(repo)
        reference = repo.apply_reference()

        repo.set_review_content_policy(mode="individual")

        assert governed.show_governed_content_reference(
            repo.root, reference["reference_id"],
        )["status"] == "STALE"
    finally:
        repo.close()


def test_unsupported_reference_input_is_rejected_without_authority() -> None:
    repo = GovernedReferenceRepo()
    try:
        repo.source.write_text(json.dumps({
            "schema": governed.CONTENT_REFERENCE_INPUT_SCHEMA,
            "reference": {"schema": "cw.unknown-reference.v9"},
            "expected_entries": [],
        }), encoding="utf-8")
        with pytest.raises(CwError) as error:
            governed.prepare_content_reference_proposal(repo.root, repo.workflow.phases[0].id, repo.source, "unsupported")
        assert error.value.code is ErrorCode.SCHEMA_VALIDATION_ERROR
        assert not (repo.root / ".cw/adoptions/content-reference-proposals").exists()
    finally:
        repo.close()


@pytest.mark.parametrize(
    ("mode", "reference_kind"),
    [
        ([], None),
        ("governed-hierarchical", {}),
    ],
)
def test_review_content_policy_rejects_malformed_scalar_types(mode, reference_kind) -> None:
    from cw.core.review_content_policy import validate_review_content_policy

    policy = {
        "schema": "cw.review-content-policy.v1",
        "default": "individual",
        "rules": [{
            "review_path": "vendor/**",
            "mode": mode,
            "reference_kind": reference_kind,
        }],
    }
    with pytest.raises(ValueError):
        validate_review_content_policy(policy, ("vendor/**",))


def _adopt_with_reference(repo: GovernedReferenceRepo, reference_id: str):
    from cw.core.artifact_adoption import (
        ADOPTION_AUTHORIZATION,
        apply_candidate_adoption,
        create_candidate_adoption_proposal,
    )

    proposal = create_candidate_adoption_proposal(
        repo.root, repo.workflow, repo.repo.state(), repo.workflow.phases[0],
        "Adopt the exact candidate and its governed hierarchical reference",
        content_reference_id=reference_id,
    )
    actor = Actor("fixture-operator", ActorOrigin.HUMAN_CLI, explicit_user_intent=True)
    grant = issue_user_authorization(
        action=ADOPTION_AUTHORIZATION,
        resource_id=proposal["proposal_sha256"],
        operation_id=proposal["proposal_id"],
        actor=actor,
    )
    receipt = apply_candidate_adoption(
        repo.root,
        proposal["proposal_id"],
        proposal["proposal_sha256"],
        OperationContext(proposal["proposal_id"], actor, ADOPTION_AUTHORIZATION, grant),
    )
    return proposal, receipt


def _stage_candidate_tree(repo: GovernedReferenceRepo) -> None:
    subprocess.run(
        ["git", "-C", str(repo.root), "add", "-A"],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    subprocess.run(
        [
            "git", "-C", str(repo.root), "-c", "user.name=CW Fixture",
            "-c", "user.email=cw-fixture@example.invalid", "commit", "-qm", "fixture baseline",
        ],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def test_hierarchical_reference_adoption_preserves_full_reviewer_content(monkeypatch) -> None:
    from cw.adapters.codex import CodexAdapter
    from cw.agents.reviewer import run_review
    from cw.checks.deterministic import validate_phase
    from cw.core.audit import audit_history
    from cw.core.completion import contract_hash
    from tests.helpers import FakeAdapter, result

    repo = GovernedReferenceRepo()
    try:
        original_contract_hash = contract_hash(repo.workflow.completion_target)
        assert len(repo.workflow.completion_target.requirements) == 11
        assert all(item.severity.value == "blocking" for item in repo.workflow.completion_target.requirements)
        repo.repo.artifact()
        _stage_candidate_tree(repo)
        reference = repo.apply_reference()
        proposal, adoption = _adopt_with_reference(repo, reference["reference_id"])

        content_references = proposal["inventory"]["content_references"]
        assert len(content_references) == 1
        assert content_references[0]["reference_id"] == reference["reference_id"]
        assert content_references[0]["inventory_status"] == "COMPLETE"
        assert content_references[0]["authenticity"] == "NOT_ASSESSED"
        assert content_references[0]["offline_closure"] == "UNKNOWN"
        assert not any(item["path"].startswith("vendor/") for item in proposal["inventory"]["files"])
        assert adoption["gate_created"] is False
        assert not (repo.root / ".cw/gates" / f"{repo.workflow.phases[0].id}.approved.json").exists()

        def unexpected_implementer(*args, **kwargs):
            raise AssertionError("Hierarchical candidate adoption invoked Implementer")

        monkeypatch.setattr(CodexAdapter, "run_implementer", unexpected_implementer)
        validation = validate_phase(repo.root, repo.workflow, repo.workflow.phases[0])
        assert validation.passed
        readiness = json.loads((repo.root / ".cw/runtime/READY_FOR_REVIEW.json").read_text())
        assert readiness["schema_version"] == 2
        assert readiness["candidate_context"]["adoption_id"] == proposal["proposal_id"]

        class CapturingReviewer(FakeAdapter):
            prompt = ""

            def run_reviewer(self, root, prompt, schema, timeout):
                self.prompt = prompt
                return super().run_reviewer(root, prompt, schema, timeout)

        reviewer = CapturingReviewer(result(1))
        report = run_review(
            repo.root, repo.workflow, repo.workflow.phases[0], repo.repo.state(), adapter=reviewer,
        )
        assert report["decision"] == "APPROVE"
        assert "vendor/serde-1.0.0/src/lib.rs" in reviewer.prompt
        assert "pub fn serde_fixture() {}" in reviewer.prompt
        assert "candidate_content_references" in reviewer.prompt
        assert "authenticity" in reviewer.prompt and "NOT_ASSESSED" in reviewer.prompt
        assert adoption["gate_created"] is False
        audit = audit_history(repo.root, load_workflow(repo.root), load_state(repo.root))
        assert audit["artifact_adoptions"] == 1
        current_contract = load_workflow(repo.root).completion_target
        assert len(current_contract.requirements) == 11
        assert all(item.severity.value == "blocking" for item in current_contract.requirements)
        assert contract_hash(current_contract) == original_contract_hash
    finally:
        repo.close()


def test_hierarchical_adoption_exceeds_flat_entry_limit_without_losing_file_detail(monkeypatch) -> None:
    from cw.adapters.codex import CodexAdapter
    from cw.agents.reviewer import reviewer_prompt
    from cw.checks.deterministic import load_readiness, validate_phase
    from cw.checks.review_evidence import build_semantic_review_evidence_bundle
    from cw.checks.verification import validate_verification_receipt
    from cw.core.artifact_adoption import (
        active_candidate,
        adopted_review_evidence,
        build_candidate_inventory,
    )

    repo = GovernedReferenceRepo()
    try:
        repo.repo.artifact()
        package_root = repo.root / "vendor/serde-1.0.0"
        source_root = package_root / "src"
        second_package = repo.root / "vendor/tiny-1.0.0/src"
        second_package.mkdir(parents=True)
        repo.package_specs.append(("tiny", "1.0.0", "b" * 64))
        for index in range(10_000):
            (source_root / f"entry-{index:05d}.rs").write_text(
                f"// serde fixture {index}\n" + "s" * 230 + "\n", encoding="utf-8",
            )
        for index in range(10_001):
            (second_package / f"entry-{index:05d}.rs").write_text(
                f"// tiny fixture {index}\n" + "t" * 230 + "\n", encoding="utf-8",
            )
        large_file = second_package / "large.rs"
        large_prefix = b"B5-LARGE-SENTINEL\n"
        large_file.write_bytes(large_prefix + b"z" * (1_048_577 - len(large_prefix)))
        repo.reference_document = repo._reference_document()

        with pytest.raises(CwError) as flat_error:
            build_candidate_inventory(repo.root, repo.workflow, repo.repo.state(), repo.workflow.phases[0])
        assert flat_error.value.code is ErrorCode.PROJECT_SCOPE_VIOLATION

        repo.set_review_content_policy()
        _stage_candidate_tree(repo)
        reference = repo.apply_reference()
        proposal, adoption = _adopt_with_reference(repo, reference["reference_id"])
        inventory = proposal["inventory"]
        summary = inventory["content_references"][0]
        assert summary["file_count"] == 20_010  # source entries, four package checksum files, and one large file.
        assert summary["entry_count"] > 20_000
        assert summary["inventory_status"] == "COMPLETE"
        assert summary["review_representation"] == "governed-hierarchical"
        assert inventory["limits"]["hierarchical_entries_inspected"] == summary["entry_count"]
        assert inventory["limits"]["hierarchical_review_bytes"] > inventory["limits"]["max_semantic_review_bytes"]
        assert inventory["limits"]["hierarchical_semantic_content_bytes"] == 0
        assert re.fullmatch(r"[0-9a-f]{64}", inventory["review_content_policy_sha256"])
        assert not any(item["path"].startswith("vendor/") for item in inventory["files"])

        assert adoption["gate_created"] is False

        def unexpected_implementer(*args, **kwargs):
            raise AssertionError("Hierarchical candidate review invoked Implementer")

        monkeypatch.setattr(CodexAdapter, "run_implementer", unexpected_implementer)
        validation = validate_phase(repo.root, repo.workflow, repo.workflow.phases[0])
        assert validation.passed and validation.receipt is not None
        readiness = load_readiness(repo.root, repo.workflow.phases[0])
        verification_receipt = validate_verification_receipt(
            repo.root, repo.workflow, repo.workflow.phases[0],
            validation.receipt["reference"], validation.receipt["sha256"],
        )
        candidate_receipt = active_candidate(
            repo.root, repo.workflow, repo.repo.state(), repo.workflow.phases[0],
        )
        assert candidate_receipt is not None
        observed, current_references = adopted_review_evidence(
            repo.root, candidate_receipt,
            readiness["candidate_context"]["candidate_inventory_sha256"],
        )
        evidence_bundle = build_semantic_review_evidence_bundle(
            repo.root, repo.workflow, repo.workflow.phases[0], readiness,
            validation.receipt, verification_receipt,
            observed_changes=observed, candidate_content_references=current_references,
        )
        prompt = reviewer_prompt(evidence_bundle)
        assert "cw.semantic-review-evidence.v3" in prompt
        assert "review_content_policy_sha256" in prompt
        assert "review_content_coverage" in prompt
        assert "do not make semantic claims about omitted content" in " ".join(prompt.lower().split())
        bundle = evidence_bundle.to_dict()
        assert bundle["observed_changes"] == []
        assert bundle["observed_change_inventory"]["hierarchically_represented_file_count"] == summary["file_count"]
        assert bundle["review_content_coverage"][0]["individual_content_included"] is False
        assert bundle["review_content_coverage"][0]["semantic_coverage"] == "STRUCTURE_AND_INTEGRITY_ONLY"
        assert bundle["review_content_coverage"][0]["reviewer_context"] == "individual_file_contents_omitted"
        assert bundle["review_content_coverage"][0]["content_bytes_in_inventory"] > 4_194_304
        assert "B5-LARGE-SENTINEL" not in prompt
        assert len(prompt.encode("utf-8")) < 4_194_304
        assert bundle["candidate_content_references"][0]["root_sha256"].startswith("sha256:")
        assert not (repo.root / ".cw/gates" / f"{repo.workflow.phases[0].id}.approved.json").exists()
    finally:
        repo.close()


def test_scope_diagnostic_uses_verified_hierarchy_before_flat_inventory_limit():
    from cw.core.artifact_adoption import diagnose_project_scope

    repo = GovernedReferenceRepo()
    try:
        repo.repo.artifact()
        repo.set_review_content_policy()
        subprocess.run(["git", "-C", str(repo.root), "add", "-A"], check=True, stdout=subprocess.DEVNULL)
        subprocess.run([
            "git", "-C", str(repo.root), "-c", "user.name=CW Fixture",
            "-c", "user.email=cw-fixture@example.invalid", "commit", "-qm", "fixture baseline",
        ], check=True)
        package = repo.root / "vendor/serde-1.0.0/src"
        package.mkdir(parents=True, exist_ok=True)
        for index in range(20_001):
            (package / f"scope-{index:05d}.rs").write_bytes(b"pub fn scope_fixture() {}\n")
        repo.reference_document = repo._reference_document()
        reference = repo.apply_reference()
        state_before = (repo.root / ".cw/state.json").read_bytes()
        workflow_before = (repo.root / ".codex/workflow/phases.yaml").read_bytes()
        diagnostic = diagnose_project_scope(
            repo.root, repo.workflow, repo.repo.state(), repo.workflow.phases[0],
            content_reference_id=reference["reference_id"],
        )

        assert diagnostic["discrepancy_count"] == 0
        assert diagnostic["content_reference"]["reference_id"] == reference["reference_id"]
        assert diagnostic["authority_effect"] == "diagnostic_only"
        assert diagnostic["persisted"] is False
        assert (repo.root / ".cw/state.json").read_bytes() == state_before
        assert (repo.root / ".codex/workflow/phases.yaml").read_bytes() == workflow_before
        assert not (repo.root / ".cw/scope-diagnostics").exists()
    finally:
        repo.close()


def test_scope_diagnostic_keeps_flat_inventory_limit_without_reference(monkeypatch):
    import cw.core.artifact_adoption as adoption

    repo = GovernedReferenceRepo()
    try:
        subprocess.run(["git", "-C", str(repo.root), "add", "-A"], check=True, stdout=subprocess.DEVNULL)
        subprocess.run([
            "git", "-C", str(repo.root), "-c", "user.name=CW Fixture",
            "-c", "user.email=cw-fixture@example.invalid", "commit", "-qm", "fixture baseline",
        ], check=True)
        paths = {f"flat-{index:05d}.txt": "??" for index in range(adoption.MAX_INVENTORY_ENTRIES + 1)}
        monkeypatch.setattr(adoption, "_status_entries", lambda root: (paths, b"synthetic-status"))
        with pytest.raises(CwError) as error:
            adoption.diagnose_project_scope(
                repo.root, repo.workflow, repo.repo.state(), repo.workflow.phases[0],
            )
        assert error.value.code is ErrorCode.PROJECT_SCOPE_VIOLATION
        assert f"limit={adoption.MAX_INVENTORY_ENTRIES}" in error.value.details
    finally:
        repo.close()


def test_scope_diagnostic_verifies_reference_before_flat_inventory_limit(monkeypatch):
    import cw.core.artifact_adoption as adoption

    repo = GovernedReferenceRepo()
    try:
        repo.set_review_content_policy()
        subprocess.run(["git", "-C", str(repo.root), "add", "-A"], check=True, stdout=subprocess.DEVNULL)
        subprocess.run([
            "git", "-C", str(repo.root), "-c", "user.name=CW Fixture",
            "-c", "user.email=cw-fixture@example.invalid", "commit", "-qm", "fixture baseline",
        ], check=True)
        repo.reference_document = repo._reference_document()
        reference = repo.apply_reference()
        (repo.root / "vendor/serde-1.0.0/src/lib.rs").write_text(
            "pub fn changed_after_reference() {}\n", encoding="utf-8",
        )
        paths = {f"flat-{index:05d}.txt": "??" for index in range(adoption.MAX_INVENTORY_ENTRIES + 1)}
        monkeypatch.setattr(adoption, "_status_entries", lambda root: (paths, b"synthetic-status"))
        with pytest.raises(CwError) as error:
            adoption.diagnose_project_scope(
                repo.root, repo.workflow, repo.repo.state(), repo.workflow.phases[0],
                content_reference_id=reference["reference_id"],
            )
        assert error.value.code is ErrorCode.REVIEW_EVIDENCE_UNAVAILABLE
        assert "does not match the candidate" in error.value.message
        assert "limit=" not in (error.value.details or "")
    finally:
        repo.close()


def test_scope_diagnostic_rejects_reference_overlapping_declared_artifact(monkeypatch):
    import cw.core.artifact_adoption as adoption

    repo = GovernedReferenceRepo()
    try:
        repo.set_review_content_policy()
        document = json.loads((repo.root / ".codex/workflow/phases.yaml").read_text(encoding="utf-8"))
        document["phases"][0]["artifacts"].append("vendor")
        write_workflow(repo.root / ".codex/workflow/phases.yaml", document)
        repo.workflow = load_workflow(repo.root)
        bind_plan(repo.root, load_state(repo.root), repo.workflow)
        repo.workflow = load_workflow(repo.root)
        subprocess.run(["git", "-C", str(repo.root), "add", "-A"], check=True, stdout=subprocess.DEVNULL)
        subprocess.run([
            "git", "-C", str(repo.root), "-c", "user.name=CW Fixture",
            "-c", "user.email=cw-fixture@example.invalid", "commit", "-qm", "fixture baseline",
        ], check=True)
        repo.reference_document = repo._reference_document()
        reference = repo.apply_reference()
        paths = {f"flat-{index:05d}.txt": "??" for index in range(adoption.MAX_INVENTORY_ENTRIES + 1)}
        monkeypatch.setattr(adoption, "_status_entries", lambda root: (paths, b"synthetic-status"))
        with pytest.raises(CwError) as error:
            adoption.diagnose_project_scope(
                repo.root, repo.workflow, repo.repo.state(), repo.workflow.phases[0],
                content_reference_id=reference["reference_id"],
            )
        assert error.value.code is ErrorCode.PROJECT_SCOPE_VIOLATION
        assert "overlaps a declared artifact" in error.value.message
    finally:
        repo.close()


def test_hierarchical_reference_candidate_mutation_after_proposal_blocks_apply() -> None:
    from cw.core.artifact_adoption import (
        ADOPTION_AUTHORIZATION,
        apply_candidate_adoption,
        create_candidate_adoption_proposal,
    )

    repo = GovernedReferenceRepo()
    try:
        repo.repo.artifact()
        _stage_candidate_tree(repo)
        reference = repo.apply_reference()
        proposal = create_candidate_adoption_proposal(
            repo.root, repo.workflow, repo.repo.state(), repo.workflow.phases[0],
            "Adopt an exact candidate inventory",
            content_reference_id=reference["reference_id"],
        )
        target = repo.root / "vendor/serde-1.0.0/src/lib.rs"
        target.write_text("pub fn changed_after_proposal() {}\n", encoding="utf-8")
        actor = Actor("fixture-operator", ActorOrigin.HUMAN_CLI, explicit_user_intent=True)
        grant = issue_user_authorization(
            action=ADOPTION_AUTHORIZATION,
            resource_id=proposal["proposal_sha256"],
            operation_id=proposal["proposal_id"],
            actor=actor,
        )
        with pytest.raises(CwError) as error:
            apply_candidate_adoption(
                repo.root,
                proposal["proposal_id"],
                proposal["proposal_sha256"],
                OperationContext(proposal["proposal_id"], actor, ADOPTION_AUTHORIZATION, grant),
            )
        assert error.value.code in {ErrorCode.REVIEW_EVIDENCE_UNAVAILABLE, ErrorCode.OPERATION_CONFLICT}
        assert not (repo.root / ".cw/adoptions" / f"{proposal['proposal_id']}.json").exists()
        assert not (repo.root / ".cw/gates" / f"{repo.workflow.phases[0].id}.approved.json").exists()
    finally:
        repo.close()


def test_individual_review_policy_keeps_per_file_semantic_limit() -> None:
    from cw.core.artifact_adoption import build_candidate_inventory

    repo = GovernedReferenceRepo()
    try:
        repo.repo.artifact()
        source_root = repo.root / "vendor/serde-1.0.0/src"
        source_root.mkdir(parents=True, exist_ok=True)
        (source_root / "oversized.rs").write_bytes(b"x" * (1_048_576 + 1))
        repo.reference_document = repo._reference_document()
        repo.set_review_content_policy(mode="individual")
        _stage_candidate_tree(repo)
        reference = repo.apply_reference()

        with pytest.raises(CwError) as error:
            build_candidate_inventory(
                repo.root,
                repo.workflow,
                repo.repo.state(),
                repo.workflow.phases[0],
                content_reference_ids=(reference["reference_id"],),
            )
        assert error.value.code is ErrorCode.REVIEW_EVIDENCE_UNAVAILABLE
        assert "per-file" in error.value.message
    finally:
        repo.close()


def test_hierarchical_inventory_detects_observable_mutation_during_scan(monkeypatch) -> None:
    import cw.checks.cargo_vendor_inventory as cargo_inventory
    from cw.core.artifact_adoption import build_candidate_inventory

    repo = GovernedReferenceRepo()
    try:
        repo.repo.artifact()
        _stage_candidate_tree(repo)
        reference = repo.apply_reference()
        original_verify = cargo_inventory.verify_cargo_vendor_snapshot
        target = repo.root / "vendor/serde-1.0.0/src/lib.rs"

        def verify_then_mutate(*args, **kwargs):
            evidence = original_verify(*args, **kwargs)
            target.write_text("pub fn changed_during_inventory() {}\n", encoding="utf-8")
            return evidence

        monkeypatch.setattr(cargo_inventory, "verify_cargo_vendor_snapshot", verify_then_mutate)
        with pytest.raises(CwError) as error:
            build_candidate_inventory(
                repo.root,
                repo.workflow,
                repo.repo.state(),
                repo.workflow.phases[0],
                content_reference_ids=(reference["reference_id"],),
            )
        assert error.value.code is ErrorCode.OPERATION_CONFLICT
    finally:
        repo.close()


def test_hierarchical_adoption_transaction_recovers_without_losing_reference(monkeypatch) -> None:
    import cw.core.artifact_adoption as adoption

    repo = GovernedReferenceRepo()
    try:
        repo.repo.artifact()
        _stage_candidate_tree(repo)
        reference = repo.apply_reference()
        proposal = adoption.create_candidate_adoption_proposal(
            repo.root,
            repo.workflow,
            repo.repo.state(),
            repo.workflow.phases[0],
            "Adopt the exact hierarchical candidate",
            content_reference_id=reference["reference_id"],
        )
        actor = Actor("fixture-operator", ActorOrigin.HUMAN_CLI, explicit_user_intent=True)
        grant = issue_user_authorization(
            action=adoption.ADOPTION_AUTHORIZATION,
            resource_id=proposal["proposal_sha256"],
            operation_id=proposal["proposal_id"],
            actor=actor,
        )
        original_write = adoption.atomic_json_new

        def fail_receipt(path: Path, payload):
            if path.parent.name == "adoptions":
                raise OSError("synthetic hierarchical adoption receipt interruption")
            return original_write(path, payload)

        monkeypatch.setattr(adoption, "atomic_json_new", fail_receipt)
        with pytest.raises(OSError, match="hierarchical adoption receipt interruption"):
            adoption.apply_candidate_adoption(
                repo.root,
                proposal["proposal_id"],
                proposal["proposal_sha256"],
                OperationContext(proposal["proposal_id"], actor, adoption.ADOPTION_AUTHORIZATION, grant),
            )
        assert (repo.root / adoption.ADOPTION_TRANSACTION).is_file()
        monkeypatch.setattr(adoption, "atomic_json_new", original_write)
        recovered = adoption.recover_candidate_adoption_transaction(repo.root)
        assert recovered and recovered["committed"] is True
        receipt = adoption.active_candidate(
            repo.root, repo.workflow, load_state(repo.root), repo.workflow.phases[0],
        )
        assert receipt is not None
        recovered_proposal = adoption.proposal_for_receipt(repo.root, receipt)
        assert recovered_proposal["inventory"]["content_references"][0]["reference_id"] == reference["reference_id"]
        assert not (repo.root / adoption.ADOPTION_TRANSACTION).exists()
        assert not (repo.root / ".cw/gates" / f"{repo.workflow.phases[0].id}.approved.json").exists()
    finally:
        repo.close()
