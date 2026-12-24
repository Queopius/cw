import copy
import unittest

from scripts.ci_github_snapshot import audit
from scripts.ci_quality_gate import JOBS


def fixture():
    pr = {"number": 140, "state": "open", "base": {"sha": "1"*40, "ref": "release",
          "repo": {"full_name": "Queopius/cw"}}, "head": {"sha": "2"*40}}
    pairs = {}
    for run_id, (path, names) in enumerate(JOBS.items(), 1):
        run = {"id": run_id, "path": path, "event": "pull_request", "repository": {"full_name": "Queopius/cw"},
               "head_sha": pr["head"]["sha"], "run_attempt": 2, "status": "completed",
               "conclusion": "success", "pull_requests": [copy.deepcopy(pr)]}
        records = [{"id": run_id*100 + i, "run_id": run_id, "name": name,
                    "status": "completed", "conclusion": "success"}
                   for i, name in enumerate(sorted(names))]
        pairs[path] = (run, {"total_count": len(records), "jobs": records})
    return pr, pairs


class SnapshotTests(unittest.TestCase):
    def test_complete_run_still_not_checkout_attestation(self):
        pr, pairs = fixture()
        r = audit(pr, pairs, 140)
        self.assertEqual(r["observed_successes"], 14)
        self.assertEqual(r["status"], "BLOCKED")
        self.assertFalse(r["authorizes_merge"])
        self.assertFalse(r["authorizes_reuse"])

    def test_missing_association_and_queue(self):
        pr, pairs = fixture()
        run, jobs = next(iter(pairs.values()))
        run["pull_requests"] = []
        jobs["jobs"][0]["status"] = "queued"
        r = audit(pr, pairs, 140)
        self.assertEqual(r["observed_successes"], 13)
        self.assertTrue(any("missing-exact-pr-association" in x for x in r["issues"]))

    def test_wrong_head_or_incomplete_listing(self):
        pr, pairs = fixture()
        run, jobs = next(iter(pairs.values()))
        run["head_sha"] = "3"*40
        self.assertLess(audit(pr, pairs, 140)["observed_successes"], 14)
        pr, pairs = fixture()
        run, jobs = next(iter(pairs.values()))
        jobs["total_count"] += 1
        self.assertLess(audit(pr, pairs, 140)["observed_successes"], 14)

    def test_push_cannot_substitute_pr(self):
        pr, pairs = fixture()
        run, _ = next(iter(pairs.values()))
        run["event"] = "push"
        self.assertLess(audit(pr, pairs, 140)["observed_successes"], 14)


if __name__ == "__main__":
    unittest.main()
