from __future__ import annotations

import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from cw.adapters.codex import CodexResult
from cw.cli.main import main
from cw.core.completion import completion_gate_path
from cw.core.gates import validate_gate
from cw.core.initialize import initialize
from cw.core.session import readiness_path
from cw.core.state import load_state
from cw.core.utils import atomic_json
from cw.core.workflow import load_workflow
from cw.planning.planner import Planner


class CommercialReadinessDemoTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="cw-commercial-demo-")
        self.root = Path(self.temporary.name) / "demo-001"
        self.root.mkdir()
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        self.previous = Path.cwd()
        os.chdir(self.root)
        self.goal = "Deliver a synthetic functional prototype with verifiable evidence"
        target = Planner.completion_contract(self.goal, target_type="functional-prototype")
        self.document = {
            "schema_version": 1,
            "workflow": {"id": self.root.name, "repository": self.root.name, "version": 1, "status": "PROPOSED", "goal": self.goal},
            "settings": {"max_review_attempts": 3, "command_timeout_seconds": 1200},
            "reviewer": {"command": "codex", "timeout_seconds": 1200, "sandbox": "read-only"},
            "completion_target": target,
            "phases": [{
                "id": "01-synthetic-delivery", "name": "Synthetic delivery", "objective": self.goal,
                "depends_on": [], "artifacts": ["docs/demo-result.md"], "review_paths": ["docs/"],
                "required_commands": [], "acceptance_criteria": [{
                    "id": "DEMO-DELIVERY-001", "severity": "blocking",
                    "description": "The synthetic result is present and reviewable.",
                }], "blocking_criteria": [], "requires_human_approval": True,
                "completion_requirements": [item["id"] for item in target["requirements"]],
            }],
        }
        self.plan_file = self.root / "candidate-plan.json"

    def tearDown(self):
        os.chdir(self.previous)
        self.temporary.cleanup()

    def invoke(self, *args):
        output = io.StringIO()
        with redirect_stdout(output):
            code = main(args)
        return code, output.getvalue()

    def initialize_and_import(self):
        code, output = self.invoke("init", "--json")
        self.assertEqual(0, code, output)
        self.plan_file.write_text(json.dumps(self.document), encoding="utf-8")
        code, output = self.invoke("plan", "import", "--file", "candidate-plan.json", "--output=json", "--expand")
        self.assertEqual(0, code, output)
        self.assertEqual("PLAN_PROPOSED", load_state(self.root)["status"])
        code, output = self.invoke("plan", "approve", "--json")
        self.assertEqual(0, code, output)
        self.assertEqual("READY", load_state(self.root)["status"])

    def implement_synthetically(self, root, _prompt, **_kwargs):
        workflow = load_workflow(root)
        state = load_state(root)
        phase = workflow.phase(state["current_phase"])
        artifact = root / phase.artifacts[0]
        artifact.parent.mkdir(parents=True, exist_ok=True)
        artifact.write_text("Synthetic governed delivery evidence.\n", encoding="utf-8")
        session = json.loads((root / ".cw/runtime/implementer-session.json").read_text(encoding="utf-8"))
        atomic_json(readiness_path(root), {
            "schema_version": 1, "session_id": session["session_id"], "phase": phase.id,
            "status": "READY_FOR_REVIEW", "artifacts": list(phase.artifacts), "checks_executed": [],
        })
        return 0

    def reviewer_result(self, root, _prompt, _schema, _timeout):
        workflow = load_workflow(root)
        phase = workflow.phases[0]
        return CodexResult({
            "decision": "APPROVE", "summary": "The active phase evidence satisfies its criterion.",
            "criteria": [{"id": phase.acceptance_criteria[0].id, "status": "PASS", "evidence": ["docs/demo-result.md:1 Synthetic governed delivery evidence."]}],
            "blocking_criteria": [], "blocking_issues": [],
        }, "")

    def completion_result(self):
        return {
            "decision": "SATISFIED",
            "contract_results": [{
                "id": requirement["id"], "status": "VERIFIED",
                "evidence": ["docs/demo-result.md:1 Synthetic governed delivery evidence."],
                "rationale": "The synthetic fixture provides the declared demonstration evidence.",
            } for requirement in self.document["completion_target"]["requirements"]],
            "system_findings": [], "missing_evidence": [],
            "extension_recommendation": {"rationale": "", "requirement_ids": []},
            "summary": "All declared synthetic completion requirements are evidenced.",
        }

    def finish_with_synthetic_codex(self):
        with patch("cw.cli.main.CodexAdapter.run_implementer", side_effect=self.implement_synthetically):
            code, output = self.invoke("start")
        self.assertEqual(0, code, output)
        self.assertTrue(readiness_path(self.root).is_file())
        code, output = self.invoke("validate", "--json")
        self.assertEqual(0, code, output)
        self.assertTrue(json.loads(output)["passed"])
        with patch("cw.adapters.codex.CodexAdapter.run_reviewer", side_effect=self.reviewer_result), patch(
            "cw.adapters.codex.CodexAdapter.run_completion_reviewer",
            return_value=CodexResult(self.completion_result(), ""),
        ):
            code, output = self.invoke("review", "--json")
            self.assertEqual(3, code, output)
            self.assertEqual("HUMAN_REVIEW_REQUIRED", load_state(self.root)["status"])
            code, output = self.invoke("review", "--human-approve", "--json")
            self.assertEqual(0, code, output)
            validate_gate(self.root, load_workflow(self.root), "01-synthetic-delivery")
            self.assertEqual("COMPLETED", load_state(self.root)["status"])
            code, output = self.invoke("completion", "show", "--json")
        self.assertEqual(0, code, output)
        self.assertEqual("COMPLETED", load_state(self.root)["status"])
        self.assertEqual("SATISFIED", json.loads(output)["review"]["decision"])
        self.assertTrue(completion_gate_path(self.root).is_file())

    def test_demo_001_complete_governed_workflow(self):
        initialize(self.root)
        self.initialize_and_import()
        self.finish_with_synthetic_codex()

    def test_demo_002_planning_failure_is_blocked_then_recovered_officially(self):
        initialize(self.root)
        self.document["phases"][0]["artifacts"] = ["docs/*.md"]
        self.plan_file.write_text(json.dumps(self.document), encoding="utf-8")
        state_before = (self.root / ".cw/state.json").read_bytes()
        plan_before = (self.root / ".codex/workflow/phases.yaml").read_bytes()
        code, output = self.invoke("plan", "import", "--file", "candidate-plan.json", "--json")
        self.assertNotEqual(0, code)
        self.assertIn("literal", output.lower())
        self.assertEqual(state_before, (self.root / ".cw/state.json").read_bytes())
        self.assertEqual(plan_before, (self.root / ".codex/workflow/phases.yaml").read_bytes())
        self.document["phases"][0]["artifacts"] = ["docs/demo-result.md"]
        self.initialize_and_import()
        self.finish_with_synthetic_codex()


if __name__ == "__main__":
    unittest.main()
