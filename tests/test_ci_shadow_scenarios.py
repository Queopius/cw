"""Synthetic Git merge scenarios: policy observations, never real PR evidence."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml

from scripts.ci_change_impact import evaluate

DOCS = (
    "docs/getting-started.md",
    "docs/start-here/index.md",
    "docs/using-cw/index.md",
    "docs/troubleshooting.md",
)
EDITORIAL_CASES = (
    (DOCS[0],), (DOCS[1],), (DOCS[2],), (DOCS[3],),
    (DOCS[0], DOCS[1]), (DOCS[0], DOCS[2]),
    (DOCS[0], DOCS[3]), (DOCS[1], DOCS[2]),
    (DOCS[2], DOCS[3]), DOCS,
)
MATERIAL_CASES = (
    ("cw/core/workflow.py",),
    ("install.sh",),
    ("pyproject.toml",),
    ("docs/security.md",),
    ("AGENTS.md",),
    (".github/workflows/ci.yml",),
    ("README.md",),
    ("docs/requirements.txt",),
    (DOCS[0], "cw/core/workflow.py"),
    (DOCS[1], "docs/unknown.md"),
)


def fixture(paths):
    """Build a real two-parent merge in a disposable local repository."""
    with tempfile.TemporaryDirectory() as tmp:
        old = Path.cwd()
        try:
            os.chdir(tmp)

            def git(*args):
                return subprocess.check_output(
                    ["git", *args], stderr=subprocess.PIPE, timeout=30
                ).decode().strip()

            def write(path, content):
                target = Path(path)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")

            def commit():
                git("add", "-A")
                git("commit", "-qm", "synthetic fixture")
                return git("rev-parse", "HEAD")

            git("init", "-q", "-b", "base")
            git("config", "user.name", "CI fixture")
            git("config", "user.email", "fixture@example.invalid")
            git("config", "commit.gpgsign", "false")
            for path in set(DOCS) | set(paths):
                write(path, "initial\n")
            commit()
            git("checkout", "-qb", "feature")
            for path in paths:
                write(path, "modified\n")
            head = commit()
            git("checkout", "-q", "base")
            write("base-only.txt", "unrelated base change\n")
            base = commit()
            git("merge", "--no-ff", "-qm", "fixture merge", head)
            merge = git("rev-parse", "HEAD")
            return evaluate("pull_request", "dev", base, head, merge)
        finally:
            os.chdir(old)


class ShadowScenarioTests(unittest.TestCase):
    def test_ten_editorial_candidates(self):
        for paths in EDITORIAL_CASES:
            with self.subTest(paths=paths):
                result = fixture(paths)
                self.assertEqual(result["recommendation"], "editorial-candidate")
                self.assertEqual(result["changed_count"], len(paths))
                self.assertIs(result["shadow_only"], True)

    def test_ten_material_or_mixed_changes(self):
        for paths in MATERIAL_CASES:
            with self.subTest(paths=paths):
                result = fixture(paths)
                self.assertEqual(result["recommendation"], "full")
                self.assertEqual(result["changed_count"], len(paths))
                self.assertIs(result["shadow_only"], True)

    def test_experimental_workflow_is_branch_scoped_read_only(self):
        root = Path(__file__).resolve().parents[1]
        path = root / ".github/workflows/adaptive-shadow-pilot.yml"
        pilot = yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
        self.assertEqual(pilot["on"], {"push": {"branches": ["feat/adaptive-ci-cd"]}})
        self.assertEqual(pilot["permissions"], {"contents": "read"})
        self.assertEqual(set(pilot["jobs"]), {"shadow-fixtures"})
        job = pilot["jobs"]["shadow-fixtures"]
        self.assertNotIn("permissions", job)
        self.assertNotIn("environment", job)
        self.assertEqual(job["runs-on"], "ubuntu-24.04")
        self.assertEqual(job["steps"][0]["with"], {"persist-credentials": "false"})
        self.assertNotIn("secrets.", path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
