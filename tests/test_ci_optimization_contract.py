"""Regression tests for the safe CI optimization candidate."""
from pathlib import Path
import re
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[1]


def workflow(name):
    return yaml.load((ROOT / ".github/workflows" / name).read_text(encoding="utf-8"),
                     Loader=yaml.BaseLoader)


class OptimizationContractTests(unittest.TestCase):
    def test_only_dev_pr_cache_is_optional_and_verified(self):
        steps = workflow("ci.yml")["jobs"]["package"]["steps"]
        cache = next(s for s in steps if s.get("uses", "").startswith("actions/cache@"))
        self.assertRegex(cache["uses"], r"@\w{40}$")
        self.assertEqual(cache["if"], "github.event_name == 'pull_request' && github.base_ref == 'dev' && vars.CW_CI_PUBLIC_FIXTURE_CACHE == 'true'")
        self.assertEqual(cache["continue-on-error"], "true")
        self.assertNotIn("restore-keys", cache["with"])
        self.assertEqual(cache["with"]["path"], "${{ runner.temp }}/cw-public-0.17.0")
        verification = next(s["run"] for s in steps if "stable updater" in s.get("name", ""))
        self.assertLess(verification.index("ci_public_fixtures.py"),
                        verification.index("validate_public_plugin_compatibility.py"))
        self.assertIn("validate_stable_update_path.py", verification)

    def test_release_publication_still_blocks_until_docs_sync(self):
        jobs = workflow("release-check.yml")["jobs"]
        self.assertEqual(jobs["sync-docs"]["needs"], "verify")
        self.assertEqual(set(jobs["publish"]["needs"]), {"verify", "sync-docs"})
        self.assertEqual(jobs["publish"]["permissions"], {"contents": "write"})
        self.assertNotIn("permissions", jobs["sync-docs"])
        self.assertTrue(any("validate_release_provenance.py" in s.get("run", "")
                            for s in jobs["verify"]["steps"]))
        self.assertTrue(any("validate_release_assets.py" in s.get("run", "")
                            for s in jobs["publish"]["steps"]))

    def test_manual_inputs_are_environment_variables_not_interpolation(self):
        for name in ("rtd-sync.yml", "acceptance.yml"):
            for job in workflow(name)["jobs"].values():
                for step in job["steps"]:
                    self.assertNotRegex(step.get("run", ""), r"\$\{\{\s*(?:github\.event\.)?inputs\.")
        rtd = workflow("rtd-sync.yml")["jobs"]["sync-stable"]["steps"][-1]
        self.assertEqual(rtd["env"]["RTD_VERSION"], "${{ inputs.version }}")
        step = next(s for s in workflow("acceptance.yml")["jobs"]["real-codex"]["steps"]
                    if "CW_CODEX_VERSION" in s.get("env", {}))
        self.assertIn("$env:CW_CODEX_VERSION", step["run"])

    def test_platform_profiling_preserves_commands_and_env(self):
        steps = workflow("cross-platform.yml")["jobs"]["platform"]["steps"]
        start = next(i for i, s in enumerate(steps) if s["name"] == "Install remote contract dependencies")
        stop = next(i for i, s in enumerate(steps) if s["name"] == "Test managed POSIX installer in isolation")
        commands = []
        for step in steps[start:stop]:
            self.assertEqual(step["shell"], "bash")
            self.assertEqual(step["env"]["CW_TEST_GIT_MARKETPLACE_REF"],
                             "${{ github.event.pull_request.head.sha || github.sha }}")
            self.assertNotIn("if", step)
            commands.extend(step["run"].strip().splitlines())
        self.assertEqual(commands, [
            'python -m pip install ".[remote]"',
            'python -m unittest tests.test_mcp_runtime tests.test_mcp_actions tests.test_plugin_candidate tests.test_plugin_installation tests.test_plugin_hardening tests.test_chatgpt_development tests.test_plugin_production_readiness',
            'python -m unittest tests.test_remote_gateway',
            'python -m unittest tests.test_plan_amendment tests.test_plan_revisions',
            'python -m unittest tests.test_staging_bootstrap',
            'python scripts/run_mcp_acceptance.py',
            'python scripts/validate_plugin_candidate.py',
            'python scripts/validate_plugin_production_readiness.py',
            'python scripts/validate_staging_bootstrap.py',
            'python scripts/build_plugin_candidate.py --check',
        ])

    def test_actions_are_pinned_to_full_sha(self):
        for path in (ROOT / ".github/workflows").glob("*.yml"):
            for match in re.findall(r"uses:\s+[^@\s]+@([^\s]+)", path.read_text()):
                self.assertRegex(match, r"^[0-9a-f]{40}$")


if __name__ == "__main__":
    unittest.main()
