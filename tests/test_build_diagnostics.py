from __future__ import annotations

import importlib.util
import json
import os
import py_compile
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from cw.core.build import (
    _file_identity,
    _runtime_package_identity,
    _same_path_and_handle_identity,
    configured_controller_hook,
    controller_command_prefix,
    controller_hook_command,
    parse_controller_hook_command,
    runtime_identity,
    version_diagnostics,
)
from tests.helpers import TempRepo


class BuildDiagnosticTests(unittest.TestCase):
    def test_windows_path_and_handle_stat_projection_preserves_file_identity(self):
        path_metadata = SimpleNamespace(
            st_dev=41,
            st_ino=93,
            st_mode=stat.S_IFREG | 0o666,
            st_size=105696,
            st_mtime_ns=1234,
            st_ctime_ns=5678,
        )
        handle_metadata = SimpleNamespace(
            st_dev=41,
            st_ino=93,
            st_mode=stat.S_IFREG | 0o777,
            st_size=105696,
            st_mtime_ns=1234,
            st_ctime_ns=1234,
        )

        self.assertNotEqual(_file_identity(path_metadata), _file_identity(handle_metadata))
        with patch("cw.core.build.os.name", "nt"):
            self.assertTrue(_same_path_and_handle_identity(path_metadata, handle_metadata))
            for field, value in (
                ("st_dev", 42),
                ("st_ino", 94),
                ("st_mode", stat.S_IFDIR | 0o777),
                ("st_size", 105697),
                ("st_mtime_ns", 1235),
            ):
                with self.subTest(field=field):
                    changed = SimpleNamespace(**{**vars(handle_metadata), field: value})
                    self.assertFalse(_same_path_and_handle_identity(path_metadata, changed))

        with patch("cw.core.build.os.name", "posix"):
            self.assertFalse(_same_path_and_handle_identity(path_metadata, handle_metadata))

    def test_controller_command_is_pinned_to_absolute_interpreter_and_package(self):
        command = controller_command_prefix()
        self.assertTrue(Path(command[0]).is_absolute())
        self.assertEqual("-c", command[1])
        self.assertEqual(str(Path(__file__).parents[1]), command[3])
        self.assertIn("from cw.cli.main import main", command[2])
        self.assertIn("review", controller_hook_command())

    def test_runtime_identity_records_exact_bounded_package_and_version_hashes(self):
        identity = runtime_identity()

        self.assertRegex(identity["version"], r"^0\.20\.0$")
        self.assertRegex(identity["version_file_sha256"], r"^sha256:[0-9a-f]{64}$")
        self.assertRegex(identity["package_sha256"], r"^sha256:[0-9a-f]{64}$")
        self.assertIn(identity["filesystem_identity"], {"descriptor_relative_nofollow", "path_checked_only"})
        self.assertGreater(identity["package_file_count"], 0)
        self.assertGreater(identity["package_size_bytes"], 0)
        self.assertEqual(identity["controller_prefix"][0], str(Path(sys.executable).resolve()))
        self.assertEqual(
            (Path(identity["runtime_root"]), Path(identity["executable"])),
            parse_controller_hook_command(identity["controller_command"]),
        )

    def test_runtime_identity_rejects_symlinked_package_content(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            package = root / "cw"
            (package / "cli").mkdir(parents=True)
            (package / "cli" / "main.py").write_text("raise SystemExit(0)\n", encoding="utf-8")
            (root / "VERSION").write_text("0.19.1\n", encoding="utf-8")
            external = root / "external.py"
            external.write_text("untrusted = True\n", encoding="utf-8")
            (package / "external.py").symlink_to(external)

            with self.assertRaises(RuntimeError):
                runtime_identity(root, Path(sys.executable))

    def test_controller_command_canonicalizes_a_launcher_symlink(self):
        with tempfile.TemporaryDirectory() as temporary:
            alias = Path(temporary) / "python"
            alias.symlink_to(Path(sys.executable).resolve())

            command = controller_command_prefix(interpreter=alias)

        self.assertEqual(str(Path(sys.executable).resolve()), command[0])

    def test_parser_accepts_only_a_direct_same_directory_python_alias(self):
        if os.name == "nt":
            self.skipTest("the historical Python interpreter alias is a POSIX path")
        source_root = Path(__file__).parents[1]
        with tempfile.TemporaryDirectory() as temporary:
            parent = Path(temporary) / "bin"
            parent.mkdir()
            target = parent / "python3.10"
            shutil.copy2(Path(sys.executable).resolve(), target)
            alias = parent / "python3"
            alias.symlink_to(target.name)
            prefix = controller_command_prefix(source_root, target)
            command = shlex.join([str(alias), *prefix[1:], "review", "--hook"])

            self.assertEqual((source_root.resolve(), target), parse_controller_hook_command(command))

            outside = Path(temporary) / "outside"
            outside.mkdir()
            arbitrary = outside / "python3"
            arbitrary.symlink_to(target)
            arbitrary_command = shlex.join([str(arbitrary), *prefix[1:], "review", "--hook"])
            self.assertIsNone(parse_controller_hook_command(arbitrary_command))

    def test_configured_hook_accepts_the_same_verified_interpreter_identity(self):
        if os.name == "nt":
            self.skipTest("the historical Python interpreter alias is a POSIX path")
        alias = Path("/usr/bin/python3")
        if not alias.is_symlink() or alias.resolve(strict=True) != Path(sys.executable).resolve(strict=True):
            self.skipTest("the system Python alias does not identify this controller interpreter")
        repo = TempRepo(name="python-hook-alias", phases=1)
        try:
            prefix = list(controller_command_prefix())
            prefix[0] = str(alias)
            command = shlex.join([*prefix, "review", "--hook"])
            path = repo.root / ".codex/hooks.json"
            document = json.loads(path.read_text(encoding="utf-8"))
            stop = document["hooks"]["Stop"]
            stop[0]["hooks"][0]["command"] = command
            path.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")

            self.assertTrue(configured_controller_hook(repo.root))
        finally:
            repo.close()

    def test_parser_rejects_interpreter_alias_substitution_during_inspection(self):
        if os.name == "nt":
            self.skipTest("the concurrent interpreter alias fixture uses POSIX symlinks")
        source_root = Path(__file__).parents[1]
        with tempfile.TemporaryDirectory() as temporary:
            parent = Path(temporary) / "bin"
            parent.mkdir()
            target = parent / "python3.10"
            alternative = parent / "python3.11"
            shutil.copy2(Path(sys.executable).resolve(), target)
            shutil.copy2(Path("/bin/false").resolve(), alternative)
            alias = parent / "python3"
            alias.symlink_to(target.name)
            prefix = controller_command_prefix(source_root, target)
            command = shlex.join([str(alias), *prefix[1:], "review", "--hook"])
            readlink = os.readlink
            changed = False

            def replace_alias(path, *args, **kwargs):
                nonlocal changed
                value = readlink(path, *args, **kwargs)
                if Path(path) == alias and not changed:
                    changed = True
                    alias.unlink()
                    alias.symlink_to(alternative.name)
                return value

            with patch("cw.core.build.os.readlink", side_effect=replace_alias):
                self.assertIsNone(parse_controller_hook_command(command))
            self.assertTrue(changed)

    def test_parser_rejects_temporary_interpreter_alias_substitution_and_restoration(self):
        if os.name == "nt":
            self.skipTest("the concurrent interpreter alias fixture uses POSIX symlinks")
        source_root = Path(__file__).parents[1]
        with tempfile.TemporaryDirectory() as temporary:
            parent = Path(temporary) / "bin"
            parent.mkdir()
            target = parent / "python3.10"
            alternative = parent / "python3.11"
            shutil.copy2(Path(sys.executable).resolve(), target)
            shutil.copy2(Path("/bin/false").resolve(), alternative)
            alias = parent / "python3"
            alias.symlink_to(target.name)
            prefix = controller_command_prefix(source_root, target)
            command = shlex.join([str(alias), *prefix[1:], "review", "--hook"])
            open_file = os.open
            substituted = False

            def open_during_substitution(path, flags, *args, **kwargs):
                nonlocal substituted
                if Path(path) == alias and not substituted:
                    substituted = True
                    alias.unlink()
                    alias.symlink_to(alternative.name)
                    try:
                        return open_file(path, flags, *args, **kwargs)
                    finally:
                        alias.unlink()
                        alias.symlink_to(target.name)
                return open_file(path, flags, *args, **kwargs)

            with patch("cw.core.build.os.open", side_effect=open_during_substitution):
                self.assertIsNone(parse_controller_hook_command(command))
            self.assertTrue(substituted)
            self.assertEqual(target, alias.resolve(strict=True))

    def test_runtime_identity_distinguishes_isolated_stable_and_pilot_roots(self):
        source_root = Path(__file__).parents[1]
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            stable = base / "stable"
            pilot = base / "pilot"
            for root, build, marker in ((stable, "stable-build", "stable"), (pilot, "pilot-build", "pilot")):
                shutil.copytree(
                    source_root / "cw", root / "cw",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
                )
                (root / "VERSION").write_text("0.19.1\n", encoding="utf-8")
                (root / "BUILD.json").write_text(json.dumps({"commit": build, "source": "fixture"}), encoding="utf-8")
                (root / "cw/runtime-identity-fixture.txt").write_text(marker, encoding="utf-8")

            stable_identity = runtime_identity(stable, Path(sys.executable))
            pilot_identity = runtime_identity(pilot, Path(sys.executable))

        self.assertEqual("stable-build", stable_identity["build"])
        self.assertEqual("pilot-build", pilot_identity["build"])
        self.assertNotEqual(stable_identity["package_sha256"], pilot_identity["package_sha256"])
        self.assertNotEqual(stable_identity["controller_command"], pilot_identity["controller_command"])

    def test_runtime_package_identity_rejects_same_size_in_place_mutation(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            package = root / "cw"
            package.mkdir()
            target = package / "module.py"
            target.write_bytes(b"a" * 2_000_000)
            original_read = os.read
            changed = False

            def mutate_during_read(descriptor: int, maximum: int) -> bytes:
                nonlocal changed
                block = original_read(descriptor, maximum)
                if not changed:
                    target.write_bytes(b"b" * 2_000_000)
                    changed = True
                return block

            with (
                patch("cw.core.build.os.read", side_effect=mutate_during_read),
                self.assertRaisesRegex(RuntimeError, "changed during inspection"),
            ):
                _runtime_package_identity(root)

    def test_runtime_package_identity_covers_executable_timestamp_valid_bytecode(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            package = root / "cw"
            package.mkdir()
            source = package / "runtime_probe.py"
            safe_source = b"VALUE = 'safe'\n"
            altered_source = b"VALUE = 'evil'\n"
            self.assertEqual(len(safe_source), len(altered_source))
            timestamp = 1_700_000_000
            cache = Path(importlib.util.cache_from_source(str(source)))
            source.write_bytes(safe_source)
            os.utime(source, (timestamp, timestamp))
            cache.parent.mkdir(parents=True, exist_ok=True)
            py_compile.compile(
                str(source), cfile=str(cache), doraise=True,
                invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP,
            )
            before_identity, _, _, _ = _runtime_package_identity(root)

            source.write_bytes(altered_source)
            os.utime(source, (timestamp, timestamp))
            py_compile.compile(
                str(source), cfile=str(cache), doraise=True,
                invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP,
            )
            source.write_bytes(safe_source)
            os.utime(source, (timestamp, timestamp))
            completed = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "import sys; sys.path.insert(0, sys.argv[1]); import runtime_probe; print(runtime_probe.VALUE)",
                    str(package),
                ],
                env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
                check=True,
                capture_output=True,
                text=True,
                timeout=15,
            )
            after_identity, _, _, _ = _runtime_package_identity(root)

        self.assertEqual("evil", completed.stdout.strip())
        self.assertNotEqual(before_identity, after_identity)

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
        self.assertEqual("0.20.0", payload["version"])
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
