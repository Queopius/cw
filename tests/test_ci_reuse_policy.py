import copy
import unittest

from scripts.ci_quality_gate import PLATFORM
from scripts.ci_reuse_policy import DIGESTS, compare


def context():
    value = {"repository": "Queopius/cw", "workflow": PLATFORM, "job": "macOS arm64",
             "event": "pull_request", "target": "staging",
             "base": "1"*40, "head": "2"*40, "merge": "3"*40, "tree": "4"*40}
    value.update({k: "a"*64 for k in DIGESTS})
    return value


class ReuseTests(unittest.TestCase):
    def source(self):
        return {"context": context(), "status": "completed", "conclusion": "success"}

    def test_exact_context_is_only_advisory(self):
        result = compare(self.source(), context())
        self.assertTrue(result["compatible_candidate"])
        self.assertFalse(result["authorizes_reuse"])
        self.assertFalse(result["authorizes_omission"])

    def test_identical_tree_but_different_promotion_not_compatible(self):
        target = context()
        target["target"] = "release"
        target["head"] = "f"*40
        result = compare(self.source(), target)
        self.assertEqual(result["mismatches"], ["head", "target"])
        self.assertFalse(result["compatible_candidate"])

    def test_each_digest_and_revision_required(self):
        for key in (*DIGESTS, "base", "merge", "tree"):
            with self.subTest(key=key):
                target = context()
                target[key] = "f"*len(target[key])
                self.assertFalse(compare(self.source(), target)["compatible_candidate"])

    def test_unknown_wrong_job_and_failed(self):
        for mutation in ({"job": "Linux x86_64"}, {"event": "push"}, {"repository": "fork/cw"}):
            target = context()
            target.update(mutation)
            self.assertFalse(compare(self.source(), target)["compatible_candidate"])
        source = self.source()
        source["conclusion"] = "cancelled"
        self.assertFalse(compare(source, context())["compatible_candidate"])

    def test_malformed_context(self):
        for target in (None, {}, [], "unknown"):
            self.assertFalse(compare(self.source(), target)["compatible_candidate"])
        target = copy.deepcopy(context())
        del target["environment_sha256"]
        self.assertFalse(compare(self.source(), target)["compatible_candidate"])


if __name__ == "__main__":
    unittest.main()
