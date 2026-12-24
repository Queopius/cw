from copy import deepcopy
import unittest
import json
from pathlib import Path

from scripts.ci_run_metrics import summarize


def job(identifier=1, name="Windows", runner=10, created="2026-12-24T07:49:10Z",
        start="2026-12-24T07:49:12Z", end="2026-12-24T07:55:12Z",
        status="completed", conclusion="success"):
    return {"id": identifier, "run_id": 123, "name": name, "runner_id": runner,
            "created_at": created, "started_at": start, "completed_at": end,
            "status": status, "conclusion": conclusion, "steps": [{}] if runner else []}


def fixture():
    first = job()
    cancelled = job(2, "ARM64", 0, start="2026-12-24T07:49:10Z",
                    end="2026-12-24T08:04:12Z", conclusion="cancelled")
    carried = deepcopy(first)
    carried.update(id=3, created_at="2026-12-24T08:08:30Z")
    retry = job(4, "ARM64", 11, created="2026-12-24T08:08:30Z",
                start="2026-12-24T08:08:34Z", end="2026-12-24T08:11:05Z")
    return [{"id": 123, "run_attempt": 2, "attempts": [
        {"number": 1, "total_count": 2, "jobs": [first, cancelled]},
        {"number": 2, "total_count": 2, "jobs": [carried, retry]},
    ]}]


class RunMetricsTests(unittest.TestCase):
    def test_selective_retry_deduplicates_distinct_record_ids(self):
        r = summarize(fixture())["totals"]
        self.assertEqual(r["active_seconds"], 511)
        self.assertEqual(r["known_queue_seconds"], 6)
        self.assertEqual(r["unassigned_elapsed_seconds"], 902)
        self.assertEqual(r["carried_records_deduplicated"], 1)
        self.assertEqual(r["success_count"], 2)
        self.assertEqual(r["non_success_count"], 1)

    def test_incomplete_page_or_attempt_rejected(self):
        rows = fixture()
        rows[0]["attempts"][0]["total_count"] += 1
        with self.assertRaises(ValueError):
            summarize(rows)
        rows = fixture()
        rows[0]["attempts"].pop(0)
        with self.assertRaises(ValueError):
            summarize(rows)

    def test_queue_without_runner_not_active(self):
        rows = fixture()
        rows[0]["attempts"][1]["jobs"][1].update(
            runner_id=0, status="queued", conclusion=None, completed_at=None, steps=[])
        r = summarize(rows)["totals"]
        self.assertEqual(r["active_seconds"], 360)
        self.assertEqual(r["unfinished_count"], 1)

    def test_failed_runner_counts_active(self):
        rows = fixture()
        rows[0]["attempts"][1]["jobs"][1]["conclusion"] = "failure"
        r = summarize(rows)["totals"]
        self.assertEqual(r["active_seconds"], 511)
        self.assertEqual(r["non_success_active_seconds"], 151)

    def test_inconsistent_carried_job_rejected(self):
        rows = fixture()
        rows[0]["attempts"][1]["jobs"][0]["conclusion"] = "failure"
        with self.assertRaises(ValueError):
            summarize(rows)

    def test_recorded_baseline_reproduces_totals(self):
        path = Path(__file__).resolve().parents[1] / ".github/ci-benchmark/baseline-0.20.0.json"
        report = summarize(json.loads(path.read_text(encoding="utf-8")))
        totals = report["totals"]
        self.assertEqual(len(report["runs"]), 8)
        self.assertEqual(totals["active_seconds"], 6809)
        self.assertEqual(totals["known_queue_seconds"], 2113)
        self.assertEqual(totals["unassigned_elapsed_seconds"], 902)
        self.assertEqual(totals["carried_records_deduplicated"], 3)
        self.assertEqual(totals["success_count"], 56)
        self.assertEqual(totals["non_success_count"], 1)

    def test_duplicate_run_rejected(self):
        rows = fixture()
        with self.assertRaises(ValueError):
            summarize(rows + rows)


if __name__ == "__main__":
    unittest.main()
