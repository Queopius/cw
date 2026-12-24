"""Adversarial fixtures: complete is never authorization."""
from copy import deepcopy
import hashlib
import hmac
import json
import unittest

from scripts import ci_quality_gate as gate
from scripts.ci_governance_preview import (
    REPOSITORY_ID, POLICY_SCHEMA, MAX_WEBHOOK_BYTES, canonical_digest,
    preview, webhook_signal, delivery_disposition,
)

SECRET = b"fixture-secret-not-a-real-credential"
INSTALLATION = 42
DELIVERY = "ab123456-1234-1234-1234-123456789abc"


def fixture():
    policy = {"schema": POLICY_SCHEMA, "repository_id": REPOSITORY_ID,
              "mode": "full-shadow", "workflows": {gate.CI: "1"*64, gate.PLATFORM: "2"*64}}
    sha = canonical_digest(policy)
    identity = {"repository": gate.REPOSITORY, "event": "pull_request",
                "target": "dev", "base": "a"*40, "head": "b"*40, "merge": "c"*40,
                "tree": "d"*40, "policy_sha256": sha}
    before = {"repository_id": REPOSITORY_ID, "pr": 2, "identity": identity}
    runs = {w: {"id": i, "attempt": 2, "workflow_sha256": policy["workflows"][w]}
            for i, w in enumerate(sorted(gate.JOBS), 1)}
    jobs = [{"workflow": w, "name": n, "id": i + 10, "run_id": runs[w]["id"],
             "attempt": 2, "status": "completed", "conclusion": "success",
             "identity": deepcopy(identity), "workflow_sha256": runs[w]["workflow_sha256"]}
            for i, (w, n) in enumerate(sorted(gate.EXPECTED))]
    impact = {"schema": "cw.ci-impact.shadow.v1", "shadow_only": True,
              **{k: identity[k] for k in ("event", "target", "base", "head", "merge")},
              "recommendation": "editorial-candidate",
              "reason": "allowlisted-regular-modifications", "changed_count": 1}
    evidence = {"schema": gate.SCHEMA, "identity": deepcopy(identity),
                "impact": impact, "runs": runs, "jobs": jobs}
    return policy, sha, before, deepcopy(before), {
        "repository_id": REPOSITORY_ID, "pr": 2, "document": evidence,
    }


class DecisionTests(unittest.TestCase):
    def assert_blocked(self, args):
        result = preview(*args)
        self.assertEqual(result["status"], "BLOCKED")
        for field in ("authorizes_check", "authorizes_merge", "authorizes_omission"):
            self.assertIs(result[field], False)

    def test_complete_fixture_never_authorizes(self):
        result = preview(*fixture())
        self.assertEqual(result["status"], "COMPLETE_FIXTURE")
        self.assertEqual(result["observed_successes"], 14)
        self.assertTrue(result["fixture_only"])
        for field in ("authorizes_check", "authorizes_merge", "authorizes_omission"):
            self.assertIs(result[field], False)

    def test_editorial_still_requires_full_controls(self):
        args = fixture()
        args[-1]["document"]["jobs"] = [j for j in args[-1]["document"]["jobs"] if j["name"] == "Documentation"]
        self.assert_blocked(args)

    def test_policy_self_approval_rejected(self):
        args = fixture()
        args[0]["workflows"][gate.CI] = "3"*64
        self.assert_blocked(args)

    def test_missing_policy_digest(self):
        args = list(fixture())
        args[1] = None
        self.assert_blocked(args)

    def test_revision_and_target_drift(self):
        for field in ("base", "head", "merge", "tree", "target"):
            with self.subTest(field=field):
                args = fixture()
                args[3]["identity"][field] = "staging" if field == "target" else "e"*40
                self.assert_blocked(args)

    def test_shared_head_different_pr(self):
        args = fixture()
        args[3]["pr"] = 3
        self.assert_blocked(args)

    def test_evidence_from_different_pr(self):
        args = fixture()
        args[-1]["pr"] = 3
        self.assert_blocked(args)

    def test_wrong_repository(self):
        args = fixture()
        args[2]["repository_id"] = 123
        self.assert_blocked(args)

    def test_job_failure_skip_or_neutral(self):
        for conclusion in ("failure", "cancelled", "neutral", "skipped"):
            with self.subTest(conclusion=conclusion):
                args = fixture()
                args[-1]["document"]["jobs"][0]["conclusion"] = conclusion
                self.assert_blocked(args)

    def test_spoofed_workflow_digest(self):
        args = fixture()
        args[-1]["document"]["runs"][gate.CI]["workflow_sha256"] = "3"*64
        for job in args[-1]["document"]["jobs"]:
            if job["workflow"] == gate.CI:
                job["workflow_sha256"] = "3"*64
        self.assert_blocked(args)

    def test_carried_attempt_rejected(self):
        args = fixture()
        args[-1]["document"]["jobs"][0]["attempt"] = 1
        self.assert_blocked(args)

    def test_duplicate_job_and_missing_evidence(self):
        args = fixture()
        args[-1]["document"]["jobs"].append(deepcopy(args[-1]["document"]["jobs"][0]))
        self.assert_blocked(args)
        args = list(fixture())
        args[-1] = None
        self.assert_blocked(args)

    def test_decision_is_deterministic(self):
        args = fixture()
        self.assertEqual(preview(*args), preview(*deepcopy(args)))


class WebhookTests(unittest.TestCase):
    def body(self, **updates):
        payload = {"repository": {"id": REPOSITORY_ID}, "installation": {"id": INSTALLATION},
                   "action": "synchronize", "pull_request": {"number": 2}}
        payload.update(updates)
        return json.dumps(payload).encode("utf-8")

    def sign(self, body):
        return "sha256=" + hmac.new(SECRET, body, hashlib.sha256).hexdigest()

    def signal(self, body=None, signature=None, event="pull_request", delivery=DELIVERY):
        raw = self.body() if body is None else body
        return webhook_signal(raw, self.sign(raw) if signature is None else signature,
                              delivery, event, SECRET, INSTALLATION)

    def test_valid_signal_no_authorization(self):
        result = self.signal()
        self.assertIs(result["signal_only"], True)
        self.assertNotIn("authorizes_check", result)
        self.assertEqual(delivery_disposition(result), "NEW_SIGNAL")

    def test_invalid_signature_and_tamper(self):
        with self.assertRaises(ValueError):
            self.signal(signature="sha256=" + "0"*64)
        with self.assertRaises(ValueError):
            self.signal(body=self.body(action="opened"), signature=self.sign(self.body()))

    def test_scope_and_strict_ids(self):
        for data in ({"repository": {"id": 7}}, {"installation": {"id": 7}},
                     {"pull_request": {"number": True}}, {"action": "closed"}):
            with self.subTest(data=data), self.assertRaises(ValueError):
                self.signal(body=self.body(**data))

    def test_duplicate_or_conflicting_delivery(self):
        signal = self.signal()
        self.assertEqual(delivery_disposition(signal, deepcopy(signal)), "DUPLICATE")
        changed = self.signal(body=self.body(action="opened"))
        self.assertEqual(delivery_disposition(changed, signal), "CONFLICT")

    def test_bounded_and_duplicate_json_keys(self):
        for body in (b"x"*(MAX_WEBHOOK_BYTES + 1), b'{"a":1,"a":2}', b'{"x": NaN}'):
            with self.subTest(size=len(body)), self.assertRaises(ValueError):
                self.signal(body=body)

    def test_invalid_event_and_delivery(self):
        for args in ({"event": "release"}, {"delivery": "not-uuid"}):
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.signal(**args)

    def test_base_push_is_signal_only(self):
        body = self.body(ref="refs/heads/dev")
        self.assertEqual(self.signal(body=body, event="push")["action"], "base-change")
        with self.assertRaises(ValueError):
            self.signal(body=self.body(ref="refs/heads/another"), event="push")

    def test_completed_workflow_signal_identity(self):
        body = self.body(action="completed", workflow_run={"id": 8})
        self.assertEqual(self.signal(body=body, event="workflow_run")["event"], "workflow_run")
        with self.assertRaises(ValueError):
            self.signal(body=self.body(action="completed"), event="workflow_run")


if __name__ == "__main__":
    unittest.main()
