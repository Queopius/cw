import copy
import tempfile
import unittest

import yaml
from pathlib import Path

from scripts.ci_quality_gate import CI, PLATFORM, EXPECTED, SCHEMA, evaluate, read_evidence


def fixture(target="dev"):
    identity = {
        "repository": "Queopius/cw", "event": "pull_request", "target": target,
        "base": "1"*40, "head": "2"*40, "merge": "3"*40, "tree": "4"*40,
        "policy_sha256": "a"*64,
    }
    runs = {CI: {"id": 101, "attempt": 1, "workflow_sha256": "b"*64},
            PLATFORM: {"id": 102, "attempt": 2, "workflow_sha256": "c"*64}}
    jobs = []
    for i, (workflow, name) in enumerate(sorted(EXPECTED), 1):
        run = runs[workflow]
        jobs.append({"workflow": workflow, "name": name, "id": i,
                     "run_id": run["id"], "attempt": 1, "status": "completed",
                     "conclusion": "success", "identity": copy.deepcopy(identity),
                     "workflow_sha256": run["workflow_sha256"]})
    impact = {k: identity[k] for k in ("event", "target", "base", "head", "merge")}
    impact.update(schema="cw.ci-impact.shadow.v1", shadow_only=True,
                  recommendation="editorial-candidate",
                  reason="allowlisted-regular-modifications", changed_count=1)
    return {"schema": SCHEMA, "identity": identity, "impact": impact, "runs": runs, "jobs": jobs}


class QualityGateTests(unittest.TestCase):
    def assert_blocked(self, document):
        r = evaluate(document)
        self.assertEqual(r["status"], "BLOCKED")
        self.assertFalse(r["authorizes_merge"])
        self.assertFalse(r["authorizes_omission"])
        return r

    def test_expected_inventory_matches_workflows(self):
        root = Path(__file__).resolve().parents[1]
        ci = yaml.load((root / CI).read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
        platform = yaml.load((root / PLATFORM).read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
        actual = set()
        for key, job in ci["jobs"].items():
            if key == "test":
                for version in job["strategy"]["matrix"]["python-version"]:
                    actual.add((CI, job["name"].replace("${{ matrix.python-version }}", version)))
            else:
                actual.add((CI, job["name"]))
        for row in platform["jobs"]["platform"]["strategy"]["matrix"]["include"]:
            actual.add((PLATFORM, row["name"]))
        self.assertEqual(actual, EXPECTED)

    def test_exact_complete_observation_never_grants_gate(self):
        r = evaluate(fixture())
        self.assertEqual(r["status"], "COMPLETE_OBSERVATION")
        self.assertEqual(r["observed_successes"], 14)
        self.assertFalse(r["authorizes_merge"])
        self.assertFalse(r["authorizes_omission"])
        self.assertEqual(r["recommendation"], "editorial-candidate")
        self.assertEqual(len(r["hypothetical_omissions"]), 13)
        self.assertEqual(r["required_jobs"], 14)
        self.assertFalse(any(x["name"] == "Documentation" for x in r["hypothetical_omissions"]))

    def test_editorial_missing_platform_is_still_blocked(self):
        d = fixture()
        d["jobs"] = [j for j in d["jobs"] if j["workflow"] == CI]
        self.assertEqual(self.assert_blocked(d)["observed_successes"], 10)

    def test_every_non_success_is_blocked(self):
        for conclusion in ("skipped", "neutral", "failure", "cancelled", "timed_out",
                           "action_required", None):
            with self.subTest(conclusion=conclusion):
                d = fixture()
                d["jobs"][0]["conclusion"] = conclusion
                self.assert_blocked(d)

    def test_queued_is_blocked_even_if_conclusion_success(self):
        d = fixture()
        d["jobs"][0]["status"] = "queued"
        self.assert_blocked(d)

    def test_duplicate_job_and_id(self):
        d = fixture()
        d["jobs"].append(copy.deepcopy(d["jobs"][0]))
        self.assert_blocked(d)
        d = fixture()
        d["jobs"][1]["id"] = d["jobs"][0]["id"]
        self.assert_blocked(d)

    def test_unexpected_job(self):
        d = fixture()
        d["jobs"][0]["name"] = "Other"
        self.assert_blocked(d)

    def test_stale_identity(self):
        for key in ("base", "head", "merge", "tree", "policy_sha256"):
            d = fixture()
            d["jobs"][0]["identity"][key] = "f"*len(d["identity"][key])
            self.assert_blocked(d)

    def test_wrong_workflow_digest_id_attempt(self):
        for key, value in (("workflow_sha256", "d"*64), ("run_id", 999), ("attempt", 99)):
            d = fixture()
            d["jobs"][0][key] = value
            self.assert_blocked(d)

    def test_repeated_run_id(self):
        d = fixture()
        d["runs"][PLATFORM]["id"] = d["runs"][CI]["id"]
        self.assert_blocked(d)

    def test_older_observation_keeps_no_authorization(self):
        d = fixture()
        r = evaluate(d)
        self.assertEqual(r["status"], "COMPLETE_OBSERVATION")
        self.assertFalse(r["authorizes_omission"])

    def test_promotions_recommend_full(self):
        for target in ("staging", "release", "prod"):
            self.assertEqual(evaluate(fixture(target))["recommendation"], "full")

    def test_unbound_impact_falls_back_to_full(self):
        d = fixture()
        d["impact"]["merge"] = "f"*40
        self.assertEqual(evaluate(d)["recommendation"], "full")

    def test_invalid_envelope_and_types(self):
        for d in (None, {}, [], "invalid", {"schema": SCHEMA}):
            self.assert_blocked(d)
        d = fixture()
        d["jobs"][0]["id"] = True
        self.assert_blocked(d)
        d = fixture()
        d["identity"]["repository"] = "fork/cw"
        self.assert_blocked(d)

    def test_duplicate_json_and_size_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "evidence.json"
            p.write_text('{"a":1,"a":2}')
            with self.assertRaises(ValueError):
                read_evidence(p)
            p.write_bytes(b" "*256001)
            with self.assertRaises(ValueError):
                read_evidence(p)


if __name__ == "__main__":
    unittest.main()
