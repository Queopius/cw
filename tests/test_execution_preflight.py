from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from cw.checks.verification import VerificationExecutor
from cw.core.commands import resolve_command_executable
from cw.core.errors import ErrorCode
from cw.core.models import RequiredCommand
from tests.helpers import TempRepo


class VerificationExecutablePreflightTests(unittest.TestCase):
    def setUp(self):
        self.repo = TempRepo(phases=1)

    def tearDown(self):
        self.repo.close()

    def test_missing_executable_fails_before_project_snapshots_or_runtime_creation(self):
        phase = replace(
            self.repo.workflow.phases[0],
            required_commands=(RequiredCommand("cw-tool-that-does-not-exist-19-1"),),
        )

        with patch(
            "cw.checks.verification._project_snapshot",
            side_effect=AssertionError("expensive snapshot ran before executable preflight"),
        ):
            result = VerificationExecutor().execute(self.repo.root, self.repo.workflow, phase)

        self.assertFalse(result.passed)
        self.assertEqual(ErrorCode.VERIFICATION_INFRASTRUCTURE_ERROR.value, result.error_code)
        self.assertIn("executable is unavailable", result.errors[0])
        self.assertFalse((self.repo.root / ".cw/runtime/verification").exists())

    def test_relative_path_is_resolved_and_executed_from_project_root(self):
        self.repo.artifact()
        executable_name = "cw-preflight-fixture" + (".exe" if os.name == "nt" else "")
        project_executable = self.repo.root / executable_name
        project_executable.write_text("project executable\n", encoding="utf-8")
        project_executable.chmod(0o755)

        with tempfile.TemporaryDirectory(prefix="cw-preflight-caller-") as temporary:
            caller = Path(temporary)
            caller_executable = caller / executable_name
            caller_executable.write_text("caller executable\n", encoding="utf-8")
            caller_executable.chmod(0o755)
            previous = Path.cwd()
            search_path = "." + os.pathsep + os.environ.get("PATH", "")
            process = Mock(returncode=0)
            process.communicate.return_value = ("", "")
            popen_calls = []
            real_popen = subprocess.Popen

            def observe_popen(*args, **kwargs):
                if kwargs.get("stdin") is subprocess.DEVNULL:
                    popen_calls.append((args, kwargs))
                    return process
                return real_popen(*args, **kwargs)

            phase = replace(
                self.repo.workflow.phases[0],
                required_commands=(RequiredCommand(executable_name.removesuffix(".exe")),),
            )
            try:
                os.chdir(caller)
                with patch.dict(os.environ, {"PATH": search_path}), patch(
                    "cw.checks.verification.subprocess.Popen", side_effect=observe_popen,
                ):
                    resolved = resolve_command_executable(
                        self.repo.root, phase.required_commands[0].command,
                        path=search_path,
                    )
                    result = VerificationExecutor().execute(
                        self.repo.root, self.repo.workflow, phase,
                    )
            finally:
                os.chdir(previous)

        self.assertEqual(project_executable.resolve(), resolved)
        self.assertNotEqual(caller_executable.resolve(), resolved)
        self.assertTrue(result.passed, result.errors)
        executed_argv = popen_calls[0][0][0]
        self.assertEqual(phase.required_commands[0].command, executed_argv[0])
        self.assertEqual(str(project_executable.resolve()), popen_calls[0][1]["executable"])
        self.assertEqual(self.repo.root, popen_calls[0][1]["cwd"])
        self.assertEqual(
            str(self.repo.root.resolve()) + os.pathsep + search_path.split(os.pathsep, 1)[1],
            popen_calls[0][1]["env"]["PATH"],
        )

    def test_symlinked_command_preserves_alias_argv0_with_resolved_executable(self):
        if os.name == "nt":
            self.skipTest("symlink execution fixture is POSIX-specific")
        self.repo.artifact()
        with tempfile.TemporaryDirectory(prefix="cw-command-alias-") as temporary:
            bin_directory = Path(temporary)
            target = Path("/bin/true").resolve(strict=True)
            alias = bin_directory / "cargo"
            alias.symlink_to(target)
            process = Mock(returncode=0)
            process.communicate.return_value = ("", "")
            popen_calls = []
            real_popen = subprocess.Popen

            def observe_popen(*args, **kwargs):
                if kwargs.get("stdin") is subprocess.DEVNULL:
                    popen_calls.append((args, kwargs))
                    return process
                return real_popen(*args, **kwargs)

            phase = replace(
                self.repo.workflow.phases[0],
                required_commands=(RequiredCommand("cargo"),),
            )
            search_path = str(bin_directory) + os.pathsep + os.environ.get("PATH", "")
            with patch.dict(os.environ, {"PATH": search_path}), patch(
                "cw.checks.verification.subprocess.Popen", side_effect=observe_popen,
            ):
                resolved = resolve_command_executable(
                    self.repo.root, "cargo", path=search_path,
                )
                result = VerificationExecutor().execute(self.repo.root, self.repo.workflow, phase)

        self.assertTrue(result.passed, result.errors)
        self.assertEqual(target, resolved)
        self.assertEqual("cargo", popen_calls[0][0][0][0])
        self.assertEqual(str(target), popen_calls[0][1]["executable"])


if __name__ == "__main__":
    unittest.main()
