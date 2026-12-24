"""One-shot read-only GitHub Actions snapshot; never certifies checkout identity."""
from __future__ import annotations

import argparse
import json
import subprocess
from typing import Any

from scripts.ci_quality_gate import CI, PLATFORM, JOBS, REPOSITORY, SHA


def positive(value: Any) -> bool:
    return type(value) is int and value > 0


def valid_sha(value: Any) -> bool:
    return type(value) is str and SHA.fullmatch(value) is not None


def audit(pr: Any, pairs: Any, number: int) -> dict:
    report = {"schema": "cw.ci-github-snapshot.v1", "status": "BLOCKED",
              "authorizes_merge": False, "authorizes_reuse": False,
              "authorizes_omission": False, "observed_successes": 0,
              "required_jobs": 14, "issues": []}
    issues = report["issues"]
    if not isinstance(pr, dict) or pr.get("number") != number or pr.get("state") != "open":
        issues.append("invalid-or-closed-pr")
        return report
    try:
        base, head = pr["base"], pr["head"]
        if (base["repo"]["full_name"] != REPOSITORY
                or base["ref"] not in ("dev", "staging", "release", "prod")
                or not valid_sha(base["sha"]) or not valid_sha(head["sha"])):
            raise ValueError("invalid PR")
    except (KeyError, TypeError, ValueError):
        issues.append("invalid-pr-identity")
        return report
    report.update(pr=number, base=base["sha"], head=head["sha"], target=base["ref"])
    if type(pairs) is not dict or set(pairs) != set(JOBS):
        issues.append("missing-workflow")
        return report
    run_ids = set()
    for path in JOBS:
        try:
            run, jobs = pairs[path]
            if (not positive(run["id"]) or run["id"] in run_ids
                    or run["repository"]["full_name"] != REPOSITORY
                    or run["path"] != path or run["event"] != "pull_request"
                    or run["head_sha"] != head["sha"] or not positive(run["run_attempt"])):
                raise ValueError("run identity mismatch")
            run_ids.add(run["id"])
            associations = run.get("pull_requests", [])
            if not any(p.get("number") == number and p.get("base", {}).get("sha") == base["sha"]
                       and p.get("head", {}).get("sha") == head["sha"] for p in associations):
                issues.append(f"missing-exact-pr-association:{path}")
            if run["status"] != "completed" or run["conclusion"] != "success":
                issues.append(f"run-not-successful:{path}")
            records = jobs["jobs"]
            if type(records) is not list or jobs["total_count"] != len(records):
                raise ValueError("incomplete jobs page")
            seen = set()
            ids = set()
            for job in records:
                name = job["name"]
                if (name not in JOBS[path] or name in seen or not positive(job["id"])
                        or job["id"] in ids or job["run_id"] != run["id"]):
                    raise ValueError("job inventory mismatch")
                seen.add(name)
                ids.add(job["id"])
                if job["status"] == "completed" and job["conclusion"] == "success":
                    report["observed_successes"] += 1
                else:
                    issues.append(f"job-not-successful:{path}:{name}")
            for name in sorted(JOBS[path] - seen):
                issues.append(f"missing-job:{path}:{name}")
        except (KeyError, TypeError, ValueError, AttributeError):
            issues.append(f"invalid-or-incomplete-workflow:{path}")
    # PR run head SHA is not proof of the actual checked-out merge commit or tree.
    # No attestation or external governance verification is supplied here.
    issues.append("checkout-provenance-and-trusted-policy-not-attested")
    return report


def get(path: str) -> Any:
    # Fixed host and repository, GET only. IDs are parsed integers at CLI boundary.
    raw = subprocess.check_output(
        ["gh", "api", "--hostname", "github.com", "--method", "GET",
         f"repos/{REPOSITORY}/{path}"], timeout=25,
    )
    return json.loads(raw)


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--pr", required=True, type=int)
    p.add_argument("--ci-run", required=True, type=int)
    p.add_argument("--platform-run", required=True, type=int)
    a = p.parse_args()
    if not all(positive(x) for x in (a.pr, a.ci_run, a.platform_run)):
        p.error("positive IDs required")
    try:
        pr = get(f"pulls/{a.pr}")
        pairs = {}
        for path, run_id in ((CI, a.ci_run), (PLATFORM, a.platform_run)):
            pairs[path] = (get(f"actions/runs/{run_id}"),
                           get(f"actions/runs/{run_id}/jobs?per_page=100&filter=latest"))
        result = audit(pr, pairs, a.pr)
    except (OSError, ValueError, subprocess.SubprocessError):
        result = audit(None, None, a.pr)
        result["issues"] = ["github-snapshot-unavailable"]
    print(json.dumps(result, sort_keys=True))
    # A diagnostic is always distinct from green required checks.
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
