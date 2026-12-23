from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import cw.core.protected_metadata_reconciliation as protected_metadata
from cw.core import locking
from cw.core.audit import audit_history
from cw.core.authorization import (
    Actor,
    ActorOrigin,
    OperationContext,
    issue_user_authorization,
)
from cw.core.errors import CwError
from cw.core.initialize import backup_metadata
from cw.core.protected_metadata_reconciliation import (
    AUTHORIZATION_ACTION,
    PROTECTED_PATHS,
    RUNTIME_BINDING_AUTHORIZATION,
    RUNTIME_BINDING_ROLLBACK_AUTHORIZATION,
    TRANSACTION,
    apply_protected_metadata_reconciliation,
    apply_runtime_binding,
    create_protected_metadata_reconciliation_proposal,
    create_runtime_binding_proposal,
    create_runtime_binding_rollback_proposal,
    prepare_protected_metadata_reconciliation,
    prepare_runtime_binding,
    recover_protected_metadata_reconciliation,
    show_protected_metadata_reconciliation_proposal,
    show_runtime_binding_proposal,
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


def _runtime_authorization(proposal: dict, *, digest: str | None = None) -> OperationContext:
    actor = Actor("test-operator", ActorOrigin.HUMAN_CLI, explicit_user_intent=True)
    action = (
        RUNTIME_BINDING_ROLLBACK_AUTHORIZATION
        if proposal.get("kind") == "cw_runtime_binding_rollback_proposal"
        else RUNTIME_BINDING_AUTHORIZATION
    )
    grant = issue_user_authorization(
        action=action,
        resource_id=digest or proposal["proposal_sha256"],
        operation_id=proposal["proposal_id"],
        actor=actor,
    )
    return OperationContext(proposal["proposal_id"], actor, action, grant)


def _make_runtime_binding_needed(repo: TempRepo) -> tuple[bytes, bytes]:
    hooks = repo.root / ".codex/hooks.json"
    phase_gate = repo.root / ".codex/hooks/phase_gate.py"
    old_hooks = hooks.read_bytes()
    old_phase_gate = phase_gate.read_bytes()
    document = json.loads(old_hooks.decode("utf-8"))
    for group in document["hooks"]["Stop"]:
        for entry in group["hooks"]:
            if entry.get("type") == "command" and entry.get("command", "").endswith(' review --hook'):
                entry["command"] = "cw review --hook"
    hooks.write_text(json.dumps(document, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    source = old_phase_gate.decode("utf-8")
    source, count = re.subn(
        r"(?m)^CONTROLLER_COMMAND: list\[str\] = .+$",
        "CONTROLLER_COMMAND: list[str] = []",
        source,
    )
    if count != 1:
        raise AssertionError("fixture must contain one controller command binding")
    phase_gate.write_text(source, encoding="utf-8", newline="")
    return hooks.read_bytes(), phase_gate.read_bytes()


class ProtectedMetadataReconciliationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = _revisioned_repo()

    def require_atomic_runtime_binding(self, proposal: dict) -> None:
        if proposal["target_runtime"].get("filesystem_identity") != "descriptor_relative_nofollow":
            self.skipTest("this platform is covered by the explicit fail-closed runtime-binding test")

    def runtime_proposal(self, root: Path, reason: str) -> dict:
        if not protected_metadata._runtime_binding_dirfd_available():
            self.skipTest("persisted runtime binding requires descriptor-relative no-follow operations")
        return create_runtime_binding_proposal(root, reason)

    def runtime_rollback_proposal(self, root: Path, receipt_id: str, reason: str) -> dict:
        if not protected_metadata._runtime_binding_dirfd_available():
            self.skipTest("persisted runtime rollback requires descriptor-relative no-follow operations")
        return create_runtime_binding_rollback_proposal(root, receipt_id, reason)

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

    def test_runtime_binding_dry_run_is_read_only_and_exactly_scoped(self) -> None:
        old_hooks, old_phase_gate = _make_runtime_binding_needed(self.repo)
        hooks = self.repo.root / ".codex/hooks.json"
        phase_gate = self.repo.root / ".codex/hooks/phase_gate.py"
        preview = prepare_runtime_binding(self.repo.root, "Bind the isolated fixture to this verified runtime")

        self.assertEqual("DRY_RUN", preview["status"])
        self.assertTrue(preview["approval_required"])
        self.assertEqual({".codex/hooks.json", ".codex/hooks/phase_gate.py"}, {item["path"] for item in preview["entries"]})
        self.assertTrue(all(item["diff"] for item in preview["entries"]))
        self.assertEqual(old_hooks, hooks.read_bytes())
        self.assertEqual(old_phase_gate, phase_gate.read_bytes())
        self.assertFalse((self.repo.root / ".cw/runtime/runtime-binding-proposals").exists())

    def test_runtime_binding_accepts_alias_hook_with_canonical_phase_prefix(self) -> None:
        if os.name == "nt":
            self.skipTest("the historical Python interpreter alias is a POSIX path")
        from cw.core.build import controller_command_prefix, runtime_root

        interpreter_dir = self.repo.root.parent / "interpreter-fixture"
        interpreter_dir.mkdir()
        canonical_interpreter = interpreter_dir / "python3.10"
        shutil.copy2(Path(sys.executable).resolve(), canonical_interpreter)
        alias = interpreter_dir / "python3"
        alias.symlink_to(canonical_interpreter.name)
        canonical_prefix = controller_command_prefix(runtime_root(), canonical_interpreter)
        alias_prefix = [str(alias), *canonical_prefix[1:]]

        hooks_path = self.repo.root / ".codex/hooks.json"
        hooks = json.loads(hooks_path.read_text(encoding="utf-8"))
        hooks["hooks"]["Stop"][0]["hooks"][0]["command"] = shlex.join([*alias_prefix, "review", "--hook"])
        hooks_path.write_text(json.dumps(hooks, indent=2) + "\n", encoding="utf-8")
        phase_gate_path = self.repo.root / ".codex/hooks/phase_gate.py"
        phase_gate = phase_gate_path.read_text(encoding="utf-8")
        phase_gate, count = re.subn(
            r"(?m)^CONTROLLER_COMMAND: list\[str\] = .+$",
            f"CONTROLLER_COMMAND: list[str] = {json.dumps(canonical_prefix)}",
            phase_gate,
        )
        self.assertEqual(1, count)
        phase_gate_path.write_text(phase_gate, encoding="utf-8", newline="")

        preview = prepare_runtime_binding(self.repo.root, "Verify a historical same-file interpreter alias")
        self.assertEqual("verified", preview["current_runtime"]["status"])
        self.assertEqual("DRY_RUN", preview["status"])

    def test_runtime_binding_accepts_exact_ubuntu_python3_alias(self) -> None:
        from cw.core.build import controller_command_prefix, runtime_root

        alias = Path("/usr/bin/python3")
        canonical = Path("/usr/bin/python3.10")
        try:
            alias_target = alias.resolve(strict=True)
            canonical_target = canonical.resolve(strict=True)
        except FileNotFoundError:
            self.skipTest("the exact Ubuntu /usr/bin/python3 -> python3.10 alias is unavailable")
        if not alias.is_symlink() or alias_target != canonical_target:
            self.skipTest("the exact Ubuntu /usr/bin/python3 -> python3.10 alias is unavailable")
        prefix = controller_command_prefix(runtime_root(), canonical)
        alias_prefix = [str(alias), *prefix[1:]]
        target = protected_metadata.runtime_identity(runtime_root(), canonical)
        command = shlex.join([*alias_prefix, "review", "--hook"])

        current = protected_metadata._identify_current_runtime(command, alias_prefix, target)
        self.assertEqual("verified", current["status"])
        self.assertEqual(target["executable_sha256"], current["identity"]["executable_sha256"])

    def test_runtime_binding_rejects_mismatched_interpreters_and_hook_arguments(self) -> None:
        if os.name == "nt":
            self.skipTest("the historical Python interpreter alias is a POSIX path")
        from cw.core.build import controller_command_prefix, runtime_root

        interpreter_dir = self.repo.root.parent / "interpreter-mismatch-fixture"
        interpreter_dir.mkdir()
        canonical_interpreter = interpreter_dir / "python3.10"
        shutil.copy2(Path(sys.executable).resolve(), canonical_interpreter)
        different_interpreter = interpreter_dir / "python3.11"
        shutil.copy2(Path("/bin/false").resolve(), different_interpreter)
        alias = interpreter_dir / "python3"
        alias.symlink_to(different_interpreter.name)
        prefix = controller_command_prefix(runtime_root(), canonical_interpreter)
        hooks_path = self.repo.root / ".codex/hooks.json"
        hooks = json.loads(hooks_path.read_text(encoding="utf-8"))
        hooks["hooks"]["Stop"][0]["hooks"][0]["command"] = shlex.join([
            str(alias), *prefix[1:], "review", "--hook",
        ])
        hooks_path.write_text(json.dumps(hooks, indent=2) + "\n", encoding="utf-8")
        with self.assertRaises(CwError):
            prepare_runtime_binding(self.repo.root, "Reject a different interpreter identity")

        hooks["hooks"]["Stop"][0]["hooks"][0]["command"] = shlex.join([
            str(canonical_interpreter), "-I", *prefix[1:], "review", "--hook",
        ])
        hooks_path.write_text(json.dumps(hooks, indent=2) + "\n", encoding="utf-8")
        with self.assertRaises(CwError):
            prepare_runtime_binding(self.repo.root, "Reject a manipulated controller prefix")

    def test_runtime_binding_proposal_is_not_written_to_replaced_project_root(self) -> None:
        if not protected_metadata._runtime_binding_dirfd_available():
            self.skipTest("root-pinned proposal persistence requires descriptor-relative no-follow operations")
        _make_runtime_binding_needed(self.repo)
        root = self.repo.root
        held_root = root.with_name(root.name + "-held")
        replacement_root = root.with_name(root.name + "-replacement")
        shutil.copytree(root, replacement_root)
        original_create = protected_metadata._atomic_protected_metadata_json_new

        def replace_before_persist(
            project_root: Path,
            expected_identity: dict[str, int],
            relative: str,
            payload: dict[str, object],
        ) -> None:
            root.rename(held_root)
            replacement_root.rename(root)
            original_create(project_root, expected_identity, relative, payload)

        try:
            with patch.object(protected_metadata, "_atomic_protected_metadata_json_new", replace_before_persist), self.assertRaises(CwError) as replaced:
                self.runtime_proposal(root, "Reject proposal persistence into a replacement root")
            self.assertEqual("OPERATION_CONFLICT", replaced.exception.code.value)
            self.assertFalse((root / protected_metadata.RUNTIME_BINDING_PROPOSALS).exists())
            self.assertFalse((held_root / protected_metadata.RUNTIME_BINDING_PROPOSALS).exists())
        finally:
            root.rename(replacement_root)
            held_root.rename(root)
            if replacement_root.exists():
                shutil.rmtree(replacement_root)

    def test_runtime_binding_proposal_rejects_temporary_root_substitution_and_restoration(self) -> None:
        if not protected_metadata._runtime_binding_dirfd_available():
            self.skipTest("root-pinned proposal persistence requires descriptor-relative no-follow operations")
        _make_runtime_binding_needed(self.repo)
        root = self.repo.root
        held_root = root.with_name(root.name + "-held")
        replacement_root = root.with_name(root.name + "-replacement")
        shutil.copytree(root, replacement_root)
        original_create = protected_metadata._atomic_protected_metadata_json_new

        def substitute_and_restore(
            project_root: Path,
            expected_identity: dict[str, int],
            relative: str,
            payload: dict[str, object],
        ) -> None:
            root.rename(held_root)
            replacement_root.rename(root)
            try:
                original_create(project_root, expected_identity, relative, payload)
            finally:
                root.rename(replacement_root)
                held_root.rename(root)

        try:
            with patch.object(
                protected_metadata, "_atomic_protected_metadata_json_new", substitute_and_restore,
            ), self.assertRaises(CwError) as replaced:
                self.runtime_proposal(root, "Reject a temporary root substitution even after restoration")
            self.assertEqual("OPERATION_CONFLICT", replaced.exception.code.value)
            self.assertEqual(root, root.resolve(strict=True))
            self.assertFalse((root / protected_metadata.RUNTIME_BINDING_PROPOSALS).exists())
            self.assertFalse((replacement_root / protected_metadata.RUNTIME_BINDING_PROPOSALS).exists())
        finally:
            if root.exists():
                root.rename(held_root)
            if held_root.exists():
                held_root.rename(root)
            if replacement_root.exists():
                shutil.rmtree(replacement_root)

    def test_runtime_binding_proposal_rejects_detached_runtime_parent_during_persistence(self) -> None:
        if not protected_metadata._runtime_binding_dirfd_available():
            self.skipTest("runtime-parent verification requires descriptor-relative no-follow operations")
        _make_runtime_binding_needed(self.repo)
        root = self.repo.root
        runtime = root / ".cw/runtime"
        held = root / ".cw/runtime-held"
        outside = root.parent / f"{root.name}-runtime-outside"
        outside.mkdir()
        original_parent = protected_metadata._runtime_binding_parent_fd
        replaced = False

        def detach_runtime_parent(
            root_fd: int,
            relative: str,
            *,
            create_parents: bool,
        ) -> tuple[int, str]:
            nonlocal replaced
            result = original_parent(root_fd, relative, create_parents=create_parents)
            if not replaced and relative.startswith(f"{protected_metadata.RUNTIME_BINDING_PROPOSALS}/"):
                runtime.rename(held)
                runtime.symlink_to(outside, target_is_directory=True)
                replaced = True
            return result

        try:
            with (
                patch.object(protected_metadata, "_runtime_binding_parent_fd", side_effect=detach_runtime_parent),
                self.assertRaises(CwError),
            ):
                self.runtime_proposal(root, "Reject proposal persistence into a detached runtime parent")
            self.assertTrue(replaced)
            self.assertEqual([], list((outside / "runtime-binding-proposals").glob("*.json")))
        finally:
            if runtime.is_symlink():
                runtime.unlink()
            if held.exists():
                held.rename(runtime)
            if outside.exists():
                shutil.rmtree(outside)
        self.assertEqual([], list((runtime / "runtime-binding-proposals").glob("*.json")))

    def test_runtime_binding_apply_rejects_detached_transaction_parent_before_protected_writes(self) -> None:
        if not protected_metadata._runtime_binding_dirfd_available():
            self.skipTest("runtime-parent verification requires descriptor-relative no-follow operations")
        old_hooks, old_phase_gate = _make_runtime_binding_needed(self.repo)
        root = self.repo.root
        proposal = self.runtime_proposal(root, "Reject a detached runtime transaction parent")
        runtime = root / ".cw/runtime"
        held = root / ".cw/runtime-held"
        outside = root.parent / f"{root.name}-runtime-outside"
        outside.mkdir()
        original_parent = protected_metadata._runtime_binding_parent_fd
        replaced = False

        def detach_runtime_parent(
            root_fd: int,
            relative: str,
            *,
            create_parents: bool,
        ) -> tuple[int, str]:
            nonlocal replaced
            result = original_parent(root_fd, relative, create_parents=create_parents)
            if not replaced and relative == TRANSACTION:
                runtime.rename(held)
                runtime.symlink_to(outside, target_is_directory=True)
                replaced = True
            return result

        def interrupt_after_first_write(point: str) -> None:
            if point == "after_file:.codex/hooks.json":
                raise RuntimeError("synthetic interruption after first protected file")

        try:
            with (
                patch.object(protected_metadata, "_runtime_binding_parent_fd", side_effect=detach_runtime_parent),
                self.assertRaises(CwError),
            ):
                apply_runtime_binding(
                    root,
                    proposal["proposal_id"],
                    proposal["proposal_sha256"],
                    _runtime_authorization(proposal),
                    failure_injector=interrupt_after_first_write,
                )
            self.assertTrue(replaced)
            self.assertFalse((root / TRANSACTION).exists())
            self.assertEqual(old_hooks, (root / ".codex/hooks.json").read_bytes())
            self.assertEqual(old_phase_gate, (root / ".codex/hooks/phase_gate.py").read_bytes())
            self.assertEqual([], list(outside.iterdir()))
        finally:
            if runtime.is_symlink():
                runtime.unlink()
            if held.exists():
                held.rename(runtime)
            if outside.exists():
                shutil.rmtree(outside)

    def test_runtime_binding_proposal_rejects_temporary_parent_replacement_restored_during_persistence(self) -> None:
        if not protected_metadata._runtime_binding_dirfd_available():
            self.skipTest("runtime-parent verification requires descriptor-relative no-follow operations")
        _make_runtime_binding_needed(self.repo)
        root = self.repo.root
        runtime = root / ".cw/runtime"
        held = root / ".cw/runtime-held"
        outside = root.parent / f"{root.name}-runtime-outside"
        outside.mkdir()
        original_parent = protected_metadata._runtime_binding_parent_fd
        calls = 0

        def detach_and_restore_runtime_parent(
            root_fd: int,
            relative: str,
            *,
            create_parents: bool,
        ) -> tuple[int, str]:
            nonlocal calls
            result = original_parent(root_fd, relative, create_parents=create_parents)
            if relative.startswith(f"{protected_metadata.RUNTIME_BINDING_PROPOSALS}/"):
                calls += 1
                if calls == 2:
                    runtime.rename(held)
                    runtime.symlink_to(outside, target_is_directory=True)
                    runtime.unlink()
                    held.rename(runtime)
            return result

        try:
            with patch.object(
                protected_metadata, "_runtime_binding_parent_fd", side_effect=detach_and_restore_runtime_parent,
            ), self.assertRaises(CwError) as changed:
                self.runtime_proposal(root, "Reject a temporarily detached runtime parent")
            self.assertEqual("OPERATION_CONFLICT", changed.exception.code.value)
            self.assertEqual(2, calls)
            self.assertEqual([], list((runtime / "runtime-binding-proposals").glob("*.json")))
        finally:
            if runtime.is_symlink():
                runtime.unlink()
            if held.exists():
                held.rename(runtime)
            if outside.exists():
                shutil.rmtree(outside)

    def test_runtime_binding_apply_rejects_temporary_transaction_parent_replacement_before_writes(self) -> None:
        if not protected_metadata._runtime_binding_dirfd_available():
            self.skipTest("runtime-parent verification requires descriptor-relative no-follow operations")
        old_hooks, old_phase_gate = _make_runtime_binding_needed(self.repo)
        root = self.repo.root
        proposal = self.runtime_proposal(root, "Reject a temporarily detached transaction parent")
        runtime = root / ".cw/runtime"
        held = root / ".cw/runtime-held"
        outside = root.parent / f"{root.name}-runtime-outside"
        outside.mkdir()

        def replace_and_restore_after_transaction(point: str) -> None:
            if point == "after_transaction":
                runtime.rename(held)
                runtime.symlink_to(outside, target_is_directory=True)
                runtime.unlink()
                held.rename(runtime)

        try:
            with self.assertRaises(CwError) as changed:
                apply_runtime_binding(
                    root,
                    proposal["proposal_id"],
                    proposal["proposal_sha256"],
                    _runtime_authorization(proposal),
                    failure_injector=replace_and_restore_after_transaction,
                )
            self.assertEqual("TRANSACTION_RECOVERY_REQUIRED", changed.exception.code.value)
            self.assertEqual(old_hooks, (root / ".codex/hooks.json").read_bytes())
            self.assertEqual(old_phase_gate, (root / ".codex/hooks/phase_gate.py").read_bytes())
            self.assertTrue((root / TRANSACTION).is_file())
            self.assertEqual([], list(outside.iterdir()))
        finally:
            if runtime.is_symlink():
                runtime.unlink()
            if held.exists():
                held.rename(runtime)
            if outside.exists():
                shutil.rmtree(outside)
        recovered = recover_protected_metadata_reconciliation(root)
        self.assertFalse(recovered["committed"])
        self.assertEqual(old_hooks, (root / ".codex/hooks.json").read_bytes())
        self.assertEqual(old_phase_gate, (root / ".codex/hooks/phase_gate.py").read_bytes())
        self.assertFalse((root / TRANSACTION).exists())

    def test_runtime_binding_rejects_transaction_parent_detached_after_persistence_before_writes(self) -> None:
        if not protected_metadata._runtime_binding_dirfd_available():
            self.skipTest("runtime-parent verification requires descriptor-relative no-follow operations")
        old_hooks, old_phase_gate = _make_runtime_binding_needed(self.repo)
        root = self.repo.root
        proposal = self.runtime_proposal(root, "Reject parent detachment after transaction persistence")
        runtime = root / ".cw/runtime"
        held = root / ".cw/runtime-held"
        outside = root.parent / f"{root.name}-runtime-outside"
        outside.mkdir()
        original_create = protected_metadata._atomic_protected_metadata_json_new

        def detach_after_transaction(
            project_root: Path,
            expected_root_identity: dict[str, int],
            relative: str,
            payload: dict[str, object],
        ) -> None:
            original_create(project_root, expected_root_identity, relative, payload)
            if relative == TRANSACTION:
                runtime.rename(held)
                runtime.symlink_to(outside, target_is_directory=True)

        try:
            with patch.object(
                protected_metadata, "_atomic_protected_metadata_json_new", side_effect=detach_after_transaction,
            ), self.assertRaises(CwError):
                apply_runtime_binding(
                    root,
                    proposal["proposal_id"],
                    proposal["proposal_sha256"],
                    _runtime_authorization(proposal),
                )
            self.assertEqual(old_hooks, (root / ".codex/hooks.json").read_bytes())
            self.assertEqual(old_phase_gate, (root / ".codex/hooks/phase_gate.py").read_bytes())
            self.assertFalse((root / TRANSACTION).exists())
            self.assertEqual([], list(outside.iterdir()))
        finally:
            if runtime.is_symlink():
                runtime.unlink()
            if held.exists():
                held.rename(runtime)
            if outside.exists():
                shutil.rmtree(outside)
        recovered = recover_protected_metadata_reconciliation(root)
        self.assertFalse(recovered["committed"])
        self.assertFalse((root / TRANSACTION).exists())

    def test_runtime_binding_recovers_receipt_after_parent_detaches_between_persistence_and_check(self) -> None:
        if not protected_metadata._runtime_binding_dirfd_available():
            self.skipTest("runtime-parent verification requires descriptor-relative no-follow operations")
        old_hooks, old_phase_gate = _make_runtime_binding_needed(self.repo)
        root = self.repo.root
        proposal = self.runtime_proposal(root, "Recover a receipt after parent detachment")
        runtime = root / ".cw/runtime"
        held = root / ".cw/runtime-held"
        outside = root.parent / f"{root.name}-runtime-outside"
        outside.mkdir()
        original_create = protected_metadata._atomic_protected_metadata_json_new

        def detach_after_receipt(
            project_root: Path,
            expected_root_identity: dict[str, int],
            relative: str,
            payload: dict[str, object],
        ) -> None:
            original_create(project_root, expected_root_identity, relative, payload)
            if relative.startswith(f"{protected_metadata.RUNTIME_BINDING_RECEIPTS}/"):
                runtime.rename(held)
                runtime.symlink_to(outside, target_is_directory=True)

        try:
            with patch.object(
                protected_metadata, "_atomic_protected_metadata_json_new", side_effect=detach_after_receipt,
            ), self.assertRaises(CwError):
                apply_runtime_binding(
                    root,
                    proposal["proposal_id"],
                    proposal["proposal_sha256"],
                    _runtime_authorization(proposal),
                )
            self.assertNotEqual(old_hooks, (root / ".codex/hooks.json").read_bytes())
            self.assertNotEqual(old_phase_gate, (root / ".codex/hooks/phase_gate.py").read_bytes())
            self.assertEqual([], list(outside.iterdir()))
        finally:
            if runtime.is_symlink():
                runtime.unlink()
            if held.exists():
                held.rename(runtime)
            if outside.exists():
                shutil.rmtree(outside)
        recovered = recover_protected_metadata_reconciliation(root)
        self.assertTrue(recovered["committed"])
        self.assertEqual("APPLIED", show_runtime_binding_proposal(root, proposal["proposal_id"])["status"])

    def test_runtime_binding_backup_stays_on_pinned_root_during_replacement(self) -> None:
        if not protected_metadata._runtime_binding_dirfd_available():
            self.skipTest("root-pinned backup requires descriptor-relative no-follow operations")
        old_hooks, old_phase_gate = _make_runtime_binding_needed(self.repo)
        root = self.repo.root
        proposal = self.runtime_proposal(root, "Reject backup writes through a replaced project root")
        held_root = root.with_name(root.name + "-held")
        replacement_root = root.with_name(root.name + "-replacement")
        shutil.copytree(root, replacement_root)
        replacement_backups = sorted((replacement_root / ".cw/backups").glob("*")) if (replacement_root / ".cw/backups").exists() else []
        original_backup = backup_metadata

        def replace_before_backup(
            project_root: Path,
            *,
            _destination_parent_fd: int | None = None,
        ) -> Path:
            root.rename(held_root)
            replacement_root.rename(root)
            return original_backup(project_root, _destination_parent_fd=_destination_parent_fd)

        try:
            with patch("cw.core.initialize.backup_metadata", replace_before_backup), self.assertRaises(CwError) as replaced:
                apply_runtime_binding(
                    root, proposal["proposal_id"], proposal["proposal_sha256"], _runtime_authorization(proposal),
                )
            self.assertEqual("TRANSACTION_RECOVERY_REQUIRED", replaced.exception.code.value)
            actual_backups = sorted((root / ".cw/backups").glob("*")) if (root / ".cw/backups").exists() else []
            self.assertEqual(replacement_backups, actual_backups)
            self.assertEqual(old_hooks, (root / ".codex/hooks.json").read_bytes())
            self.assertEqual(old_phase_gate, (root / ".codex/hooks/phase_gate.py").read_bytes())
            self.assertFalse((root / TRANSACTION).exists())
        finally:
            root.rename(replacement_root)
            held_root.rename(root)
            if replacement_root.exists():
                shutil.rmtree(replacement_root)

    def test_runtime_binding_backup_stays_pinned_during_temporary_backups_symlink_substitution(self) -> None:
        if not protected_metadata._runtime_binding_dirfd_available():
            self.skipTest("root-pinned metadata backup requires descriptor-relative no-follow operations")
        old_hooks, old_phase_gate = _make_runtime_binding_needed(self.repo)
        root = self.repo.root
        proposal = self.runtime_proposal(root, "Pin the complete metadata backup destination")
        backups = root / ".cw/backups"
        held_backups = root / ".cw/backups-held"
        outside = root.parent / f"{root.name}-outside"
        outside.mkdir()
        from cw.core import initialize as initialize_core

        original_backup = backup_metadata
        original_validate = initialize_core.validate_project_layout
        substitutions = 0

        def swap_after_layout_validation(project_root: Path, *, create: bool = False) -> None:
            nonlocal substitutions
            original_validate(project_root, create=create)
            if substitutions == 0:
                backups.rename(held_backups)
                backups.symlink_to(outside, target_is_directory=True)
                substitutions += 1

        def backup_during_substitution(
            project_root: Path,
            *,
            _destination_parent_fd: int | None = None,
        ) -> Path:
            try:
                with patch.object(
                    initialize_core, "validate_project_layout", swap_after_layout_validation,
                ):
                    return original_backup(
                        project_root, _destination_parent_fd=_destination_parent_fd,
                    )
            finally:
                if backups.is_symlink():
                    backups.unlink()
                if held_backups.exists():
                    held_backups.rename(backups)

        with patch.object(initialize_core, "backup_metadata", backup_during_substitution):
            result = apply_runtime_binding(
                root, proposal["proposal_id"], proposal["proposal_sha256"],
                _runtime_authorization(proposal),
            )

        self.assertEqual(1, substitutions)
        self.assertEqual("APPLIED", result["status"])
        self.assertEqual([], list(outside.iterdir()))
        receipt = json.loads((root / ".cw/runtime/runtime-binding-receipts" / f"{proposal['proposal_id']}.json").read_text(encoding="utf-8"))
        self.assertTrue((root / receipt["backup"] / "state.json").is_file())
        self.assertTrue((root / receipt["backup"] / "protected-codex/hooks.json").is_file())
        self.assertNotEqual(old_hooks, (root / ".codex/hooks.json").read_bytes())
        self.assertNotEqual(old_phase_gate, (root / ".codex/hooks/phase_gate.py").read_bytes())

    def test_runtime_binding_apply_fails_closed_without_atomic_nofollow_identity(self) -> None:
        old_hooks, old_phase_gate = _make_runtime_binding_needed(self.repo)
        from cw.core.build import runtime_identity

        weak_identity = {**runtime_identity(), "filesystem_identity": "path_checked_only"}
        with patch("cw.core.protected_metadata_reconciliation.runtime_identity", return_value=weak_identity):
            proposal = self.runtime_proposal(self.repo.root, "Verify unsupported atomic runtime binding is rejected")
            with self.assertRaisesRegex(CwError, "descriptor-relative no-follow"):
                apply_runtime_binding(
                    self.repo.root, proposal["proposal_id"], proposal["proposal_sha256"],
                    _runtime_authorization(proposal),
                )

        self.assertEqual(old_hooks, (self.repo.root / ".codex/hooks.json").read_bytes())
        self.assertEqual(old_phase_gate, (self.repo.root / ".codex/hooks/phase_gate.py").read_bytes())
        self.assertFalse((self.repo.root / TRANSACTION).exists())
        self.assertFalse((self.repo.root / ".cw/runtime/runtime-binding-receipts" / f"{proposal['proposal_id']}.json").exists())

    def test_runtime_binding_persistence_fails_closed_without_dirfd_primitives(self) -> None:
        old_hooks, old_phase_gate = _make_runtime_binding_needed(self.repo)
        proposal = self.runtime_proposal(self.repo.root, "Create a portable fail-closed fixture")
        original_proposal = (self.repo.root / proposal["proposal_reference"]).read_bytes()
        with patch.object(protected_metadata, "_runtime_binding_dirfd_available", return_value=False):
            preview = prepare_runtime_binding(self.repo.root, "Inspect without unsafe proposal persistence")
            self.assertEqual("DRY_RUN", preview["status"])
            self.assertFalse(preview["persisted"])
            self.assertTrue(preview["approval_required"])
            proposal_dir = self.repo.root / protected_metadata.RUNTIME_BINDING_PROPOSALS
            proposals_before = sorted(item.name for item in proposal_dir.iterdir())
            with self.assertRaisesRegex(CwError, "descriptor-relative no-follow"):
                create_runtime_binding_proposal(self.repo.root, "Reject unsafe proposal persistence")
            with self.assertRaisesRegex(CwError, "descriptor-relative no-follow"):
                create_runtime_binding_rollback_proposal(
                    self.repo.root, proposal["proposal_id"], "Reject unsafe rollback proposal persistence",
                )
            with self.assertRaisesRegex(CwError, "descriptor-relative no-follow"):
                apply_runtime_binding(
                    self.repo.root, proposal["proposal_id"], proposal["proposal_sha256"],
                    _runtime_authorization(proposal),
                )
            self.assertEqual(proposals_before, sorted(item.name for item in proposal_dir.iterdir()))
            self.assertEqual(original_proposal, (self.repo.root / proposal["proposal_reference"]).read_bytes())
            self.assertFalse((self.repo.root / TRANSACTION).exists())
            self.assertFalse((self.repo.root / ".cw/runtime/runtime-binding-receipts" / f"{proposal['proposal_id']}.json").exists())
        self.assertEqual(old_hooks, (self.repo.root / ".codex/hooks.json").read_bytes())
        self.assertEqual(old_phase_gate, (self.repo.root / ".codex/hooks/phase_gate.py").read_bytes())

    def test_runtime_binding_capability_probe_requires_atomic_replace_and_nofollow_link(self) -> None:
        _make_runtime_binding_needed(self.repo)
        dirfd_functions = set(os.supports_dir_fd)
        follow_symlink_functions = set(getattr(os, "supports_follow_symlinks", set()))
        backup_dir = self.repo.root / ".cw/backups"
        proposal_dir = self.repo.root / protected_metadata.RUNTIME_BINDING_PROPOSALS

        def snapshot(directory: Path) -> tuple[tuple[str, bytes], ...] | None:
            if not directory.exists():
                return None
            return tuple(sorted(
                (path.relative_to(directory).as_posix(), path.read_bytes())
                for path in directory.rglob("*") if path.is_file()
            ))

        backups_before = snapshot(backup_dir)
        proposals_before = snapshot(proposal_dir)
        for missing_capability in ("rename_dir_fd", "link_nofollow"):
            with self.subTest(capability=missing_capability):
                unsupported_dirfd = set(dirfd_functions)
                unsupported_follow = set(follow_symlink_functions)
                if missing_capability == "rename_dir_fd":
                    unsupported_dirfd.discard(os.rename)
                else:
                    unsupported_follow.discard(os.link)
                follow_patch = (
                    patch.object(os, "supports_follow_symlinks", unsupported_follow)
                    if hasattr(os, "supports_follow_symlinks") else nullcontext()
                )
                with patch.object(os, "supports_dir_fd", unsupported_dirfd), follow_patch:
                    self.assertFalse(protected_metadata._runtime_binding_dirfd_available())
                    with self.assertRaisesRegex(CwError, "descriptor-relative no-follow"):
                        create_runtime_binding_proposal(
                            self.repo.root, f"Reject missing {missing_capability} capability",
                        )
                self.assertFalse((self.repo.root / TRANSACTION).exists())
                self.assertEqual(backups_before, snapshot(backup_dir))
                self.assertEqual(proposals_before, snapshot(proposal_dir))

    def test_runtime_binding_requires_exact_authorization_and_replays_idempotently(self) -> None:
        old_hooks, old_phase_gate = _make_runtime_binding_needed(self.repo)
        proposal = self.runtime_proposal(self.repo.root, "Bind the isolated fixture to this verified runtime")
        self.require_atomic_runtime_binding(proposal)
        with self.assertRaises(CwError):
            apply_runtime_binding(
                self.repo.root, proposal["proposal_id"], "sha256:" + "0" * 64,
                _runtime_authorization(proposal),
            )

        result = apply_runtime_binding(
            self.repo.root, proposal["proposal_id"], proposal["proposal_sha256"],
            _runtime_authorization(proposal),
        )
        self.assertEqual("APPLIED", result["status"])
        self.assertFalse(result["gate_created"])
        self.assertFalse(result["readiness_granted"])
        self.assertNotEqual(old_hooks, (self.repo.root / ".codex/hooks.json").read_bytes())
        self.assertNotEqual(old_phase_gate, (self.repo.root / ".codex/hooks/phase_gate.py").read_bytes())
        self.assertEqual("APPLIED", show_runtime_binding_proposal(self.repo.root, proposal["proposal_id"])["status"])
        replay = apply_runtime_binding(
            self.repo.root, proposal["proposal_id"], proposal["proposal_sha256"],
            _runtime_authorization(proposal),
        )
        self.assertTrue(replay["idempotent_replay"])
        self.assertEqual("IN_PROGRESS", load_state(self.repo.root)["status"])

    def test_runtime_binding_interruption_recovers_applied_files_and_receipt(self) -> None:
        _make_runtime_binding_needed(self.repo)
        proposal = self.runtime_proposal(self.repo.root, "Exercise runtime binding recovery")
        self.require_atomic_runtime_binding(proposal)

        def interrupt(point: str) -> None:
            if point == "after_file:.codex/hooks.json":
                raise RuntimeError("simulated interruption")

        with self.assertRaisesRegex(RuntimeError, "simulated interruption"):
            apply_runtime_binding(
                self.repo.root, proposal["proposal_id"], proposal["proposal_sha256"],
                _runtime_authorization(proposal), failure_injector=interrupt,
            )
        recovered = recover_protected_metadata_reconciliation(self.repo.root)
        self.assertTrue(recovered["committed"])
        self.assertEqual("APPLIED", show_runtime_binding_proposal(self.repo.root, proposal["proposal_id"])["status"])

    def test_runtime_binding_receipt_is_commit_record_after_cleanup_interruption(self) -> None:
        _make_runtime_binding_needed(self.repo)
        proposal = self.runtime_proposal(self.repo.root, "Preserve a committed binding after cleanup interruption")
        self.require_atomic_runtime_binding(proposal)

        def interrupt_after_receipt(point: str) -> None:
            if point == "after_receipt":
                raise RuntimeError("synthetic cleanup interruption")

        with self.assertRaises(RuntimeError):
            apply_runtime_binding(
                self.repo.root, proposal["proposal_id"], proposal["proposal_sha256"],
                _runtime_authorization(proposal), failure_injector=interrupt_after_receipt,
            )
        state_path = self.repo.root / ".cw/state.json"
        state_path.write_bytes(state_path.read_bytes() + b"\n")

        recovered = recover_protected_metadata_reconciliation(self.repo.root)
        self.assertTrue(recovered["committed"])
        self.assertEqual("verified_receipt_is_commit_record", recovered["reason"])
        self.assertEqual("APPLIED", show_runtime_binding_proposal(self.repo.root, proposal["proposal_id"])["status"])
        self.assertFalse((self.repo.root / TRANSACTION).exists())

    def test_runtime_binding_recovery_rechecks_cas_after_completing_a_partial_write(self) -> None:
        old_hooks, old_phase_gate = _make_runtime_binding_needed(self.repo)
        proposal = self.runtime_proposal(self.repo.root, "Recheck CAS after completing interrupted binding")
        self.require_atomic_runtime_binding(proposal)

        def interrupt_after_first_file(point: str) -> None:
            if point == "after_file:.codex/hooks.json":
                raise RuntimeError("synthetic first-file interruption")

        with self.assertRaises(RuntimeError):
            apply_runtime_binding(
                self.repo.root, proposal["proposal_id"], proposal["proposal_sha256"],
                _runtime_authorization(proposal), failure_injector=interrupt_after_first_file,
            )
        state_path = self.repo.root / ".cw/state.json"
        original_write = protected_metadata._write_runtime_binding_file
        state_changed = False

        def change_state_during_recovery(*args: object, **kwargs: object) -> None:
            nonlocal state_changed
            original_write(*args, **kwargs)  # type: ignore[arg-type]
            if not state_changed:
                state_path.write_bytes(state_path.read_bytes() + b"\n")
                state_changed = True

        with patch.object(protected_metadata, "_write_runtime_binding_file", side_effect=change_state_during_recovery):
            recovered = recover_protected_metadata_reconciliation(self.repo.root)

        self.assertFalse(recovered["committed"])
        self.assertEqual(old_hooks, (self.repo.root / ".codex/hooks.json").read_bytes())
        self.assertEqual(old_phase_gate, (self.repo.root / ".codex/hooks/phase_gate.py").read_bytes())
        self.assertFalse((self.repo.root / ".cw/runtime/runtime-binding-receipts" / f"{proposal['proposal_id']}.json").exists())
        self.assertFalse((self.repo.root / TRANSACTION).exists())
        self.assertFalse((self.repo.root / ".cw/gates/01-phase-1.approved.json").exists())

    def test_runtime_binding_rejects_concurrent_parent_symlink_substitution(self) -> None:
        _make_runtime_binding_needed(self.repo)
        proposal = self.runtime_proposal(self.repo.root, "Reject a concurrent protected-parent substitution")
        self.require_atomic_runtime_binding(proposal)
        outside = self.repo.root / "outside"
        outside.mkdir()
        external_file = outside / "phase_gate.py"
        external_file.write_text("unmodified external file\n", encoding="utf-8")
        hooks_dir = self.repo.root / ".codex/hooks"
        moved_hooks_dir = self.repo.root / ".codex/hooks-held"

        def substitute_parent(point: str) -> None:
            if point == "after_file:.codex/hooks.json":
                hooks_dir.rename(moved_hooks_dir)
                hooks_dir.symlink_to(outside, target_is_directory=True)

        try:
            with self.assertRaises(CwError):
                apply_runtime_binding(
                    self.repo.root, proposal["proposal_id"], proposal["proposal_sha256"],
                    _runtime_authorization(proposal), failure_injector=substitute_parent,
                )
            self.assertEqual("unmodified external file\n", external_file.read_text(encoding="utf-8"))
            self.assertFalse((self.repo.root / ".cw/runtime/runtime-binding-receipts" / f"{proposal['proposal_id']}.json").exists())
        finally:
            hooks_dir.unlink()
            moved_hooks_dir.rename(hooks_dir)

        recovered = recover_protected_metadata_reconciliation(self.repo.root)
        self.assertTrue(recovered["committed"])
        self.assertEqual("APPLIED", show_runtime_binding_proposal(self.repo.root, proposal["proposal_id"])["status"])

    def test_runtime_binding_rejects_project_root_replacement_after_transaction(self) -> None:
        old_hooks, old_phase_gate = _make_runtime_binding_needed(self.repo)
        root = self.repo.root
        proposal = self.runtime_proposal(root, "Reject project-root replacement during apply")
        self.require_atomic_runtime_binding(proposal)
        held_root = root.with_name(root.name + "-held")
        replacement_root = root.with_name(root.name + "-replacement")
        shutil.copytree(root, replacement_root)

        def replace_root(point: str) -> None:
            if point == "after_transaction":
                root.rename(held_root)
                replacement_root.rename(root)

        try:
            with self.assertRaises(CwError) as replaced:
                apply_runtime_binding(
                    root, proposal["proposal_id"], proposal["proposal_sha256"],
                    _runtime_authorization(proposal), failure_injector=replace_root,
                )
            self.assertEqual("TRANSACTION_RECOVERY_REQUIRED", replaced.exception.code.value)
            self.assertEqual(old_hooks, (root / ".codex/hooks.json").read_bytes())
            self.assertEqual(old_phase_gate, (root / ".codex/hooks/phase_gate.py").read_bytes())
            self.assertFalse((root / TRANSACTION).exists())
            self.assertFalse((root / ".cw/runtime/runtime-binding-receipts" / f"{proposal['proposal_id']}.json").exists())
        finally:
            if root.exists():
                root.rename(replacement_root)
            if held_root.exists():
                held_root.rename(root)
            if replacement_root.exists():
                shutil.rmtree(replacement_root)

        recovered = recover_protected_metadata_reconciliation(root)
        self.assertFalse(recovered["committed"])
        self.assertEqual(old_hooks, (root / ".codex/hooks.json").read_bytes())
        self.assertEqual(old_phase_gate, (root / ".codex/hooks/phase_gate.py").read_bytes())
        self.assertFalse((root / TRANSACTION).exists())

    def test_runtime_binding_recovery_rejects_replaced_project_root_without_writes(self) -> None:
        _make_runtime_binding_needed(self.repo)
        root = self.repo.root
        proposal = self.runtime_proposal(root, "Reject project-root replacement during recovery")
        self.require_atomic_runtime_binding(proposal)

        def interrupt_after_first_file(point: str) -> None:
            if point == "after_file:.codex/hooks.json":
                raise RuntimeError("synthetic interruption before root replacement")

        with self.assertRaises(RuntimeError):
            apply_runtime_binding(
                root, proposal["proposal_id"], proposal["proposal_sha256"],
                _runtime_authorization(proposal), failure_injector=interrupt_after_first_file,
            )
        held_root = root.with_name(root.name + "-held")
        replacement_root = root.with_name(root.name + "-replacement")
        shutil.copytree(root, replacement_root)
        copied_hooks = (replacement_root / ".codex/hooks.json").read_bytes()
        copied_phase_gate = (replacement_root / ".codex/hooks/phase_gate.py").read_bytes()
        copied_transaction = (replacement_root / TRANSACTION).read_bytes()
        root.rename(held_root)
        replacement_root.rename(root)
        try:
            with self.assertRaises(CwError) as replaced:
                recover_protected_metadata_reconciliation(root)
            self.assertEqual("TRANSACTION_RECOVERY_REQUIRED", replaced.exception.code.value)
            self.assertEqual(copied_hooks, (root / ".codex/hooks.json").read_bytes())
            self.assertEqual(copied_phase_gate, (root / ".codex/hooks/phase_gate.py").read_bytes())
            self.assertEqual(copied_transaction, (root / TRANSACTION).read_bytes())
            self.assertFalse((root / ".cw/locks/operation.lock").exists())
        finally:
            root.rename(replacement_root)
            held_root.rename(root)
            if replacement_root.exists():
                shutil.rmtree(replacement_root)

        recovered = recover_protected_metadata_reconciliation(root)
        self.assertTrue(recovered["committed"])
        self.assertEqual("APPLIED", show_runtime_binding_proposal(root, proposal["proposal_id"])["status"])

    def test_protected_metadata_recovery_rechecks_root_after_lock_acquisition(self) -> None:
        root = self.repo.root
        proposal = create_protected_metadata_reconciliation_proposal(root, "Reject root replacement after recovery lock")

        def interrupt_after_transaction(point: str) -> None:
            if point == "after_transaction":
                raise RuntimeError("synthetic interruption before state write")

        with self.assertRaises(RuntimeError):
            apply_protected_metadata_reconciliation(
                root, proposal["proposal_id"], proposal["proposal_sha256"], _authorization(proposal),
                failure_injector=interrupt_after_transaction,
            )
        transaction_before = (root / TRANSACTION).read_bytes()
        held_root = root.with_name(root.name + "-held")
        replacement_root = root.with_name(root.name + "-replacement")
        shutil.copytree(root, replacement_root)
        state_before = (replacement_root / ".cw/state.json").read_bytes()
        original_lock = locking.operation_lock

        @contextmanager
        def replace_root_after_lock(
            lock_root: Path,
            operation: str,
            *,
            expected_root_identity: tuple[int, int] | None = None,
        ):
            with original_lock(lock_root, operation, expected_root_identity=expected_root_identity):
                if operation == "protected-metadata-recover":
                    root.rename(held_root)
                    replacement_root.rename(root)
                yield

        try:
            with patch("cw.core.locking.operation_lock", replace_root_after_lock), self.assertRaises(CwError) as replaced:
                recover_protected_metadata_reconciliation(root)
            self.assertEqual("TRANSACTION_RECOVERY_REQUIRED", replaced.exception.code.value)
            self.assertEqual(transaction_before, (root / TRANSACTION).read_bytes())
            self.assertEqual(state_before, (root / ".cw/state.json").read_bytes())
            self.assertFalse((root / ".cw/locks/operation.lock").exists())
        finally:
            root.rename(replacement_root)
            held_root.rename(root)
            if replacement_root.exists():
                shutil.rmtree(replacement_root)

        recovered = recover_protected_metadata_reconciliation(root)
        self.assertFalse(recovered["committed"])
        self.assertFalse((root / TRANSACTION).exists())

    def test_protected_metadata_recovery_rejects_root_replacement_before_receipt_creation(self) -> None:
        if not protected_metadata._runtime_binding_dirfd_available():
            self.skipTest("root-pinned recovery requires descriptor-relative no-follow operations")
        root = self.repo.root
        proposal = create_protected_metadata_reconciliation_proposal(root, "Reject root replacement before recovery receipt")

        def interrupt_after_state(point: str) -> None:
            if point == "after_state":
                raise RuntimeError("synthetic interruption before receipt creation")

        with self.assertRaises(RuntimeError):
            apply_protected_metadata_reconciliation(
                root, proposal["proposal_id"], proposal["proposal_sha256"], _authorization(proposal),
                failure_injector=interrupt_after_state,
            )
        held_root = root.with_name(root.name + "-held")
        replacement_root = root.with_name(root.name + "-replacement")
        shutil.copytree(root, replacement_root)
        replacement_state = (replacement_root / ".cw/state.json").read_bytes()
        replacement_transaction = (replacement_root / TRANSACTION).read_bytes()
        original_validate = protected_metadata._validate_proposal

        def replace_root_after_transaction_load(project_root: Path, identifier: str) -> dict[str, object]:
            result = original_validate(project_root, identifier)
            root.rename(held_root)
            replacement_root.rename(root)
            return result

        try:
            with patch.object(protected_metadata, "_validate_proposal", replace_root_after_transaction_load), self.assertRaises(CwError) as replaced:
                recover_protected_metadata_reconciliation(root)
            self.assertEqual("OPERATION_CONFLICT", replaced.exception.code.value)
            self.assertEqual(replacement_state, (root / ".cw/state.json").read_bytes())
            self.assertEqual(replacement_transaction, (root / TRANSACTION).read_bytes())
            self.assertFalse((root / protected_metadata.RECEIPTS / f"{proposal['proposal_id']}.json").exists())
        finally:
            root.rename(replacement_root)
            held_root.rename(root)
            if replacement_root.exists():
                shutil.rmtree(replacement_root)

        recovered = recover_protected_metadata_reconciliation(root)
        self.assertTrue(recovered["committed"])
        self.assertFalse((root / TRANSACTION).exists())
        self.assertTrue((root / protected_metadata.RECEIPTS / f"{proposal['proposal_id']}.json").is_file())

    def test_runtime_binding_rolls_back_when_state_changes_during_transaction(self) -> None:
        old_hooks, old_phase_gate = _make_runtime_binding_needed(self.repo)
        proposal = self.runtime_proposal(self.repo.root, "Recover runtime binding after a state CAS race")
        self.require_atomic_runtime_binding(proposal)
        state_path = self.repo.root / ".cw/state.json"

        def mutate_state(point: str) -> None:
            if point == "after_file:.codex/hooks.json":
                state_path.write_bytes(state_path.read_bytes() + b"\n")

        with self.assertRaises(CwError) as changed:
            apply_runtime_binding(
                self.repo.root, proposal["proposal_id"], proposal["proposal_sha256"],
                _runtime_authorization(proposal), failure_injector=mutate_state,
            )
        self.assertEqual("TRANSACTION_RECOVERY_REQUIRED", changed.exception.code.value)
        recovered = recover_protected_metadata_reconciliation(self.repo.root)
        self.assertFalse(recovered["committed"])
        self.assertEqual(old_hooks, (self.repo.root / ".codex/hooks.json").read_bytes())
        self.assertEqual(old_phase_gate, (self.repo.root / ".codex/hooks/phase_gate.py").read_bytes())
        self.assertFalse((self.repo.root / ".cw/runtime/runtime-binding-receipts" / f"{proposal['proposal_id']}.json").exists())

    def test_runtime_binding_rolls_back_if_runtime_identity_changes_during_transaction(self) -> None:
        old_hooks, old_phase_gate = _make_runtime_binding_needed(self.repo)
        proposal = self.runtime_proposal(self.repo.root, "Reject runtime replacement during binding")
        self.require_atomic_runtime_binding(proposal)
        changed_runtime = {
            **proposal["target_runtime"],
            "package_sha256": "sha256:" + "f" * 64,
        }

        with patch(
            "cw.core.protected_metadata_reconciliation.runtime_identity",
            side_effect=[proposal["target_runtime"], changed_runtime, changed_runtime],
        ):
            with self.assertRaises(CwError) as changed:
                apply_runtime_binding(
                    self.repo.root, proposal["proposal_id"], proposal["proposal_sha256"],
                    _runtime_authorization(proposal),
                )
            self.assertEqual("TRANSACTION_RECOVERY_REQUIRED", changed.exception.code.value)
            recovered = recover_protected_metadata_reconciliation(self.repo.root)

        self.assertFalse(recovered["committed"])
        self.assertEqual("target_runtime_changed", recovered["reason"])
        self.assertEqual(old_hooks, (self.repo.root / ".codex/hooks.json").read_bytes())
        self.assertEqual(old_phase_gate, (self.repo.root / ".codex/hooks/phase_gate.py").read_bytes())
        self.assertFalse((self.repo.root / TRANSACTION).exists())
        self.assertFalse((self.repo.root / ".cw/runtime/runtime-binding-receipts" / f"{proposal['proposal_id']}.json").exists())

    def test_runtime_binding_rolls_back_from_verified_backup(self) -> None:
        old_hooks, old_phase_gate = _make_runtime_binding_needed(self.repo)
        proposal = self.runtime_proposal(self.repo.root, "Exercise runtime binding rollback")
        self.require_atomic_runtime_binding(proposal)
        applied = apply_runtime_binding(
            self.repo.root, proposal["proposal_id"], proposal["proposal_sha256"],
            _runtime_authorization(proposal),
        )
        rollback = self.runtime_rollback_proposal(
            self.repo.root, proposal["proposal_id"], "Restore the exact prior controller binding",
        )
        restored = apply_runtime_binding(
            self.repo.root, rollback["proposal_id"], rollback["proposal_sha256"],
            _runtime_authorization(rollback),
        )

        self.assertEqual("APPLIED", restored["status"])
        self.assertEqual(old_hooks, (self.repo.root / ".codex/hooks.json").read_bytes())
        self.assertEqual(old_phase_gate, (self.repo.root / ".codex/hooks/phase_gate.py").read_bytes())
        self.assertNotEqual(applied["receipt_sha256"], restored["receipt_sha256"])

    def test_runtime_binding_rollback_rejects_changed_previously_verified_runtime(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cw-runtime-binding-previous-") as temporary:
            previous_runtime = Path(temporary) / "previous"
            source_root = Path(__file__).parents[1]
            shutil.copytree(
                source_root / "cw", previous_runtime / "cw",
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
            )
            shutil.copy2(source_root / "VERSION", previous_runtime / "VERSION")
            (previous_runtime / "BUILD.json").write_text(
                json.dumps({"commit": "previous-runtime-fixture", "source": "fixture"}),
                encoding="utf-8",
            )
            hooks = self.repo.root / ".codex/hooks.json"
            document = json.loads(hooks.read_text(encoding="utf-8"))
            for group in document["hooks"]["Stop"]:
                for entry in group["hooks"]:
                    if entry.get("type") == "command":
                        entry["command"] = protected_metadata.controller_hook_command(
                            previous_runtime, Path(sys.executable),
                        )
            hooks.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
            phase_gate = self.repo.root / ".codex/hooks/phase_gate.py"
            source = phase_gate.read_text(encoding="utf-8")
            current_line = next(line for line in source.splitlines() if line.startswith("CONTROLLER_COMMAND:"))
            source = source.replace(
                current_line,
                f"CONTROLLER_COMMAND: list[str] = {json.dumps(protected_metadata.controller_command_prefix(previous_runtime, Path(sys.executable)))}",
                1,
            )
            phase_gate.write_text(source, encoding="utf-8")

            proposal = self.runtime_proposal(self.repo.root, "Bind from a verified previous runtime")
            self.require_atomic_runtime_binding(proposal)
            self.assertEqual("verified", proposal["current_runtime"]["status"])
            applied = apply_runtime_binding(
                self.repo.root, proposal["proposal_id"], proposal["proposal_sha256"],
                _runtime_authorization(proposal),
            )
            self.assertEqual("APPLIED", applied["status"])
            (previous_runtime / "cw/changed-after-binding.py").write_text("replacement = True\n", encoding="utf-8")

            with self.assertRaisesRegex(CwError, "previously bound runtime changed"):
                self.runtime_rollback_proposal(
                    self.repo.root, proposal["proposal_id"], "Reject a rollback to a changed runtime.",
                )

    def test_runtime_binding_receipt_must_match_its_proposal_and_project(self) -> None:
        _make_runtime_binding_needed(self.repo)
        proposal = self.runtime_proposal(self.repo.root, "Bind and verify exact receipt linkage")
        self.require_atomic_runtime_binding(proposal)
        applied = apply_runtime_binding(
            self.repo.root, proposal["proposal_id"], proposal["proposal_sha256"],
            _runtime_authorization(proposal),
        )
        receipt_path = self.repo.root / applied["receipt"]
        original = json.loads(receipt_path.read_text(encoding="utf-8"))
        for field, value in (
            ("proposal_sha256", "sha256:" + "f" * 64),
            ("project_id", "another-project"),
        ):
            tampered = {**original, field: value}
            tampered["receipt_sha256"] = protected_metadata._digest(tampered, omit=("receipt_sha256",))
            receipt_path.write_text(json.dumps(tampered, sort_keys=True) + "\n", encoding="utf-8")
            with self.assertRaises(CwError):
                show_runtime_binding_proposal(self.repo.root, proposal["proposal_id"])
            with self.assertRaises(CwError):
                self.runtime_rollback_proposal(
                    self.repo.root, proposal["proposal_id"], "Reject a self-consistent detached receipt.",
                )
        receipt_path.write_text(json.dumps(original, sort_keys=True) + "\n", encoding="utf-8")

    def test_runtime_binding_rejects_stale_state_and_unrecognized_hook(self) -> None:
        _make_runtime_binding_needed(self.repo)
        proposal = self.runtime_proposal(self.repo.root, "Exercise stale runtime binding CAS")
        state_path = self.repo.root / ".cw/state.json"
        state_path.write_bytes(state_path.read_bytes() + b"\n")
        with self.assertRaises(CwError):
            apply_runtime_binding(
                self.repo.root, proposal["proposal_id"], proposal["proposal_sha256"],
                _runtime_authorization(proposal),
            )

        fresh = _revisioned_repo()
        try:
            hooks = fresh.root / ".codex/hooks.json"
            document = json.loads(hooks.read_text(encoding="utf-8"))
            for group in document["hooks"]["Stop"]:
                for entry in group["hooks"]:
                    if entry.get("type") == "command":
                        entry["command"] = "sh ./untrusted-controller.sh"
            hooks.write_text(json.dumps(document), encoding="utf-8")
            with self.assertRaises(CwError):
                prepare_runtime_binding(fresh.root, "Reject an unrecognized controller")
        finally:
            fresh.close()

    def test_runtime_binding_rejects_changed_target_identity_and_concurrent_file_change(self) -> None:
        _make_runtime_binding_needed(self.repo)
        proposal = self.runtime_proposal(self.repo.root, "Exercise runtime identity CAS")
        changed_runtime = dict(proposal["target_runtime"])
        changed_runtime["package_sha256"] = "sha256:" + "f" * 64
        with patch(
            "cw.core.protected_metadata_reconciliation.runtime_identity",
            return_value=changed_runtime,
        ), self.assertRaises(CwError):
            apply_runtime_binding(
                self.repo.root, proposal["proposal_id"], proposal["proposal_sha256"],
                _runtime_authorization(proposal),
            )

        hooks = self.repo.root / ".codex/hooks.json"
        hooks.write_bytes(hooks.read_bytes() + b" ")
        self.assertEqual("STALE", show_runtime_binding_proposal(self.repo.root, proposal["proposal_id"])["status"])
        with self.assertRaises(CwError):
            apply_runtime_binding(
                self.repo.root, proposal["proposal_id"], proposal["proposal_sha256"],
                _runtime_authorization(proposal),
            )

    def test_runtime_binding_rejects_tampered_backup_receipt(self) -> None:
        _make_runtime_binding_needed(self.repo)
        proposal = self.runtime_proposal(self.repo.root, "Exercise runtime receipt integrity")
        self.require_atomic_runtime_binding(proposal)
        result = apply_runtime_binding(
            self.repo.root, proposal["proposal_id"], proposal["proposal_sha256"],
            _runtime_authorization(proposal),
        )
        receipt = json.loads((self.repo.root / result["receipt"]).read_text(encoding="utf-8"))
        backup = self.repo.root / receipt["backup"] / "protected-codex/hooks.json"
        backup.write_bytes(backup.read_bytes() + b"tampered")

        with self.assertRaises(CwError):
            show_runtime_binding_proposal(self.repo.root, proposal["proposal_id"])


if __name__ == "__main__":
    unittest.main()
