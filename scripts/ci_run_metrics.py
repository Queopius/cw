"""One-shot GitHub Actions runner metrics; no polling, billing or gate authority."""
from __future__ import annotations

import argparse
from datetime import datetime
import json
from pathlib import Path
import subprocess
from typing import Any

REPO = "Queopius/cw"
SCHEMA = "cw.ci-run-metrics.v1"
MAX_BYTES = 16_000_000


def timestamp(value: Any) -> datetime | None:
    if type(value) is not str:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt if dt.tzinfo is not None else None
    except ValueError:
        return None


def elapsed(start: Any, end: Any) -> int | None:
    a, b = timestamp(start), timestamp(end)
    if a is None or b is None or b < a:
        return None
    return int((b - a).total_seconds())


def positive(value: Any) -> bool:
    return type(value) is int and value > 0


def physical_key(job: dict) -> tuple:
    # GitHub selective retries can assign new record IDs to jobs retained from
    # earlier attempts. The original runner/start/end/name survive unchanged.
    runner = job.get("runner_id")
    if positive(runner) and elapsed(job.get("started_at"), job.get("completed_at")) is not None:
        return ("physical", job["name"], runner, job["started_at"], job["completed_at"])
    return ("record", job["id"])


def summarize_run(run: dict) -> dict:
    if (type(run) is not dict or not positive(run.get("id"))
            or not positive(run.get("run_attempt"))
            or type(run.get("attempts")) is not list):
        raise ValueError("invalid run envelope")
    attempts = run["attempts"]
    if [a.get("number") for a in attempts] != list(range(1, run["run_attempt"] + 1)):
        raise ValueError("attempt inventory incomplete or unordered")
    seen: dict[tuple, tuple] = {}
    observations = []
    carried = 0
    for attempt in attempts:
        jobs = attempt.get("jobs")
        if type(jobs) is not list or attempt.get("total_count") != len(jobs):
            raise ValueError("job page incomplete")
        attempt_names = set()
        for job in jobs:
            if (type(job) is not dict or not positive(job.get("id")) or job.get("run_id") != run["id"]
                    or type(job.get("name")) is not str or job["name"] in attempt_names
                    or type(job.get("steps")) is not list):
                raise ValueError("invalid or duplicate job")
            attempt_names.add(job["name"])
            key = physical_key(job)
            state = (job.get("status"), job.get("conclusion"))
            if key in seen:
                if seen[key] != state:
                    raise ValueError("conflicting physical job result")
                carried += 1
                continue
            seen[key] = state
            assigned = positive(job.get("runner_id"))
            completed = job.get("status") == "completed"
            active = elapsed(job.get("started_at"), job.get("completed_at")) if assigned and completed else None
            queue = elapsed(job.get("created_at"), job.get("started_at")) if assigned else None
            # With no assigned runner the API's started_at can equal created_at
            # even on cancellation. It is not evidence of runner execution.
            unassigned_elapsed = (
                elapsed(job.get("created_at"), job.get("completed_at"))
                if completed and job.get("runner_id") == 0 and not job["steps"]
                and job.get("conclusion") in ("cancelled", "failure", "timed_out") else None
            )
            observations.append({
                "attempt": attempt["number"], "name": job["name"], "id": job["id"],
                "status": job.get("status"), "conclusion": job.get("conclusion"),
                "runner_assigned": assigned, "active_seconds": active,
                "known_queue_seconds": queue, "unassigned_elapsed_seconds": unassigned_elapsed,
                "steps": len(job["steps"]),
            })
    completed_active = [j for j in observations if j["active_seconds"] is not None]
    known_queues = [j["known_queue_seconds"] for j in observations if j["known_queue_seconds"] is not None]
    unassigned = [j["unassigned_elapsed_seconds"] for j in observations if j["unassigned_elapsed_seconds"] is not None]
    return {
        "id": run["id"], "name": run.get("name"), "event": run.get("event"),
        "head_sha": run.get("head_sha"), "run_attempt": run["run_attempt"],
        "physical_or_unassigned_records": len(observations),
        "carried_records_deduplicated": carried,
        "success_count": sum(j["conclusion"] == "success" for j in observations),
        "non_success_count": sum(j["status"] == "completed" and j["conclusion"] != "success"
                                 for j in observations),
        "unfinished_count": sum(j["status"] != "completed" for j in observations),
        "active_seconds": sum(j["active_seconds"] for j in completed_active),
        "non_success_active_seconds": sum(j["active_seconds"] for j in completed_active
                                         if j["conclusion"] != "success"),
        "known_queue_seconds": sum(known_queues), "known_queue_records": len(known_queues),
        "unassigned_elapsed_seconds": sum(unassigned), "unassigned_records": len(unassigned),
        "unknown_active_records": sum(j["runner_assigned"] and j["active_seconds"] is None
                                      for j in observations),
        "jobs": observations,
    }


def summarize(runs: Any) -> dict:
    if type(runs) is not list or not runs or len(runs) > 100:
        raise ValueError("invalid run list")
    results = [summarize_run(run) for run in runs]
    if len({r["id"] for r in results}) != len(results):
        raise ValueError("duplicate run")
    return {
        "schema": SCHEMA, "runs": results,
        "totals": {field: sum(r[field] for r in results) for field in (
            "physical_or_unassigned_records", "carried_records_deduplicated",
            "success_count", "non_success_count", "unfinished_count", "active_seconds",
            "non_success_active_seconds", "known_queue_seconds", "known_queue_records",
            "unassigned_elapsed_seconds", "unassigned_records", "unknown_active_records",
        )},
        "billing": None, "notes": "Runner time is not billed time; queue sums are not wall time. Unassigned elapsed is diagnostic, not runner execution.",
    }


def get(path: str) -> Any:
    raw = subprocess.check_output(
        ["gh", "api", "--hostname", "github.com", "--method", "GET",
         f"repos/{REPO}/{path}"], timeout=25,
    )
    return json.loads(raw)


def collect(ids: list[int]) -> list[dict]:
    runs = []
    for identifier in ids:
        if not positive(identifier):
            raise ValueError("invalid run ID")
        run = get(f"actions/runs/{identifier}")
        if (run.get("id") != identifier or run.get("repository", {}).get("full_name") != REPO
                or not positive(run.get("run_attempt")) or run["run_attempt"] > 20):
            raise ValueError("invalid or oversized run")
        row = {k: run.get(k) for k in ("id", "name", "event", "head_sha", "run_attempt")}
        row["attempts"] = []
        for attempt in range(1, run["run_attempt"] + 1):
            page = get(f"actions/runs/{identifier}/attempts/{attempt}/jobs?per_page=100")
            row["attempts"].append({"number": attempt, "total_count": page["total_count"], "jobs": page["jobs"]})
        runs.append(row)
    return runs


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    source = p.add_mutually_exclusive_group(required=True)
    source.add_argument("--run", type=int, action="append", help="one or more exact run IDs")
    source.add_argument("--input", type=Path, help="offline run/attempt JSON list")
    a = p.parse_args()
    try:
        if a.input:
            with a.input.open("rb") as stream:
                raw = stream.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                raise ValueError("oversized input")
            runs = json.loads(raw)
        else:
            if len(a.run) > 100 or len(set(a.run)) != len(a.run):
                raise ValueError("invalid run ID inventory")
            runs = collect(a.run)
        print(json.dumps(summarize(runs), sort_keys=True))
    except (ValueError, KeyError, TypeError, AttributeError, OSError, subprocess.SubprocessError):
        print(json.dumps({"schema": SCHEMA, "status": "UNAVAILABLE", "reason": "invalid-or-incomplete-source"}))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
