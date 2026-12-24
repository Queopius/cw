from __future__ import annotations

import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from cw.checks.verification import (
    VerificationExecutor,
    _project_snapshot,
    _snapshot_changes,
    _validate_ephemeral_cache_namespaces,
)
from cw.core.errors import CwError
from cw.core.models import RequiredCommand
from tests.helpers import TempRepo


class VerificationCacheIsolationTests(unittest.TestCase):
    def test_empty_vite_config_cache_directory_is_a_bounded_transient_change(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cw-cache-snapshot-") as temporary:
            root = Path(temporary)
            (root / "node_modules").mkdir()
            before = _project_snapshot(root)
            cache = root / "node_modules" / ".vite-temp"
            cache.mkdir()
            _validate_ephemeral_cache_namespaces(root)
            after = _project_snapshot(root)

            self.assertEqual([], _snapshot_changes(before, after))

    def test_nonempty_vite_config_cache_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cw-cache-snapshot-") as temporary:
            root = Path(temporary)
            cache = root / "node_modules" / ".vite-temp"
            cache.mkdir(parents=True)
            (cache / "unexpected.mjs").write_text("unexpected\n", encoding="utf-8")

            with self.assertRaises(CwError):
                _validate_ephemeral_cache_namespaces(root)

    def test_vite_config_cache_symlink_to_outside_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cw-cache-snapshot-") as temporary:
            base = Path(temporary)
            root = base / "project"
            outside = base / "outside"
            root.mkdir()
            outside.mkdir()
            (root / "node_modules").mkdir()
            (root / "node_modules" / ".vite-temp").symlink_to(outside, target_is_directory=True)

            with self.assertRaises(CwError):
                _validate_ephemeral_cache_namespaces(root)

    def test_verifier_records_the_empty_cache_rule_and_observed_creation(self) -> None:
        repository = TempRepo()
        try:
            phase = repository.workflow.phases[0]
            repository.artifact()
            (repository.root / "create_cache.py").write_text(
                "from pathlib import Path\n"
                "Path('node_modules/.vite-temp').mkdir(parents=True, exist_ok=True)\n",
                encoding="utf-8",
            )
            command = RequiredCommand(command=f"{sys.executable} create_cache.py", timeout_seconds=10)
            (repository.root / "node_modules").mkdir()
            phase = replace(phase, required_commands=(command,))
            workflow = replace(repository.workflow, phases=(phase, *repository.workflow.phases[1:]))

            result = VerificationExecutor().execute(repository.root, workflow, phase)

            self.assertTrue(result.passed, (result.errors, result.checks))
            self.assertIsNotNone(result.receipt_payload)
            checks = result.receipt_payload["preflight"]["checks"]
            self.assertIn("bounded_ephemeral_cache_policy:v1", checks)
            self.assertIn(
                "ephemeral_cache_change:node_modules/.vite-temp:created_empty_directory",
                checks,
            )
        finally:
            repository.close()

    def test_verifier_rejects_unexpected_files_in_the_transient_directory(self) -> None:
        repository = TempRepo()
        try:
            phase = repository.workflow.phases[0]
            repository.artifact()
            (repository.root / "create_cache.py").write_text(
                "from pathlib import Path\n"
                "cache = Path('node_modules/.vite-temp')\n"
                "cache.mkdir(parents=True, exist_ok=True)\n"
                "(cache / 'unexpected.mjs').write_text('not a cache directory')\n",
                encoding="utf-8",
            )
            command = RequiredCommand(command=f"{sys.executable} create_cache.py", timeout_seconds=10)
            (repository.root / "node_modules").mkdir()
            phase = replace(phase, required_commands=(command,))
            workflow = replace(repository.workflow, phases=(phase, *repository.workflow.phases[1:]))

            result = VerificationExecutor().execute(repository.root, workflow, phase)

            self.assertFalse(result.passed)
            self.assertIn("Verification cache directory is unsafe", result.errors[0])
            self.assertIsNone(result.receipt_payload)
        finally:
            repository.close()

    def test_verifier_still_rejects_changes_to_declared_artifacts(self) -> None:
        repository = TempRepo()
        try:
            phase = repository.workflow.phases[0]
            artifact = repository.artifact()
            (repository.root / "change_artifact.py").write_text(
                "from pathlib import Path\n"
                "Path('docs/phase-1.md').write_text('tampered\\n')\n",
                encoding="utf-8",
            )
            command = RequiredCommand(command=f"{sys.executable} change_artifact.py", timeout_seconds=10)
            phase = replace(phase, required_commands=(command,))
            workflow = replace(repository.workflow, phases=(phase, *repository.workflow.phases[1:]))

            result = VerificationExecutor().execute(repository.root, workflow, phase)

            self.assertFalse(result.passed)
            self.assertIn("Verification command mutated the project", result.errors[0])
            self.assertIsNone(result.receipt_payload)
            self.assertEqual("tampered\n", artifact.read_text(encoding="utf-8"))
        finally:
            repository.close()


if __name__ == "__main__":
    unittest.main()
