from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cw.core.build import (
    controller_command_prefix,
    controller_hook_command,
    version_diagnostics,
)


class BuildDiagnosticTests(unittest.TestCase):
    def test_controller_command_is_pinned_to_absolute_interpreter_and_package(self):
        command = controller_command_prefix()
        self.assertTrue(Path(command[0]).is_absolute())
        self.assertEqual("-c", command[1])
        self.assertEqual(str(Path(__file__).parents[1]), command[3])
        self.assertIn("from cw.cli.main import main", command[2])
        self.assertIn("review", controller_hook_command())

    def test_controller_command_runs_without_resolving_cw_from_path(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fake_bin = root / "bin"
            fake_bin.mkdir()
            fake_cw = fake_bin / "cw"
            marker = root / "fake-cw-was-used"
            fake_cw.write_text(f"#!/bin/sh\ntouch '{marker}'\n", encoding="utf-8")
            fake_cw.chmod(0o755)
            environment = {**os.environ, "PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}"}
            completed = subprocess.run(
                [*controller_command_prefix(), "version", "--json"],
                cwd=root,
                env=environment,
                text=True,
                capture_output=True,
                check=False,
                timeout=15,
            )
        self.assertEqual(0, completed.returncode, completed.stderr)
        payload = json.loads(completed.stdout)
        self.assertEqual("0.19.1", payload["version"])
        self.assertFalse(marker.exists())

    def test_stale_source_installation_is_detectable(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary)
            (source / ".git").mkdir()
            (source / "cw").mkdir()
            (source / "pyproject.toml").write_text("[project]\nname='codex-workflow'\n")
            with patch("cw.core.build.build_metadata", return_value={
                "commit": "installed-build", "source": "source-install",
            }), patch("cw.core.build.git_build", return_value="new-source-build"):
                result = version_diagnostics(source)
        self.assertEqual("installed-build", result["build"])
        self.assertEqual("new-source-build", result["source_build"])
        self.assertFalse(result["source_match"])

    def test_version_diagnostics_does_not_resolve_bare_cw_through_path(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary)
            (source / ".git").mkdir()
            (source / "cw").mkdir()
            (source / "pyproject.toml").write_text("[project]\nname='codex-workflow'\n")
            fake_bin = source / "bin"
            fake_bin.mkdir()
            fake_cw = fake_bin / "cw"
            fake_cw.write_text("fake controller")
            fake_cw.chmod(0o755)
            with patch("cw.core.build.build_metadata", return_value={"commit": "installed-build"}), \
                 patch("cw.core.build.git_build", return_value=None), \
                 patch("cw.core.build.sys.argv", ["cw"]), \
                 patch.dict(os.environ, {"PATH": str(fake_bin)}), \
                 patch("cw.core.build.sys.executable", "/python/active"):
                result = version_diagnostics(source)
        self.assertEqual("/python/active", result["executable"])

    def test_version_diagnostics_reports_absolute_windows_launcher(self):
        with tempfile.TemporaryDirectory() as temporary:
            launcher = Path(temporary) / "cw.cmd"
            launcher.write_text("@echo off\n", encoding="utf-8")
            with patch("cw.core.build.build_metadata", return_value={"commit": "installed-build"}), \
                 patch("cw.core.build.sys.argv", [str(launcher)]), \
                 patch("cw.core.build.sys.executable", "/python/active"):
                result = version_diagnostics()
        self.assertEqual(str(launcher.resolve()), result["executable"])


if __name__ == "__main__":
    unittest.main()
