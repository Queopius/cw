"""Offline independent-gate building blocks.

No network, secrets configuration, check publication, persistence or merge
authority. The policy and evidence inputs are test fixtures until a separately
controlled adapter authenticates them.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
from typing import Any
from uuid import UUID

from scripts import ci_quality_gate as gate

REPOSITORY_ID = 1332241344
MAX_WEBHOOK_BYTES = 256_000
POLICY_SCHEMA = "cw.ci-governance-preview.policy.v1"
TARGETS = frozenset({"dev", "staging", "release", "prod"})
ACTIONS = {
    "pull_request": frozenset({"opened", "reopened", "synchronize", "ready_for_review", "edited"}),
    "workflow_run": frozenset({"completed"}),
    "check_run": frozenset({"rerequested", "requested_action"}),
}


def exact(value: Any, keys: set[str]) -> bool:
    return type(value) is dict and set(value) == keys


def positive(value: Any) -> bool:
    return type(value) is int and value > 0


def digest(value: Any) -> bool:
    return type(value) is str and gate.DIGEST.fullmatch(value) is not None


def canonical_digest(value: Any) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                     allow_nan=False).encode("ascii")
    return hashlib.sha256(raw).hexdigest()


def closed_object(pairs: list[tuple[str, Any]]) -> dict:
    result: dict = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def reject_constant(_: str) -> None:
    raise ValueError("nonfinite JSON constant")


def webhook_signal(body: bytes, signature: str, delivery: str, event: str,
                   secret: bytes, installation_id: int) -> dict:
    """Validate a bounded delivery; it is a signal only, never job evidence.

    The caller must enforce TLS, independent secret storage, a durable
    deduplication transaction, bounded worker retries, and live API reads.
    """
    if (type(body) is not bytes or not 0 < len(body) <= MAX_WEBHOOK_BYTES
            or type(secret) is not bytes or not secret
            or not positive(installation_id)
            or type(signature) is not str
            or re.fullmatch(r"sha256=[0-9a-f]{64}", signature) is None):
        raise ValueError("invalid delivery envelope")
    expected = "sha256=" + hmac.new(secret, body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature, expected):
        raise ValueError("invalid delivery signature")
    try:
        if type(delivery) is not str or str(UUID(delivery)) != delivery:
            raise ValueError
        if type(event) is not str or (event not in ACTIONS and event != "push"):
            raise ValueError
        payload = json.loads(body.decode("utf-8"), object_pairs_hook=closed_object,
                             parse_constant=reject_constant)
        if (type(payload) is not dict or type(payload["repository"]["id"]) is not int
                or payload["repository"]["id"] != REPOSITORY_ID
                or type(payload["installation"]["id"]) is not int
                or payload["installation"]["id"] != installation_id):
            raise ValueError
        if event == "push":
            if payload.get("ref") not in {"refs/heads/" + target for target in TARGETS}:
                raise ValueError
            action = "base-change"
        else:
            action = payload["action"]
            if type(action) is not str or action not in ACTIONS[event]:
                raise ValueError
            item = payload[event]
            if type(item) is not dict:
                raise ValueError
            if event == "pull_request" and not positive(item["number"]):
                raise ValueError
            if event != "pull_request" and not positive(item["id"]):
                raise ValueError
    except (ValueError, KeyError, TypeError, UnicodeError, RecursionError):
        raise ValueError("invalid delivery scope") from None
    return {
        "delivery": delivery, "event": event, "action": action,
        "repository_id": REPOSITORY_ID, "installation_id": installation_id,
        "body_sha256": hashlib.sha256(body).hexdigest(), "signal_only": True,
    }


def delivery_disposition(signal: Any, prior: Any = None) -> str:
    """Compare a signal with an existing receipt; no durable store supplied.

    A real receiver must implement atomic lookup/insert and durable enqueue.
    """
    fields = {"delivery", "event", "action", "repository_id", "installation_id",
              "body_sha256", "signal_only"}
    if (not exact(signal, fields) or signal["signal_only"] is not True
            or not digest(signal["body_sha256"]) or signal["repository_id"] != REPOSITORY_ID
            or not positive(signal["installation_id"])):
        return "REJECT"
    if prior is None:
        return "NEW_SIGNAL"
    if not exact(prior, fields) or prior != signal:
        return "CONFLICT"
    return "DUPLICATE"


def policy_valid(policy: Any) -> bool:
    return (exact(policy, {"schema", "repository_id", "mode", "workflows"})
            and policy["schema"] == POLICY_SCHEMA
            and type(policy["repository_id"]) is int and policy["repository_id"] == REPOSITORY_ID
            and policy["mode"] == "full-shadow"
            and exact(policy["workflows"], set(gate.JOBS))
            and all(digest(v) for v in policy["workflows"].values()))


def preview(policy: Any, expected_policy_sha256: str, before: Any,
            after: Any, evidence: Any) -> dict:
    """Model the full-control decision using fixture snapshots and evidence.

    The expected policy digest must come from an external registry in a
    future adapter. Neither passed objects nor their matching hashes prove
    authenticity. This function can never emit or authorize a real check.
    """
    result = {
        "schema": "cw.ci-governance-preview.result.v1",
        "status": "BLOCKED", "fixture_only": True, "authorizes_check": False,
        "authorizes_merge": False, "authorizes_omission": False,
        "required_jobs": len(gate.EXPECTED), "issues": [],
    }

    def block(reason: str) -> dict:
        result["issues"].append(reason)
        return result

    if (not policy_valid(policy) or not digest(expected_policy_sha256)
            or canonical_digest(policy) != expected_policy_sha256):
        return block("unapproved-policy")
    def valid_snapshot(value: Any) -> bool:
        return (exact(value, {"repository_id", "pr", "identity"})
                and type(value["repository_id"]) is int and value["repository_id"] == REPOSITORY_ID
                and positive(value["pr"]) and gate._identity(value["identity"])
                and value["identity"]["policy_sha256"] == expected_policy_sha256)

    if not valid_snapshot(before) or not valid_snapshot(after):
        return block("invalid-snapshot")
    if before != after:
        return block("revision-drift")
    if (not exact(evidence, {"repository_id", "pr", "document"})
            or type(evidence["repository_id"]) is not int or evidence["repository_id"] != REPOSITORY_ID
            or not positive(evidence["pr"]) or evidence["pr"] != before["pr"]
            or type(evidence["document"]) is not dict
            or evidence["document"].get("identity") != before["identity"]):
        return block("evidence-context-mismatch")
    evidence = evidence["document"]
    # Use one existing closed-envelope evaluator; enforce the registry digest
    # and effective-attempt rule separately. Do not rely on evidence's own policy.
    observed = gate.evaluate(evidence)
    if observed["status"] != "COMPLETE_OBSERVATION":
        return block("incomplete-full-inventory")
    for workflow, record in evidence["runs"].items():
        if record["workflow_sha256"] != policy["workflows"][workflow]:
            return block("unapproved-workflow")
    for job in evidence["jobs"]:
        if job["attempt"] != evidence["runs"][job["workflow"]]["attempt"]:
            return block("unverified-carried-attempt")
    result["status"] = "COMPLETE_FIXTURE"
    result["observed_successes"] = observed["observed_successes"]
    result["decision_key_sha256"] = canonical_digest(before)
    return result
