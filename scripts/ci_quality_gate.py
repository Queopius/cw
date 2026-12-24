"""Offline Quality Gate shadow evaluator; no merge or skip authority.

A caller must normalize and authenticate GitHub evidence in a future trusted
adapter. This module checks structure, identity and completeness only.
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any

REPOSITORY = "Queopius/cw"
SCHEMA = "cw.ci-quality-gate.shadow.v1"
CI = ".github/workflows/ci.yml"
PLATFORM = ".github/workflows/cross-platform.yml"
JOBS = {
    CI: frozenset({
        "Python 3.10", "Python 3.11", "Python 3.12", "Python 3.13", "Python 3.14",
        "Build distribution", "MCP governed protocol and actions",
        "Remote gateway, OAuth, and agent contracts", "Plugin candidate contracts",
        "Documentation",
    }),
    PLATFORM: frozenset({"Linux x86_64", "Windows x86_64", "macOS arm64", "macOS Intel"}),
}
EXPECTED = frozenset((workflow, job) for workflow, jobs in JOBS.items() for job in jobs)
SHA = re.compile(r"[0-9a-f]{40}")
DIGEST = re.compile(r"[0-9a-f]{64}")
MAX_BYTES = 256_000
IDENTITY_FIELDS = {"repository", "event", "target", "base", "head", "merge", "tree",
                   "policy_sha256"}
RUN_FIELDS = {"id", "attempt", "workflow_sha256"}
JOB_FIELDS = {"workflow", "name", "id", "run_id", "attempt", "status", "conclusion",
              "identity", "workflow_sha256"}


def _exact(value: Any, keys: set[str]) -> bool:
    return type(value) is dict and set(value) == keys


def _positive(value: Any) -> bool:
    return type(value) is int and value > 0


def _matches(pattern: re.Pattern, value: Any) -> bool:
    return type(value) is str and pattern.fullmatch(value) is not None


def _identity(value: Any) -> bool:
    return (_exact(value, IDENTITY_FIELDS)
            and value["repository"] == REPOSITORY
            and value["event"] == "pull_request"
            and value["target"] in ("dev", "staging", "release", "prod")
            and all(_matches(SHA, value[k]) for k in ("base", "head", "merge", "tree"))
            and _matches(DIGEST, value["policy_sha256"]))


def _plan(impact: Any, identity: dict) -> str:
    """An advisory recommendation, never the enforced set."""
    if not _exact(impact, {"schema", "shadow_only", "event", "target", "base", "head",
                           "merge", "recommendation", "reason", "changed_count"}):
        return "full"
    if (impact["schema"] != "cw.ci-impact.shadow.v1"
            or impact["shadow_only"] is not True
            or any(impact[k] != identity[k] for k in ("event", "target", "base", "head", "merge"))
            or identity["target"] != "dev"
            or impact["recommendation"] != "editorial-candidate"
            or impact["reason"] != "allowlisted-regular-modifications"
            or not _positive(impact["changed_count"])):
        return "full"
    return "editorial-candidate"


def evaluate(document: Any) -> dict:
    """Return a fail-closed shadow observation; even complete is not a gate grant."""
    result = {
        "schema": SCHEMA, "shadow_only": True, "authorizes_merge": False,
        "authorizes_omission": False, "status": "BLOCKED",
        "recommendation": "full", "required_jobs": len(EXPECTED),
        "observed_successes": 0, "issues": [],
        "hypothetical_omissions": [],
    }
    issues = result["issues"]
    if not _exact(document, {"schema", "identity", "impact", "runs", "jobs"}):
        issues.append("invalid-envelope")
        return result
    if document["schema"] != SCHEMA or not _identity(document["identity"]):
        issues.append("invalid-identity-or-schema")
        return result
    identity = document["identity"]
    result["recommendation"] = _plan(document["impact"], identity)
    if result["recommendation"] == "editorial-candidate":
        # Planning-only output for benchmark and review. Execution remains
        # the full 14-job inventory until external enforcement is proven.
        result["hypothetical_omissions"] = [
            {"workflow": workflow, "name": name}
            for workflow, name in sorted(EXPECTED - {(CI, "Documentation")})
        ]
    runs = document["runs"]
    if (type(runs) is not dict or set(runs) != set(JOBS)
            or not all(_exact(r, RUN_FIELDS) and _positive(r["id"])
                       and _positive(r["attempt"]) and _matches(DIGEST, r["workflow_sha256"])
                       for r in runs.values())):
        issues.append("invalid-run-inventory")
        return result
    if len({r["id"] for r in runs.values()}) != len(runs):
        issues.append("duplicate-run-id")
        return result
    records = document["jobs"]
    if type(records) is not list or len(records) > 100:
        issues.append("invalid-job-inventory")
        return result
    seen: set[tuple[str, str]] = set()
    seen_ids: set[int] = set()
    for item in records:
        if not _exact(item, JOB_FIELDS):
            issues.append("malformed-job")
            continue
        if type(item["workflow"]) is not str or type(item["name"]) is not str:
            issues.append("invalid-job-name")
            continue
        key = (item["workflow"], item["name"])
        if key not in EXPECTED:
            issues.append("unexpected-job")
            continue
        label = f"{key[0]}:{key[1]}"
        if key in seen:
            issues.append(f"duplicate-job:{label}")
            continue
        seen.add(key)
        run = runs[key[0]]
        if (not _positive(item["id"]) or item["id"] in seen_ids
                or not _positive(item["run_id"]) or item["run_id"] != run["id"]
                or not _positive(item["attempt"]) or item["attempt"] > run["attempt"]
                or not _identity(item["identity"]) or item["identity"] != identity
                or item["workflow_sha256"] != run["workflow_sha256"]):
            issues.append(f"identity-mismatch:{label}")
            continue
        seen_ids.add(item["id"])
        # A previous attempt can contribute only via an authenticated latest
        # effective job view, which this offline evaluator cannot establish.
        # It never turns an omitted/neutral/cancelled job into success.
        if item["status"] != "completed" or item["conclusion"] != "success":
            issues.append(f"not-successful:{label}")
            continue
        result["observed_successes"] += 1
    for workflow, name in sorted(EXPECTED - seen):
        issues.append(f"missing-job:{workflow}:{name}")
    if not issues and result["observed_successes"] == len(EXPECTED):
        result["status"] = "COMPLETE_OBSERVATION"
    return result


def _closed_object(pairs: list[tuple[str, Any]]) -> dict:
    value: dict = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate key")
        value[key] = item
    return value


def read_evidence(path: Path) -> Any:
    with path.open("rb") as stream:
        raw = stream.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError("oversized evidence")
    return json.loads(raw.decode("utf-8"), object_pairs_hook=_closed_object)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("evidence", type=Path)
    args = parser.parse_args()
    try:
        result = evaluate(read_evidence(args.evidence))
    except (OSError, UnicodeError, ValueError, RecursionError):
        result = evaluate(None)
    print(json.dumps(result, sort_keys=True))
    return 0 if result["status"] == "COMPLETE_OBSERVATION" else 1


if __name__ == "__main__":
    raise SystemExit(main())
