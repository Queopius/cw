from __future__ import annotations

import unittest
from pathlib import Path

import yaml

from scripts.validate_release_acceptance import (
    REQUIRED_JOBS,
    validate_run_jobs,
    validate_runs,
)

ROOT = Path(__file__).resolve().parents[1]
COMMIT = "a" * 40


def run(
    workflow: str,
    *,
    commit: str = COMMIT,
    status: str = "completed",
    conclusion: str = "success",
) -> dict[str, str]:
    return {
        "workflowName": workflow,
        "headSha": commit,
        "status": status,
        "conclusion": conclusion,
        "event": "push",
        "createdAt": "2026-12-25T10:00:00Z",
        "databaseId": "123" if workflow == "CI" else "124",
        "url": f"https://github.com/Queopius/cw/actions/runs/{123 if workflow == 'CI' else 124}",
    }


def successful_jobs(names: set[str]) -> list[dict[str, str]]:
    return [{"name": name, "status": "completed", "conclusion": "success"} for name in sorted(names)]


class ReleaseRecoveryEvidenceTests(unittest.TestCase):
    def test_exact_commit_requires_latest_ci_and_platform_acceptance(self) -> None:
        runs = [run("CI", commit="b" * 40), run("CI"), run("Platform Acceptance")]
        accepted = validate_runs(runs, COMMIT)
        self.assertEqual(["CI", "Platform Acceptance"], [item["workflow"] for item in accepted])
        self.assertTrue(all(item["head_sha"] == COMMIT for item in accepted))
        details = [
            {
                "databaseId": item["run_id"],
                "headSha": COMMIT,
                "jobs": successful_jobs(REQUIRED_JOBS[item["workflow"]]),
            }
            for item in accepted
        ]
        validated = validate_run_jobs(details, accepted)
        self.assertEqual(
            accepted,
            [{key: value for key, value in item.items() if key != "jobs_passed"} for item in validated],
        )
        self.assertTrue(all(item["jobs_passed"] for item in validated))

    def test_latest_successful_run_is_rejected_if_any_required_job_skips_or_fails(self) -> None:
        runs = [run("CI"), run("Platform Acceptance")]
        accepted = validate_runs(runs, COMMIT)
        details = []
        for item in accepted:
            jobs = successful_jobs(REQUIRED_JOBS[item["workflow"]])
            if item["workflow"] == "Platform Acceptance":
                jobs = [
                    {**job, "conclusion": "skipped"} if job["name"] == "macOS arm64" else job
                    for job in jobs
                ]
            details.append({"databaseId": item["run_id"], "headSha": COMMIT, "jobs": jobs})
        with self.assertRaisesRegex(RuntimeError, "did not pass"):
            validate_run_jobs(details, accepted)

    def test_missing_failed_running_or_non_push_acceptance_is_rejected(self) -> None:
        passing_ci = run("CI")
        passing_platform = run("Platform Acceptance")
        cases = (
            [passing_ci],
            [passing_ci, run("Platform Acceptance", conclusion="failure")],
            [passing_ci, run("Platform Acceptance", status="in_progress", conclusion="")],
            [passing_ci, {**passing_platform, "event": "pull_request"}],
            [run("CI", commit="b" * 40), passing_platform],
        )
        for records in cases:
            with self.subTest(records=records), self.assertRaises(RuntimeError):
                validate_runs(records, COMMIT)

    def test_invalid_commit_or_run_inventory_is_rejected(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "commit SHA"):
            validate_runs([], "not-a-sha")
        with self.assertRaisesRegex(TypeError, "inventory"):
            validate_runs({}, COMMIT)

    def test_latest_failed_run_wins_over_older_success(self) -> None:
        older = {**run("Platform Acceptance"), "createdAt": "2026-12-25T09:00:00Z"}
        latest = {**run("Platform Acceptance", conclusion="failure"), "createdAt": "2026-12-25T11:00:00Z"}
        with self.assertRaisesRegex(RuntimeError, "latest Platform Acceptance run"):
            validate_runs([run("CI"), older, latest], COMMIT)


class ReleaseRecoveryWorkflowContractTests(unittest.TestCase):
    def test_release_history_is_available_for_tag_tests_and_prod_ancestry(self) -> None:
        workflow = yaml.safe_load((ROOT / ".github/workflows/release-check.yml").read_text())
        for job, path in (("verify", "."), ("verify", "candidate"), ("publish", ".")):
            with self.subTest(job=job, path=path):
                checkouts = [
                    step["with"] for step in workflow["jobs"][job]["steps"]
                    if step.get("uses", "").startswith("actions/checkout@")
                    and step["with"].get("path", ".") == path
                ]
                self.assertEqual(len(checkouts), 1)
                self.assertEqual(checkouts[0].get("fetch-depth"), 0)

    def test_required_acceptance_job_inventory_matches_ci_and_platform_workflows(self) -> None:
        ci = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
        platform = yaml.safe_load(
            (ROOT / ".github/workflows/cross-platform.yml").read_text(encoding="utf-8")
        )
        ci_matrix = ci["jobs"]["test"]["strategy"]["matrix"]["python-version"]
        ci_names = {job.get("name") for job in ci["jobs"].values()}
        python_jobs = {f"Python {version}" for version in ci_matrix}
        required_python_jobs = {
            name for name in REQUIRED_JOBS["CI"] if name.startswith("Python ")
        }
        self.assertEqual(python_jobs, required_python_jobs)
        self.assertTrue(REQUIRED_JOBS["CI"] - python_jobs <= ci_names)
        platform_names = {
            item["name"] for item in platform["jobs"]["platform"]["strategy"]["matrix"]["include"]
        }
        self.assertEqual(platform_names, REQUIRED_JOBS["Platform Acceptance"])

    def test_manual_recovery_binds_tag_and_source_and_keeps_normal_creation_gate(self) -> None:
        workflow = (ROOT / ".github/workflows/release-check.yml").read_text(encoding="utf-8")
        self.assertIn("  push:\n    tags:\n      - \"v*\"", workflow)
        self.assertIn("  workflow_dispatch:", workflow)
        for input_name in ("release_tag", "tag_object_sha", "commit_sha"):
            self.assertIn(f"    {input_name}:\n", workflow)
        self.assertIn("cancel-in-progress: false", workflow)
        self.assertIn("group: cw-release-publication", workflow)
        self.assertIn("--push-before \"$PUSH_BEFORE\"", workflow)
        self.assertIn("--recovery-tag-object-sha", workflow)
        self.assertIn('[[ "$GITHUB_REF" != "refs/heads/prod" ]]', workflow)
        self.assertIn("path: candidate", workflow)
        self.assertIn("actions: read", workflow)

    def test_recovery_checks_exact_candidate_and_resumes_only_matching_assets(self) -> None:
        workflow = (ROOT / ".github/workflows/release-check.yml").read_text(encoding="utf-8")
        self.assertIn("validate_release_acceptance.py", workflow)
        self.assertIn("gh run view", workflow)
        self.assertIn("--details-dir", workflow)
        self.assertIn("--expected-commit", workflow)
        self.assertIn("--allow-missing-existing-assets", workflow)
        self.assertIn("gh release upload", workflow)
        self.assertIn("--existing-release-json", workflow)
        self.assertNotIn("--clobber", workflow)
        self.assertIn("working-directory: candidate", workflow)
        publish = workflow.split("\n  publish:\n", 1)[1]
        self.assertIn("path: candidate-source", publish)
        self.assertIn("Revalidate tag, commit, and prod ancestry before publication", publish)
        self.assertIn("refs/tags/$RELEASE_TAG:refs/tags/$RELEASE_TAG", publish)
        self.assertIn('--recovery-tag-object-sha "$TAG_OBJECT_SHA"', publish)
        pytest_step = workflow.split(
            "      - name: Run pytest suites when not included by tagged make check\n", 1,
        )[1].split("      - name:", 1)[0]
        self.assertNotIn("if:", pytest_step)
        for path in (
            "tests/test_artifact_adoption.py",
            "tests/test_governed_content_references.py",
            "tests/test_contractual_governance_integrated_acceptance.py",
        ):
            self.assertIn(path, pytest_step)


if __name__ == "__main__":
    unittest.main()
