from __future__ import annotations

import unittest
from dataclasses import replace
from unittest.mock import patch

from cw.checks.review_evidence import observed_change_evidence
from cw.core.errors import CwError, ErrorCode
from cw.core.session import create_session
from cw.execution.changes import changed_project_paths, project_change_snapshot
from cw.execution.events import (
    CodexEventParser,
    ExecutionEvent,
    ExecutionEventType,
    ExecutionState,
)
from cw.execution.runs import RunRecorder, new_run_id
from tests.helpers import TempRepo


class ExecutionChangeEvidenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = TempRepo()

    def tearDown(self) -> None:
        self.repo.close()

    def _managed_run(self):
        phase = self.repo.workflow.phases[0]
        run_id = new_run_id()
        session = create_session(self.repo.root, self.repo.workflow, phase, run_id=run_id)
        before = project_change_snapshot(self.repo.root)
        self.assertIsNotNone(before)
        recorder = RunRecorder(
            self.repo.root,
            run_id=run_id,
            phase_id=phase.id,
            role="implementation",
            session_id=session["session_id"],
            project_changes_before=before,
            track_project_changes=True,
        )
        return phase, session, recorder

    def test_snapshot_detects_added_modified_and_removed_project_paths(self) -> None:
        before = project_change_snapshot(self.repo.root)
        self.assertIsNotNone(before)
        added = self.repo.root / "docs" / "new.md"
        added.parent.mkdir(parents=True, exist_ok=True)
        added.write_text("new\n", encoding="utf-8")
        changed = project_change_snapshot(self.repo.root)
        self.assertIsNotNone(changed)
        entries = changed_project_paths(before, changed)
        self.assertEqual("added", next(item["kind"] for item in entries or [] if item["path"] == "docs/new.md"))

        added.write_text("modified\n", encoding="utf-8")
        modified = project_change_snapshot(self.repo.root)
        entries = changed_project_paths(changed, modified)
        self.assertEqual("modified", next(item["kind"] for item in entries or [] if item["path"] == "docs/new.md"))

        added.unlink()
        deleted = project_change_snapshot(self.repo.root)
        entries = changed_project_paths(changed, deleted)
        self.assertEqual("removed", next(item["kind"] for item in entries or [] if item["path"] == "docs/new.md"))

    def test_git_status_output_limit_fails_closed(self) -> None:
        extra = self.repo.root / "docs" / "large-inventory.md"
        extra.parent.mkdir(parents=True, exist_ok=True)
        extra.write_text("new\n", encoding="utf-8")
        with patch("cw.execution.changes.MAX_STATUS_BYTES", 1):
            self.assertIsNone(project_change_snapshot(self.repo.root))

    def test_dense_directory_uses_complete_hierarchical_fingerprint(self) -> None:
        vendor = self.repo.root / "vendor" / "fixture"
        vendor.mkdir(parents=True)
        for name in ("one.rs", "two.rs", "three.rs", "four.rs"):
            (vendor / name).write_text(f"// {name}\n", encoding="utf-8")
        supplemental = self.repo.root / "docs" / "supplemental.md"
        supplemental.parent.mkdir(parents=True, exist_ok=True)
        supplemental.write_text("reviewed separately\n", encoding="utf-8")

        with patch("cw.execution.changes.MAX_CHANGE_ENTRIES", 3):
            before = project_change_snapshot(self.repo.root)
            self.assertIsNotNone(before)
            self.assertIn("vendor", before)
            self.assertTrue(before["vendor"].startswith("content-tree:sha256:"))
            self.assertIn("docs/supplemental.md", before)
            self.assertFalse(any(path.startswith("vendor/") for path in before))

            after = project_change_snapshot(self.repo.root)
            self.assertEqual([], changed_project_paths(before, after))

            supplemental.write_text("unrelated change\n", encoding="utf-8")
            unrelated = changed_project_paths(before, project_change_snapshot(self.repo.root))
            self.assertEqual(["docs/supplemental.md"], [item["path"] for item in unrelated or []])
            supplemental.write_text("reviewed separately\n", encoding="utf-8")

            (vendor / "two.rs").write_text("// changed\n", encoding="utf-8")
            changed = changed_project_paths(before, project_change_snapshot(self.repo.root))

        self.assertEqual(1, len(changed or []))
        self.assertEqual("vendor", changed[0]["path"])
        self.assertTrue(changed[0]["hierarchical_inventory"])

    def test_dense_out_of_scope_tree_change_still_blocks_review(self) -> None:
        vendor = self.repo.root / "vendor" / "fixture"
        vendor.mkdir(parents=True)
        for name in ("one.rs", "two.rs", "three.rs", "four.rs"):
            (vendor / name).write_text(f"// {name}\n", encoding="utf-8")

        with patch("cw.execution.changes.MAX_CHANGE_ENTRIES", 3):
            phase, session, recorder = self._managed_run()
            (vendor / "two.rs").write_text("// changed\n", encoding="utf-8")
            recorder.set_project_changes_after(project_change_snapshot(self.repo.root))

            with self.assertRaises(CwError) as caught:
                observed_change_evidence(self.repo.root, self.repo.workflow, phase, session)

        self.assertEqual(ErrorCode.REVIEW_EVIDENCE_UNAVAILABLE, caught.exception.code)
        self.assertIn("changed_path_outside_review_scope", caught.exception.details)

    def test_dense_in_scope_tree_change_requires_governed_adoption(self) -> None:
        vendor = self.repo.root / "vendor" / "fixture"
        vendor.mkdir(parents=True)
        for name in ("one.rs", "two.rs", "three.rs", "four.rs"):
            (vendor / name).write_text(f"// {name}\n", encoding="utf-8")

        with patch("cw.execution.changes.MAX_CHANGE_ENTRIES", 3):
            phase, session, recorder = self._managed_run()
            phase = replace(phase, review_paths=("vendor/**",))
            (vendor / "two.rs").write_text("// changed\n", encoding="utf-8")
            recorder.set_project_changes_after(project_change_snapshot(self.repo.root))

            with self.assertRaises(CwError) as caught:
                observed_change_evidence(self.repo.root, self.repo.workflow, phase, session)

        self.assertEqual(ErrorCode.REVIEW_EVIDENCE_UNAVAILABLE, caught.exception.code)
        self.assertIn("hierarchical_change_requires_governed_adoption", caught.exception.details)

    def test_workflow_metadata_is_excluded_before_flat_snapshot_limit(self) -> None:
        supplemental = self.repo.root / "docs" / "supplemental.md"
        supplemental.parent.mkdir(parents=True, exist_ok=True)
        supplemental.write_text("reviewed separately\n", encoding="utf-8")
        status = b"?? .cw/logs/old.json\0?? .codex/hooks.json\0?? docs/supplemental.md\0"

        with (
            patch("cw.execution.changes.MAX_CHANGE_ENTRIES", 1),
            patch("cw.execution.changes._bounded_git_status", return_value=status),
        ):
            snapshot = project_change_snapshot(self.repo.root)

        self.assertEqual({"docs/supplemental.md"}, set(snapshot or {}))

    def test_raw_status_path_limit_remains_fail_closed(self) -> None:
        status = b"?? docs/one.md\0?? docs/two.md\0"
        with (
            patch("cw.execution.changes.MAX_STATUS_PATHS", 1),
            patch("cw.execution.changes._bounded_git_status", return_value=status),
        ):
            self.assertIsNone(project_change_snapshot(self.repo.root))

    def test_hierarchical_snapshot_bounds_root_count(self) -> None:
        for directory in ("vendor-a", "vendor-b"):
            path = self.repo.root / directory
            path.mkdir()
            (path / "one.rs").write_text("one\n", encoding="utf-8")
            (path / "two.rs").write_text("two\n", encoding="utf-8")

        with (
            patch("cw.execution.changes.MAX_CHANGE_ENTRIES", 3),
            patch("cw.execution.changes.MAX_HIERARCHICAL_ROOTS", 1),
        ):
            self.assertIsNone(project_change_snapshot(self.repo.root))

    def test_multiple_hierarchical_roots_share_valid_entry_limits(self) -> None:
        for directory in ("vendor-a", "vendor-b"):
            path = self.repo.root / directory
            path.mkdir()
            for index in range(4):
                (path / f"file-{index}.rs").write_text(f"// {index}\n", encoding="utf-8")

        with patch("cw.execution.changes.MAX_CHANGE_ENTRIES", 3):
            snapshot = project_change_snapshot(self.repo.root)

        self.assertIsNotNone(snapshot)
        self.assertIn("vendor-a", snapshot)
        self.assertIn("vendor-b", snapshot)
        self.assertTrue(snapshot["vendor-a"].startswith("content-tree:sha256:"))
        self.assertTrue(snapshot["vendor-b"].startswith("content-tree:sha256:"))

    def test_event_log_size_limit_blocks_review_evidence(self) -> None:
        phase, session, recorder = self._managed_run()
        recorder.record(
            ExecutionEvent(
                ExecutionEventType.FILE_CHANGED,
                source_type="item.completed",
                files=({"path": "docs/phase-1.md", "kind": "modify"},),
            ),
            ExecutionState.IMPLEMENTING,
        )
        recorder.set_project_changes_after(project_change_snapshot(self.repo.root))

        with patch("cw.checks.review_evidence.MAX_RUN_EVENT_BYTES", 1), self.assertRaises(CwError) as caught:
            observed_change_evidence(self.repo.root, self.repo.workflow, phase, session)

        self.assertEqual(ErrorCode.REVIEW_EVIDENCE_UNAVAILABLE, caught.exception.code)
        self.assertIn("event_change_inventory_too_large", caught.exception.details)

    def test_reviewer_receives_supplemental_in_scope_changed_file(self) -> None:
        phase, session, recorder = self._managed_run()
        extra = self.repo.root / "docs" / "extra.md"
        extra.parent.mkdir(parents=True, exist_ok=True)
        extra.write_text("Additional implementation context.\n", encoding="utf-8")
        recorder.record(
            ExecutionEvent(
                ExecutionEventType.FILE_CHANGED,
                source_type="item.completed",
                files=({"path": "docs/extra.md", "kind": "add"},),
            ),
            ExecutionState.IMPLEMENTING,
        )
        recorder.set_project_changes_after(project_change_snapshot(self.repo.root))

        changes = observed_change_evidence(self.repo.root, self.repo.workflow, phase, session)

        self.assertEqual("docs/extra.md", changes[0]["path"])
        self.assertEqual("added", changes[0]["kind"])
        self.assertTrue(changes[0]["sha256"].startswith("sha256:"))

    def test_changed_file_outside_review_scope_blocks_evidence(self) -> None:
        phase, session, recorder = self._managed_run()
        extra = self.repo.root / "src" / "extra.py"
        extra.parent.mkdir()
        extra.write_text("print('outside')\n", encoding="utf-8")
        recorder.set_project_changes_after(project_change_snapshot(self.repo.root))

        with self.assertRaises(CwError) as caught:
            observed_change_evidence(self.repo.root, self.repo.workflow, phase, session)

        self.assertEqual(ErrorCode.REVIEW_EVIDENCE_UNAVAILABLE, caught.exception.code)
        self.assertIn("changed_path_outside_review_scope", caught.exception.details)

    def test_external_file_event_is_redacted_and_blocks_review(self) -> None:
        phase, session, recorder = self._managed_run()
        recorder.record(
            ExecutionEvent(
                ExecutionEventType.FILE_CHANGED,
                source_type="item.completed",
                files=({"path": "[outside project]", "kind": "modify"},),
            ),
            ExecutionState.IMPLEMENTING,
        )
        recorder.set_project_changes_after(project_change_snapshot(self.repo.root))

        with self.assertRaises(CwError) as caught:
            observed_change_evidence(self.repo.root, self.repo.workflow, phase, session)

        self.assertEqual(ErrorCode.REVIEW_EVIDENCE_UNAVAILABLE, caught.exception.code)
        self.assertIn("changed_path_outside_project", caught.exception.details)

    def test_tampered_change_baseline_blocks_review(self) -> None:
        phase, session, recorder = self._managed_run()
        recorder.set_project_changes_after(project_change_snapshot(self.repo.root))
        reference = recorder.payload["project_change_observation"]["baseline_reference"]
        (self.repo.root / reference).write_text("{}\n", encoding="utf-8")

        with self.assertRaises(CwError) as caught:
            observed_change_evidence(self.repo.root, self.repo.workflow, phase, session)

        self.assertEqual(ErrorCode.REVIEW_EVIDENCE_UNAVAILABLE, caught.exception.code)
        self.assertIn("project_change_baseline_integrity_failed", caught.exception.details)

    def test_event_paths_inside_root_are_relative_and_outside_paths_are_not_leaked(self) -> None:
        parser = CodexEventParser(self.repo.root)
        inside = parser._display_path(str(self.repo.root / "docs" / "phase.md"))
        outside = parser._display_path("/private/customer/source.py")

        self.assertEqual("docs/phase.md", inside)
        self.assertEqual("[outside project]", outside)
        self.assertNotIn("customer", outside)


if __name__ == "__main__":
    unittest.main()
