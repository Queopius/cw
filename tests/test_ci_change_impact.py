import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from scripts.ci_change_impact import Change, evaluate, parse_diff, recommend

DOC = b"docs/getting-started.md"


def changed(path=DOC, status=b"M", modes=(b"100644", b"100644")):
    return Change(*modes, status, path)


class ClassifierTests(unittest.TestCase):
    def test_editorial(self):
        self.assertEqual(recommend([changed()]), "editorial-candidate")

    def test_unknown_and_sensitive(self):
        for path in (b"README.md", b"VERSION", b"AGENTS.md", b"docs/governance.md",
                     b"docs/cli-reference.md", b"docs/requirements.txt", b"docs/other.md",
                     b".github/workflows/ci.yml", b"cw/core/workflow.py", DOC+b"\nother"):
            with self.subTest(path=path):
                self.assertEqual(recommend([changed(path)]), "full")

    def test_mixed(self):
        self.assertEqual(recommend([changed(), changed(b"cw/a.py")]), "full")

    def test_empty(self):
        self.assertEqual(recommend([]), "full")

    def test_modes(self):
        for mode in (b"100755", b"120000", b"160000"):
            self.assertEqual(recommend([changed(modes=(b"100644", mode))]), "full")

    def test_add_delete_type(self):
        for status in (b"A", b"D", b"T"):
            self.assertEqual(recommend([changed(status=status)]), "full")

    def test_malformed(self):
        for raw in (b"bad", b"bad\0path\0", b"bad\0"):
            with self.assertRaises(ValueError):
                parse_diff(raw)


class GitTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        old = Path.cwd()
        os.chdir(temporary.name)
        self.addCleanup(os.chdir, old)
        self.git("init", "-q", "-b", "base")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        Path("docs").mkdir()
        Path(os.fsdecode(DOC)).write_text("initial")
        self.initial = self.commit()
        self.git("checkout", "-qb", "feature")

    def git(self, *args):
        return subprocess.check_output(["git", *args], stderr=subprocess.PIPE).decode().strip()

    def commit(self):
        self.git("add", "-A")
        self.git("commit", "-qm", "fixture")
        return self.git("rev-parse", "HEAD")

    def merge(self):
        head = self.commit()
        self.git("checkout", "-q", "base")
        Path("unrelated").write_text("base update")
        base = self.commit()
        self.git("merge", "--no-ff", "-qm", "merge fixture", head)
        return base, head, self.git("rev-parse", "HEAD")

    def test_exact_merge(self):
        Path(os.fsdecode(DOC)).write_text("editorial")
        base, head, merge = self.merge()
        r = evaluate("pull_request", "dev", base, head, merge)
        self.assertEqual(r["recommendation"], "editorial-candidate")
        self.assertTrue(r["shadow_only"])
        self.assertEqual(r["changed_count"], 1)

    def test_wrong_base_or_head(self):
        Path(os.fsdecode(DOC)).write_text("editorial")
        base, head, merge = self.merge()
        for args in ((self.initial, head, merge), (base, self.initial, merge),
                     (base, head, head), (base, head, "HEAD")):
            self.assertEqual(evaluate("pull_request", "dev", *args)["recommendation"], "full")

    def test_rename(self):
        Path(os.fsdecode(DOC)).rename("docs/troubleshooting.md")
        self.assertEqual(evaluate("pull_request", "dev", *self.merge())["recommendation"], "full")

    def test_mixed(self):
        Path(os.fsdecode(DOC)).write_text("editorial")
        Path("code.py").write_text("changed")
        self.assertEqual(evaluate("pull_request", "dev", *self.merge())["recommendation"], "full")

    @unittest.skipIf(os.name == "nt", "symlink permissions vary on Windows")
    def test_symlink(self):
        p = Path(os.fsdecode(DOC))
        p.unlink()
        p.symlink_to("../secret")
        self.assertEqual(evaluate("pull_request", "dev", *self.merge())["recommendation"], "full")

    def test_promotions_and_push(self):
        Path(os.fsdecode(DOC)).write_text("editorial")
        args = self.merge()
        for target in ("staging", "release", "prod"):
            self.assertEqual(evaluate("pull_request", target, *args)["recommendation"], "full")
        self.assertEqual(evaluate("push", "dev", *args)["recommendation"], "full")


if __name__ == "__main__":
    unittest.main()
