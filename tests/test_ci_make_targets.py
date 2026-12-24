"""Regression coverage for separating static documentation validation."""
from collections import Counter
import os
from pathlib import Path
import shutil
import subprocess
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[1]
STATIC = {
    "python3 scripts/check_doc_links.py",
    "python3 scripts/check_docs_policy.py",
    "python3 scripts/check_docs_navigation.py",
}
CONTRACT = {
    "python3 scripts/check_cli_docs.py",
    "python3 scripts/check_error_docs.py",
    "python3 scripts/check_public_version.py",
}
RUNTIME = {
    "python3 -m compileall -q cw tests",
    "python3 -m unittest discover -s tests",
    "python3 scripts/validate_hero_demo.py",
    "python3 scripts/validate_plugin_candidate.py",
    "python3 scripts/validate_plugin_production_readiness.py",
    "python3 scripts/validate_remote_candidate.py",
    "python3 scripts/validate_staging_bootstrap.py",
    "python3 scripts/validate_production_deployment.py",
    "python3 scripts/build_plugin_candidate.py --check",
}
STRICT = "python3 -m mkdocs build --strict"


@unittest.skipUnless(os.name != "nt" and shutil.which("make"),
                     "POSIX make required to inspect CI targets")
class TargetTests(unittest.TestCase):
    def commands(self, target):
        output = subprocess.check_output(
            ["make", "--no-print-directory", "-n", target], cwd=ROOT, text=True, timeout=30
        )
        return Counter(line.strip() for line in output.splitlines()
                       if line.strip().startswith("python3 "))

    def test_full_check_preserves_original_controls(self):
        self.assertEqual(self.commands("check"), Counter(RUNTIME | CONTRACT | STATIC))

    def test_dev_runtime_only_omits_static_docs_controls(self):
        self.assertEqual(self.commands("ci-runtime-check"), Counter(RUNTIME | CONTRACT))

    def test_documentation_gate_has_all_docs_controls(self):
        self.assertEqual(self.commands("docs-check"), Counter(CONTRACT | STATIC | {STRICT}))

    def test_static_controls_executed_once_across_dev_matrix(self):
        total = self.commands("docs-check")
        for _ in range(5):
            total.update(self.commands("ci-runtime-check"))
        for command in STATIC:
            self.assertEqual(total[command], 1)
        for command in RUNTIME:
            self.assertEqual(total[command], 5)
        for command in CONTRACT:
            self.assertEqual(total[command], 6)


class WorkflowTests(unittest.TestCase):
    def test_dev_only_and_full_fallback(self):
        workflow = yaml.load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"),
                             Loader=yaml.BaseLoader)
        jobs = workflow["jobs"]
        self.assertEqual(set(jobs), {"test", "package", "mcp", "remote", "plugin", "docs"})
        steps = jobs["test"]["steps"]
        by_command = {step.get("run"): step for step in steps}
        self.assertEqual(by_command["make ci-runtime-check"]["if"],
                         "github.event_name == 'pull_request' && github.base_ref == 'dev'")
        self.assertEqual(by_command["make check"]["if"],
                         "github.event_name != 'pull_request' || github.base_ref != 'dev'")
        self.assertEqual(jobs["test"]["strategy"]["matrix"]["python-version"],
                         ["3.10", "3.11", "3.12", "3.13", "3.14"])
        documentation = [step.get("run") for step in jobs["docs"]["steps"]]
        self.assertIn("make docs-check", documentation)
        self.assertIn("make demo-check", documentation)


if __name__ == "__main__":
    unittest.main()
