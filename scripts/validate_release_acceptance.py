"""Require current CI and Platform Acceptance evidence for one exact commit."""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any

REQUIRED_WORKFLOWS = ("CI", "Platform Acceptance")
REQUIRED_JOBS = {
    "CI": {
        "Python 3.10",
        "Python 3.11",
        "Python 3.12",
        "Python 3.13",
        "Python 3.14",
        "Build distribution",
        "MCP governed protocol and actions",
        "Remote gateway, OAuth, and agent contracts",
        "Plugin candidate contracts",
        "Documentation",
    },
    "Platform Acceptance": {
        "Linux x86_64",
        "Windows x86_64",
        "macOS arm64",
        "macOS Intel",
    },
}


def validate_runs(value: Any, expected_commit: str) -> list[dict[str, str]]:
    if re.fullmatch(r"[0-9a-f]{40}", expected_commit) is None:
        raise RuntimeError("candidate commit SHA is invalid")
    if not isinstance(value, list):
        raise TypeError("release acceptance run inventory is invalid")

    accepted: list[dict[str, str]] = []
    for workflow in REQUIRED_WORKFLOWS:
        matches = [
            run for run in value
            if isinstance(run, dict)
            and run.get("workflowName") == workflow
            and run.get("headSha") == expected_commit
        ]
        if not matches:
            raise RuntimeError(f"missing {workflow} evidence for the exact release commit")
        latest_created = max(str(run.get("createdAt", "")) for run in matches)
        latest = [run for run in matches if str(run.get("createdAt", "")) == latest_created]
        if not latest_created or len(latest) != 1:
            raise RuntimeError(f"{workflow} evidence has no unique latest run")
        run = latest[0]
        if run.get("event") != "push" or run.get("status") != "completed" or run.get("conclusion") != "success":
            raise RuntimeError(f"latest {workflow} run for the release commit did not pass")
        run_id = str(run.get("databaseId", ""))
        if not run_id.isdecimal():
            raise RuntimeError(f"latest {workflow} run for the release commit has no valid run ID")
        accepted.append({
            "workflow": workflow,
            "head_sha": expected_commit,
            "run_id": run_id,
            "url": str(run.get("url", "")),
            "conclusion": "success",
        })
    return accepted


def validate_run_jobs(value: Any, accepted_runs: list[dict[str, str]]) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise TypeError("release acceptance job inventory is invalid")
    by_id: dict[str, dict[str, Any]] = {}
    for run in value:
        if not isinstance(run, dict) or not isinstance(run.get("jobs"), list):
            raise TypeError("release acceptance run details are invalid")
        run_id = str(run.get("databaseId", ""))
        if not run_id or run_id in by_id:
            raise RuntimeError("release acceptance run details have duplicate or missing IDs")
        by_id[run_id] = run

    validated: list[dict[str, str]] = []
    for accepted in accepted_runs:
        run_id = accepted["run_id"]
        detail = by_id.get(run_id)
        if detail is None or detail.get("headSha") != accepted["head_sha"]:
            raise RuntimeError(f"missing exact job details for {accepted['workflow']} run {run_id}")
        jobs = detail["jobs"]
        names = [job.get("name") for job in jobs if isinstance(job, dict)]
        for required_name in sorted(REQUIRED_JOBS[accepted["workflow"]]):
            matches = [
                job for job in jobs
                if isinstance(job, dict) and job.get("name") == required_name
            ]
            if len(matches) != 1:
                raise RuntimeError(
                    f"{accepted['workflow']} run {run_id} has no unique required job: {required_name}"
                )
            job = matches[0]
            if job.get("status") != "completed" or job.get("conclusion") != "success":
                raise RuntimeError(
                    f"{accepted['workflow']} job did not pass on run {run_id}: {required_name}"
                )
        if len(names) != len(set(names)):
            raise RuntimeError(f"{accepted['workflow']} run {run_id} has ambiguous duplicate job names")
        validated.append({
            **accepted,
            "jobs_passed": sorted(REQUIRED_JOBS[accepted["workflow"]]),
        })
    if set(by_id) != {item["run_id"] for item in accepted_runs}:
        raise RuntimeError("release acceptance job details include an unrelated run")
    return validated


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--runs", type=Path, required=True)
    parser.add_argument("--details-dir", type=Path)
    parser.add_argument("--expected-commit", required=True)
    args = parser.parse_args()
    value = json.loads(args.runs.read_text(encoding="utf-8"))
    accepted = validate_runs(value, args.expected_commit)
    if args.details_dir:
        details = [
            json.loads((args.details_dir / f"{run['run_id']}.json").read_text(encoding="utf-8"))
            for run in accepted
        ]
        accepted = validate_run_jobs(details, accepted)
    print(json.dumps({
        "status": "PASS" if args.details_dir else "RUNS_SELECTED",
        "commit": args.expected_commit,
        "runs": accepted,
    }, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
