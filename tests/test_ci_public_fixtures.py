import hashlib
import os
from pathlib import Path
import tempfile
import unittest

from scripts.ci_public_fixtures import ensure_fixture, verified


PAYLOAD = b"immutable fixture"
DIGEST = hashlib.sha256(PAYLOAD).hexdigest()


class FixtureTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / "fixture"

    def ensure(self, fetch):
        return ensure_fixture(self.root, self.path.name, "https://example.invalid", DIGEST, fetch)

    def test_correct_cached_bytes_skip_network(self):
        self.path.write_bytes(PAYLOAD)
        def fail(*args):
            self.fail("valid cache must not download")
        self.assertEqual(self.ensure(fail), "verified-cache-hit")

    def test_miss_and_corruption_are_refetched(self):
        def fetch(url, path):
            path.write_bytes(PAYLOAD)
        self.assertEqual(self.ensure(fetch), "verified-download")
        self.path.write_bytes(b"corrupt")
        self.assertEqual(self.ensure(fetch), "verified-download")
        self.assertTrue(verified(self.path, DIGEST))

    def test_corrupt_download_never_accepted(self):
        def fetch(url, path):
            path.write_bytes(b"corrupt")
        with self.assertRaises(ValueError):
            self.ensure(fetch)
        self.assertFalse(self.path.exists())
        self.assertEqual(list(self.root.iterdir()), [])

    @unittest.skipIf(os.name == "nt", "symlink permissions vary")
    def test_symlink_never_read_or_overwritten_through(self):
        outside = self.root / "outside"
        outside.write_bytes(b"original")
        self.path.symlink_to(outside)
        self.assertEqual(self.ensure(lambda url, p: p.write_bytes(PAYLOAD)), "verified-download")
        self.assertEqual(outside.read_bytes(), b"original")
        self.assertFalse(self.path.is_symlink())

    @unittest.skipIf(os.name == "nt", "symlink permissions vary")
    def test_symlink_root_rejected(self):
        target = self.root / "target"
        target.mkdir()
        link = self.root / "link"
        link.symlink_to(target, target_is_directory=True)
        with self.assertRaises(ValueError):
            ensure_fixture(link, "fixture", "https://example.invalid", DIGEST)


if __name__ == "__main__":
    unittest.main()
