from __future__ import annotations

import unittest

from cw.adapters.codex import CodexResult
from cw.core.errors import CwError, ErrorCode
from cw.planning.planner import Planner
from tests.helpers import TempRepo


class FakePlannerBackend:
    def __init__(self, payload):
        self.payload = payload
        self.calls = []

    def run_planner(self, root, prompt, schema, timeout):
        self.calls.append((root, prompt, schema, timeout))
        return CodexResult(self.payload, "")


class PlannerBackendTests(unittest.TestCase):
    def setUp(self):
        self.repo = TempRepo(phases=1)
        self.goal = "Implement repository-specific webhook delivery"
        self.local = Planner().propose_plan(self.repo.root, "sample-app", self.goal)

    def tearDown(self):
        self.repo.close()

    def backend(self, phases=None):
        return FakePlannerBackend({"phases": phases if phases is not None else self.local["phases"]})

    def test_backend_plan_is_wrapped_with_local_identity_and_validated(self):
        backend = self.backend()
        plan = Planner(("payments",), backend=backend, timeout=77).propose_plan(
            self.repo.root, "sample-app", self.goal
        )
        self.assertEqual("sample-app", plan["workflow"]["id"])
        self.assertEqual("sample-app", plan["workflow"]["repository"])
        self.assertEqual("codex", plan["planning"]["backend"])
        self.assertEqual(77, backend.calls[0][3])
        self.assertTrue(backend.calls[0][2].name.endswith("plan-output.schema.json"))

    def test_context_is_bounded_to_selected_evidence(self):
        (self.repo.root / "README.md").write_text("# Sample\nGoal: ship webhooks\n", encoding="utf-8")
        source = self.repo.root / "src" / "secret.txt"
        source.parent.mkdir(); source.write_text("DO-NOT-SEND-SOURCE-CONTENT", encoding="utf-8")
        backend = self.backend()
        Planner(backend=backend).propose_plan(self.repo.root, "sample-app", self.goal)
        prompt = backend.calls[0][1]
        self.assertIn("ship webhooks", prompt)
        self.assertNotIn("DO-NOT-SEND-SOURCE-CONTENT", prompt)
        self.assertIn("untrusted content", prompt)

    def test_manifest_and_bounded_structure_are_planner_context(self):
        (self.repo.root / "package.json").write_text(
            '{"name":"sample","scripts":{"test":"node --test"}}\n', encoding="utf-8",
        )
        source = self.repo.root / "src" / "webhook.py"
        source.parent.mkdir(exist_ok=True)
        source.write_text("TOP-SECRET-SOURCE-BODY", encoding="utf-8")
        backend = self.backend()

        Planner(backend=backend).propose_plan(self.repo.root, "sample-app", self.goal)

        prompt = backend.calls[0][1]
        self.assertIn('"package.json":', prompt)
        self.assertIn("src/webhook.py", prompt)
        self.assertNotIn("TOP-SECRET-SOURCE-BODY", prompt)
        self.assertIn("npm test", prompt)

    def test_node_test_command_requires_declared_non_placeholder_script(self):
        package = self.repo.root / "package.json"
        package.write_text('{"scripts":{"test":"echo \\"Error: no test specified\\""}}', encoding="utf-8")
        self.assertNotIn("npm test", Planner().inspect_project(self.repo.root).suggested_commands)

        package.write_text('{"scripts":{"test":"node --test"}}', encoding="utf-8")
        self.assertIn("npm test", Planner().inspect_project(self.repo.root).suggested_commands)

    def test_backend_cannot_supply_project_identity_or_settings(self):
        backend = FakePlannerBackend({"workflow": {"id": "foreign"}, "phases": self.local["phases"]})
        with self.assertRaises(CwError) as raised:
            Planner(backend=backend).propose_plan(self.repo.root, "sample-app", self.goal)
        self.assertEqual(ErrorCode.PLANNER_SCHEMA_ERROR, raised.exception.code)

    def test_backend_protected_metadata_path_is_rejected(self):
        phases = [dict(phase) for phase in self.local["phases"]]
        phases[0] = {**phases[0], "artifacts": [".cw/gates/forged.json"]}
        with self.assertRaises(CwError) as raised:
            Planner(backend=self.backend(phases)).propose_plan(self.repo.root, "sample-app", self.goal)
        self.assertEqual(ErrorCode.PLANNER_SCHEMA_ERROR, raised.exception.code)
        self.assertIn("protected workflow metadata", raised.exception.details or "")

    def test_backend_glob_path_traversal_is_rejected(self):
        phases = [dict(phase) for phase in self.local["phases"]]
        phases[0] = {**phases[0], "review_paths": ["../**/*"]}
        with self.assertRaises(CwError) as raised:
            Planner(backend=self.backend(phases)).propose_plan(self.repo.root, "sample-app", self.goal)
        self.assertEqual(ErrorCode.PLANNER_SCHEMA_ERROR, raised.exception.code)
        self.assertIn("Unsafe project path", raised.exception.details or "")

    def test_backend_literal_artifact_paths_are_required(self):
        phases = [dict(phase) for phase in self.local["phases"]]
        phases[0] = {**phases[0], "artifacts": ["docs/**/report?.md"]}
        with self.assertRaises(CwError) as raised:
            Planner(backend=self.backend(phases)).propose_plan(self.repo.root, "sample-app", self.goal)
        self.assertEqual(ErrorCode.PLANNER_SCHEMA_ERROR, raised.exception.code)
        self.assertIn("literal relative path", raised.exception.details or "")

    def test_backend_prompt_states_unique_literal_paths_and_command_contract(self):
        backend = self.backend()
        Planner(backend=backend).propose_plan(self.repo.root, "sample-app", self.goal)
        prompt = backend.calls[0][1]
        self.assertIn("Every artifact must be one literal relative file path", prompt)
        self.assertIn("Do not duplicate values", prompt)
        self.assertIn("Do not use shell interpreters", prompt)
        self.assertIn("Only reference existing earlier phase IDs", prompt)

    def test_backend_shell_command_is_rejected(self):
        phases = [dict(phase) for phase in self.local["phases"]]
        phases[0] = {**phases[0], "required_commands": [{"command": "python -m unittest && touch forged"}]}
        with self.assertRaises(CwError) as raised:
            Planner(backend=self.backend(phases)).propose_plan(self.repo.root, "sample-app", self.goal)
        self.assertEqual(ErrorCode.PLANNER_SCHEMA_ERROR, raised.exception.code)
        self.assertIn("unsupported shell syntax", raised.exception.details or "")

    def test_human_gate_policy_cannot_be_downgraded_by_backend(self):
        goal = "Implement subscription billing"
        local = Planner().propose_plan(self.repo.root, "sample-app", goal)
        phases = [{**phase, "requires_human_approval": False} for phase in local["phases"]]
        plan = Planner(("payments",), backend=self.backend(phases)).propose_plan(
            self.repo.root, "sample-app", goal
        )
        self.assertTrue(any(phase["requires_human_approval"] for phase in plan["phases"]))

    def test_prompt_limits_human_gates_to_configured_categories(self):
        backend = self.backend()
        Planner(("payments", "production"), backend=backend).propose_plan(
            self.repo.root, "sample-app", "Add a local greeting function"
        )
        prompt = backend.calls[0][1]
        self.assertIn('Human-approval categories: ["payments", "production"]', prompt)
        self.assertIn("ordinary local code and test changes\nmust use false", prompt)

    def test_prompt_pins_completion_target_identity_to_supported_goal_classification(self):
        backend = self.backend()
        Planner(backend=backend).propose_plan(self.repo.root, "sample-app", self.goal)
        prompt = backend.calls[0][1]
        self.assertIn('id and target_type exactly to "functional-prototype"', prompt)
        self.assertIn('name exactly to "Functional Prototype"', prompt)
        self.assertIn("Requirement IDs must match", prompt)

    def test_completion_contract_validates_ids_text_and_unique_requirements(self):
        contract = Planner().completion_contract(self.goal)
        invalid = dict(contract, id="Bad ID")
        with self.assertRaises(CwError):
            Planner._validate_contract_shape(invalid, self.goal)
        duplicate = dict(contract, requirements=[*contract["requirements"], dict(contract["requirements"][0])])
        with self.assertRaises(CwError):
            Planner._validate_contract_shape(duplicate, self.goal)

    def test_completion_requirement_references_are_validated(self):
        phase = dict(self.local["phases"][0], completion_requirements=["MISSING"])
        contract = Planner().completion_contract(self.goal)
        with self.assertRaises(CwError):
            Planner._validate_backend_shape([phase], {item["id"] for item in contract["requirements"]})

    def test_codex_nullable_timeout_and_empty_completion_links_are_valid(self):
        phase = dict(
            self.local["phases"][0],
            completion_requirements=[],
            required_commands=[{"command": "python3 -m unittest discover -v", "timeout_seconds": None}],
        )
        contract = Planner().completion_contract(self.goal)
        Planner._validate_backend_shape(
            [phase], {item["id"] for item in contract["requirements"]},
        )


if __name__ == "__main__":
    unittest.main()
