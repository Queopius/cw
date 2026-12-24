from __future__ import annotations

import io
import json
import os
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from cw.cli.main import main
from cw.core.errors import CwError, ErrorCode
from cw.core.preflight import evaluate_preflight, require_preflight, validate_policy
from cw.core.state import load_state
from cw.core.utils import atomic_json
from cw.core.workflow import load_workflow
from cw.preflight.adapters.executable import ResolvedTool, _stat_identity
from tests.helpers import TempRepo


def requirement(
    identifier: str = "node-version",
    *,
    scope: str = "project",
    phase_id: str | None = None,
    operations: list[str] | None = None,
    enforcement: str = "required",
    probe: dict | None = None,
) -> dict:
    target = {"scope": scope}
    if phase_id is not None:
        target["phase_id"] = phase_id
    return {
        "id": identifier,
        "target": target,
        "operations": operations or ["start"],
        "enforcement": enforcement,
        "probe": probe
        or {"type": "executable.version", "tool": "node", "minimum": "22.0.0"},
    }


def policy(*requirements: dict) -> dict:
    return {"schema": "cw.preflight.policy.v1", "requirements": list(requirements)}


class DeclarativePreflightTests(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = TempRepo(
            phases=2,
            preflight=policy(requirement(operations=["start", "validate", "review"])),
        )

    def tearDown(self) -> None:
        self.repo.close()

    def _invoke(self, *args: str) -> tuple[int, str]:
        previous = Path.cwd()
        output = io.StringIO()
        try:
            os.chdir(self.repo.root)
            with redirect_stdout(output):
                result = main(args)
        finally:
            os.chdir(previous)
        return result, output.getvalue()

    def test_executable_version_passes_with_closed_fixed_argv(self) -> None:
        workflow = load_workflow(self.repo.root)
        executable = Path(sys.executable).resolve()
        metadata = executable.stat()
        identity = _stat_identity(executable, metadata)
        with (
            patch(
                "cw.preflight.adapters.executable._resolve_tool",
                return_value=ResolvedTool(executable, identity),
            ),
            patch("cw.preflight.adapters.executable.subprocess.run") as run,
        ):
            run.return_value.returncode = 0
            run.return_value.stdout = "v22.4.1\n"
            report = evaluate_preflight(
                self.repo.root,
                workflow,
                operation="start",
                phase_id="01-phase-1",
            )
        self.assertEqual("PASS", report["status"])
        self.assertTrue(report["operation_allowed"])
        self.assertEqual("22.4.1", report["checks"][0]["observed"]["version"])
        self.assertEqual([str(executable), "--version"], run.call_args.args[0])
        self.assertFalse(run.call_args.kwargs["shell"])
        self.assertEqual("none", report["authority_effect"])

    def test_duplicate_probes_are_deduplicated_within_invocation(self) -> None:
        duplicate = requirement(
            "node-version-phase", scope="phase", phase_id="01-phase-1"
        )
        self.repo.close()
        self.repo = TempRepo(phases=2, preflight=policy(requirement(), duplicate))
        workflow = load_workflow(self.repo.root)
        executable = Path(sys.executable).resolve()
        stat = executable.stat()
        identity = _stat_identity(executable, stat)
        with (
            patch(
                "cw.preflight.adapters.executable._resolve_tool",
                return_value=ResolvedTool(executable, identity),
            ),
            patch("cw.preflight.adapters.executable.subprocess.run") as run,
        ):
            run.return_value.returncode = 0
            run.return_value.stdout = "22.1.0"
            report = evaluate_preflight(
                self.repo.root,
                workflow,
                operation="start",
                phase_id="01-phase-1",
            )
        self.assertEqual(1, report["deduplicated_probe_count"])
        self.assertEqual(1, run.call_count)
        self.assertEqual(
            ["node-version", "node-version-phase"],
            [item["id"] for item in report["checks"]],
        )

    def test_unknown_required_version_blocks_but_remains_unknown(self) -> None:
        workflow = load_workflow(self.repo.root)
        executable = Path(sys.executable).resolve()
        stat = executable.stat()
        identity = _stat_identity(executable, stat)
        with (
            patch(
                "cw.preflight.adapters.executable._resolve_tool",
                return_value=ResolvedTool(executable, identity),
            ),
            patch("cw.preflight.adapters.executable.subprocess.run") as run,
        ):
            run.return_value.returncode = 0
            run.return_value.stdout = "version details unavailable"
            report = evaluate_preflight(
                self.repo.root,
                workflow,
                operation="start",
                phase_id="01-phase-1",
            )
        self.assertEqual("UNKNOWN", report["checks"][0]["status"])
        self.assertEqual("UNKNOWN", report["status"])
        self.assertFalse(report["operation_allowed"])
        with (
            patch(
                "cw.preflight.adapters.executable._resolve_tool",
                return_value=ResolvedTool(executable, identity),
            ),
            patch("cw.preflight.adapters.executable.subprocess.run") as run,
        ):
            run.return_value.returncode = 0
            run.return_value.stdout = "version details unavailable"
            with self.assertRaises(CwError) as raised:
                require_preflight(
                    self.repo.root, workflow, operation="start", phase_id="01-phase-1"
                )
        self.assertEqual(ErrorCode.PREFLIGHT_BLOCKED, raised.exception.code)

    def test_version_parser_rejects_embedded_version_in_unrecognized_output(
        self,
    ) -> None:
        workflow = load_workflow(self.repo.root)
        executable = Path(sys.executable).resolve()
        metadata = executable.stat()
        identity = _stat_identity(executable, metadata)
        with (
            patch(
                "cw.preflight.adapters.executable._resolve_tool",
                return_value=ResolvedTool(executable, identity),
            ),
            patch("cw.preflight.adapters.executable.subprocess.run") as run,
        ):
            run.return_value.returncode = 0
            run.return_value.stdout = "diagnostic build 22.4.1 failed"
            report = evaluate_preflight(
                self.repo.root,
                workflow,
                operation="start",
                phase_id="01-phase-1",
            )
        self.assertEqual("UNKNOWN", report["checks"][0]["status"])
        self.assertEqual(
            "EXECUTABLE_VERSION_UNRECOGNIZED", report["checks"][0]["diagnostic_code"]
        )

    def test_executable_identity_is_rechecked_before_version_probe(self) -> None:
        workflow = load_workflow(self.repo.root)
        executable = Path(sys.executable).resolve()
        metadata = executable.stat()
        identity = _stat_identity(executable, metadata)
        changed = ResolvedTool(executable, "changed-identity")
        with (
            patch(
                "cw.preflight.adapters.executable._resolve_tool",
                side_effect=[ResolvedTool(executable, identity), changed],
            ),
            patch("cw.preflight.adapters.executable.subprocess.run") as run,
        ):
            report = evaluate_preflight(
                self.repo.root,
                workflow,
                operation="start",
                phase_id="01-phase-1",
            )
        self.assertEqual("UNKNOWN", report["checks"][0]["status"])
        self.assertEqual(
            "EXECUTABLE_CHANGED_BEFORE_PROBE", report["checks"][0]["diagnostic_code"]
        )
        run.assert_not_called()

    def test_missing_required_executable_blocks_and_optional_unknown_does_not(
        self,
    ) -> None:
        self.repo.close()
        self.repo = TempRepo(
            phases=2,
            preflight=policy(
                requirement(
                    "required-node",
                    probe={"type": "executable.present", "tool": "node"},
                ),
                requirement(
                    "optional-cargo",
                    enforcement="recommended",
                    probe={"type": "executable.present", "tool": "cargo"},
                ),
            ),
        )
        workflow = load_workflow(self.repo.root)
        with patch(
            "cw.preflight.adapters.executable._resolve_tool", side_effect=[None, None]
        ):
            report = evaluate_preflight(
                self.repo.root,
                workflow,
                operation="start",
                phase_id="01-phase-1",
            )
        self.assertEqual("BLOCKED", report["checks"][0]["status"])
        self.assertEqual("BLOCKED", report["checks"][1]["status"])
        self.assertEqual("BLOCKED", report["status"])
        self.assertFalse(report["operation_allowed"])

        self.repo.close()
        self.repo = TempRepo(
            phases=2,
            preflight=policy(
                requirement(
                    "optional-cargo",
                    enforcement="recommended",
                    probe={"type": "executable.present", "tool": "cargo"},
                ),
            ),
        )
        workflow = load_workflow(self.repo.root)
        with patch("cw.preflight.adapters.executable._resolve_tool", return_value=None):
            report = evaluate_preflight(
                self.repo.root,
                workflow,
                operation="start",
                phase_id="01-phase-1",
            )
        self.assertEqual("PASS", report["status"])
        self.assertTrue(report["operation_allowed"])
        self.assertEqual("BLOCKED", report["checks"][0]["status"])

    def test_scope_and_operation_selectors_are_exact(self) -> None:
        project = requirement("project-start", operations=["start"])
        phase = requirement(
            "phase-review", scope="phase", phase_id="02-phase-2", operations=["review"]
        )
        self.repo.close()
        self.repo = TempRepo(phases=2, preflight=policy(project, phase))
        workflow = load_workflow(self.repo.root)
        with patch("cw.preflight.adapters.executable._resolve_tool", return_value=None):
            report = evaluate_preflight(
                self.repo.root,
                workflow,
                operation="review",
                phase_id="01-phase-1",
            )
        self.assertEqual("NOT_APPLICABLE", report["status"])
        self.assertEqual([], report["checks"])

    def test_invalid_unknown_and_arbitrary_probe_parameters_are_rejected(self) -> None:
        invalid = [
            policy(
                requirement(probe={"type": "executable.present", "tool": "../../node"})
            ),
            policy(
                requirement(
                    probe={
                        "type": "executable.present",
                        "tool": "node",
                        "argv": ["--version"],
                    }
                )
            ),
            policy(requirement(probe={"type": "exec", "tool": "node"})),
            policy(requirement(operations=["start", "deploy"])),
            policy(requirement(scope="phase", phase_id="99-missing")),
            {"schema": "cw.preflight.policy.v1", "requirements": []},
            policy(requirement(operations=["start", "start"])),
            policy(
                requirement(
                    probe={
                        "type": "executable.version",
                        "tool": "node",
                        "minimum": None,
                        "maximum_exclusive": None,
                    }
                )
            ),
            {
                "schema": "cw.preflight.policy.v1",
                "requirements": [],
                "allow_unknown": True,
            },
        ]
        for item in invalid:
            with self.subTest(item=item), self.assertRaises(CwError):
                validate_policy(item, {"01-phase-1", "02-phase-2"})

    def test_legacy_plan_without_policy_is_not_applicable(self) -> None:
        self.repo.close()
        self.repo = TempRepo(phases=1)
        workflow = load_workflow(self.repo.root)
        report = evaluate_preflight(
            self.repo.root,
            workflow,
            operation="start",
            phase_id="01-phase-1",
        )
        self.assertEqual("NOT_APPLICABLE", report["status"])
        self.assertTrue(report["operation_allowed"])
        self.assertEqual([], report["checks"])

    def test_cli_preserves_output_v1_and_does_not_mutate_governance(self) -> None:
        before = (self.repo.root / ".cw/state.json").read_bytes()
        with patch("cw.preflight.adapters.executable._resolve_tool", return_value=None):
            code, output = self._invoke(
                "preflight", "--operation", "start", "--output=json"
            )
        payload = json.loads(output)
        self.assertEqual(3, code)
        self.assertEqual("cw.output.v1", payload["schema"])
        self.assertEqual("blocked", payload["status"])
        self.assertEqual("BLOCKED", payload["data"]["status"])
        self.assertEqual("cw.preflight.v1", payload["data"]["schema"])
        self.assertEqual(before, (self.repo.root / ".cw/state.json").read_bytes())
        self.assertFalse(
            (self.repo.root / ".cw/runtime/READY_FOR_REVIEW.json").exists()
        )
        self.assertFalse(list((self.repo.root / ".cw/gates").glob("*.json")))
        self.assertFalse(list((self.repo.root / ".cw/runtime/runs").glob("*.json")))

    def test_start_validate_and_review_recheck_and_block_before_authoritative_work(
        self,
    ) -> None:
        state_path = self.repo.root / ".cw/state.json"
        before = state_path.read_bytes()
        with (
            patch(
                "cw.cli.commands.execution.configured_controller_hook",
                return_value=True,
            ),
            patch("cw.cli.main.CodexAdapter.run_implementer") as implementer,
            patch(
                "cw.cli.commands.execution.project_requirements",
                return_value={"vercel"},
            ),
            patch(
                "cw.cli.commands.execution.IntegrationManager.preflight"
            ) as integration_preflight,
            patch(
                "cw.preflight.adapters.executable._resolve_tool",
                return_value=None,
            ),
        ):
            code, output = self._invoke("start", "--output=json")
        self.assertEqual(3, code)
        self.assertEqual("PREFLIGHT_BLOCKED", json.loads(output)["error"]["code"])
        implementer.assert_not_called()
        integration_preflight.assert_not_called()
        self.assertEqual(before, state_path.read_bytes())
        self.assertFalse(
            (self.repo.root / ".cw/runtime/implementer-session.json").exists()
        )

        with (
            patch(
                "cw.cli.commands.execution.validate_phase",
                side_effect=AssertionError("validation ran"),
            ),
            patch(
                "cw.preflight.adapters.executable._resolve_tool",
                return_value=None,
            ),
        ):
            code, output = self._invoke("validate", "--output=json")
        self.assertEqual(3, code)
        self.assertEqual("PREFLIGHT_BLOCKED", json.loads(output)["error"]["code"])

        reviewer = unittest.mock.Mock(side_effect=AssertionError("reviewer ran"))
        with (
            patch("cw.cli.main.run_review", reviewer),
            patch(
                "cw.preflight.adapters.executable._resolve_tool",
                return_value=None,
            ),
        ):
            code, output = self._invoke("review", "--output=json")
        self.assertEqual(3, code)
        self.assertEqual("PREFLIGHT_BLOCKED", json.loads(output)["error"]["code"])
        reviewer.assert_not_called()

    def test_start_rechecks_mutable_environment_after_integration_preflight(
        self,
    ) -> None:
        self.repo.close()
        self.repo = TempRepo(
            phases=1,
            preflight=policy(
                requirement(
                    "node-present",
                    probe={"type": "executable.present", "tool": "node"},
                )
            ),
        )
        state_path = self.repo.root / ".cw/state.json"
        before = state_path.read_bytes()
        executable = Path(sys.executable).resolve()
        identity = _stat_identity(executable, executable.stat())
        with (
            patch(
                "cw.cli.commands.execution.configured_controller_hook",
                return_value=True,
            ),
            patch("cw.cli.commands.execution.project_requirements", return_value=set()),
            patch(
                "cw.cli.commands.execution.IntegrationManager.preflight"
            ) as integrations,
            patch(
                "cw.preflight.adapters.executable._resolve_tool",
                side_effect=[ResolvedTool(executable, identity), None],
            ),
            patch("cw.cli.main.CodexAdapter.run_implementer") as implementer,
        ):
            code, output = self._invoke("start", "--output=json")
        self.assertEqual(3, code)
        self.assertEqual("PREFLIGHT_BLOCKED", json.loads(output)["error"]["code"])
        integrations.assert_called_once()
        implementer.assert_not_called()
        self.assertEqual(before, state_path.read_bytes())

    def test_preflight_start_defaults_to_next_phase_after_approval(self) -> None:
        self.repo.close()
        second_phase = requirement(
            "second-phase",
            scope="phase",
            phase_id="02-phase-2",
            operations=["start"],
            probe={"type": "executable.present", "tool": "node"},
        )
        self.repo = TempRepo(phases=2, preflight=policy(second_phase))
        state = load_state(self.repo.root)
        state["status"] = "APPROVED"
        state["current_phase"] = "01-phase-1"
        atomic_json(self.repo.root / ".cw/state.json", state)
        with patch("cw.preflight.adapters.executable._resolve_tool", return_value=None):
            code, output = self._invoke(
                "preflight", "--operation", "start", "--output=json"
            )
        report = json.loads(output)["data"]
        self.assertEqual(3, code)
        self.assertEqual("02-phase-2", report["phase_id"])
        self.assertEqual("BLOCKED", report["status"])

    def test_policy_change_after_context_load_is_rejected(self) -> None:
        workflow = load_workflow(self.repo.root)
        path = self.repo.root / ".codex/workflow/phases.yaml"
        document = json.loads(path.read_text(encoding="utf-8"))
        document["preflight"]["requirements"][0]["probe"]["minimum"] = "23.0.0"
        path.write_text(json.dumps(document), encoding="utf-8")
        with self.assertRaises(CwError) as raised:
            evaluate_preflight(
                self.repo.root, workflow, operation="start", phase_id="01-phase-1"
            )
        self.assertEqual(ErrorCode.STALE_WORKFLOW_SHA, raised.exception.code)

    def test_plan_change_during_probe_is_rejected(self) -> None:
        workflow = load_workflow(self.repo.root)
        path = self.repo.root / ".codex/workflow/phases.yaml"
        document = json.loads(path.read_text(encoding="utf-8"))

        def mutate_plan(_probe: dict) -> dict:
            document["preflight"]["requirements"][0]["probe"]["minimum"] = "23.0.0"
            path.write_text(json.dumps(document), encoding="utf-8")
            return {
                "status": "PASS",
                "diagnostic_code": None,
                "message": None,
                "observed": {"tool": "node", "present": True},
            }

        with patch("cw.core.preflight.adapter_for") as adapter_for_mock:
            adapter = unittest.mock.Mock()
            adapter.evaluate.side_effect = mutate_plan
            adapter_for_mock.return_value = adapter
            with self.assertRaises(CwError) as raised:
                evaluate_preflight(
                    self.repo.root,
                    workflow,
                    operation="start",
                    phase_id="01-phase-1",
                )
        self.assertEqual(ErrorCode.STALE_WORKFLOW_SHA, raised.exception.code)

    def test_unapproved_start_does_not_run_preflight_probe(self) -> None:
        from cw.core.models import WorkflowState

        workflow = load_workflow(self.repo.root)
        state = load_state(self.repo.root)
        state["status"] = WorkflowState.PLAN_PROPOSED.value
        project = object()
        with (
            patch(
                "cw.cli.main._context",
                return_value=(project, state, workflow),
            ),
            patch(
                "cw.cli.commands.execution.derive_effective_workflow_state",
                return_value=unittest.mock.Mock(
                    is_complete=False, planned_scope_complete=False
                ),
            ),
            patch(
                "cw.cli.commands.execution.configured_controller_hook",
                return_value=True,
            ),
            patch("cw.cli.commands.execution.project_requirements", return_value=set()),
            patch(
                "cw.cli.commands.execution.IntegrationManager.preflight"
            ) as integrations,
            patch("cw.preflight.adapters.executable._resolve_tool") as resolve_tool,
        ):
            code, output = self._invoke("start", "--output=json")
        self.assertEqual(1, code)
        self.assertEqual("INVALID_STATE", json.loads(output)["error"]["code"])
        resolve_tool.assert_not_called()
        integrations.assert_not_called()

    def test_state_change_before_start_lock_aborts_without_implementer(self) -> None:
        workflow = load_workflow(self.repo.root)
        initial = load_state(self.repo.root)
        changed = dict(initial)
        changed["attempt"] = int(changed.get("attempt", 0)) + 1
        project = object()
        with (
            patch(
                "cw.cli.main._context",
                side_effect=[
                    (project, initial, workflow),
                    (project, changed, workflow),
                ],
            ),
            patch(
                "cw.cli.commands.execution.configured_controller_hook",
                return_value=True,
            ),
            patch(
                "cw.cli.commands.execution.derive_effective_workflow_state",
                return_value=unittest.mock.Mock(
                    is_complete=False, planned_scope_complete=False
                ),
            ),
            patch("cw.cli.commands.execution.project_requirements", return_value=set()),
            patch("cw.cli.commands.execution.IntegrationManager.preflight"),
            patch("cw.cli.commands.execution.require_preflight", return_value={}),
            patch("cw.cli.main.CodexAdapter.run_implementer") as implementer,
        ):
            code, output = self._invoke("start", "--output=json")
        self.assertEqual(3, code)
        self.assertEqual("STALE_WORKFLOW_SHA", json.loads(output)["error"]["code"])
        implementer.assert_not_called()

    def test_schema_command_exposes_both_additive_contracts(self) -> None:
        for schema_name in ("cw.preflight.policy.v1", "cw.preflight.v1"):
            code, output = self._invoke("schema", "show", schema_name, "--output=json")
            payload = json.loads(output)
            self.assertEqual(0, code)
            self.assertEqual("cw.output.v1", payload["schema"])
            self.assertEqual(schema_name, payload["data"]["name"])

    def test_capabilities_preserve_existing_schema_versions_and_add_preflight(
        self,
    ) -> None:
        code, output = self._invoke("capabilities", "--output=json")
        payload = json.loads(output)["data"]
        self.assertEqual(0, code)
        self.assertEqual(1, payload["schemas"]["project"])
        self.assertEqual(2, payload["schemas"]["governance_evidence"])
        self.assertEqual("cw.output.v1", payload["schemas"]["output"])
        self.assertEqual(
            "cw.preflight.policy.v1", payload["schemas"]["preflight_policy"]
        )
        self.assertEqual("cw.preflight.v1", payload["schemas"]["preflight_result"])


if __name__ == "__main__":
    unittest.main()
