from __future__ import annotations

import hashlib
import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

from cw.cli.main import main
from cw.core.initialize import initialize
from cw.core.state import load_state
from cw.core.workflow import load_workflow, workflow_hash


class PlanImportTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="cw-plan-import-")
        self.root = Path(self.temporary.name) / "import-app"
        self.root.mkdir()
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        initialize(self.root)
        self.previous = Path.cwd()
        os.chdir(self.root)
        self.goal = "Import a reviewed structured plan"
        self.document = {
            "schema_version": 1,
            "workflow": {"id": "import-app", "repository": "import-app", "version": 1, "status": "PROPOSED", "goal": self.goal},
            "settings": {"max_review_attempts": 3, "command_timeout_seconds": 1200},
            "reviewer": {"command": "codex", "timeout_seconds": 1200, "sandbox": "read-only"},
            "completion_target": {
                "id": "import-app-target", "name": "Import target", "description": "A safe plan import", "target_type": "functional-prototype",
                "requirements": [{"id": "FUNCTIONAL", "description": "Plan is reviewed before execution", "severity": "blocking", "evidence_expectations": ["Human approval record"], "project_specific": False}],
            },
            "phases": [{
                "id": "01-import-review", "name": "Import review", "objective": "Review the imported plan",
                "depends_on": [], "artifacts": ["docs/import-review.md"], "review_paths": ["src/", "docs/**"],
                "required_commands": [], "acceptance_criteria": [{"id": "IMPORT-001", "severity": "blocking", "description": "The plan is valid and awaiting approval."}],
                "blocking_criteria": [], "requires_human_approval": False, "completion_requirements": ["FUNCTIONAL"],
            }],
        }
        self.source = self.root / "candidate.json"
        self.write_source()

    def tearDown(self):
        os.chdir(self.previous)
        self.temporary.cleanup()

    def write_source(self):
        self.source.write_text(json.dumps(self.document, ensure_ascii=False), encoding="utf-8")

    def invoke(self, *args):
        out = StringIO()
        with redirect_stdout(out):
            code = main(args)
        return code, out.getvalue()

    def test_import_creates_proposed_plan_with_integrity_receipt_and_no_gate(self):
        code, output = self.invoke("plan", "import", "--file", "candidate.json", "--output=json", "--expand")
        self.assertEqual(0, code, output)
        data = json.loads(output)
        self.assertEqual("PROPOSED", data["data"]["status"])
        self.assertTrue(data["data"]["approval_required"])
        self.assertEqual("PLAN_PROPOSED", load_state(self.root)["status"])
        self.assertEqual("PROPOSED", load_workflow(self.root).status)
        self.assertFalse((self.root / ".cw/gates/01-import-review.approved.json").exists())
        receipt_path = self.root / data["data"]["provenance_receipt"]
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        self.assertEqual("sha256:" + hashlib.sha256(self.source.read_bytes()).hexdigest(), receipt["source_sha256"])
        self.assertEqual(workflow_hash(self.root / ".codex/workflow/phases.yaml"), receipt["workflow_sha256"])

    def test_plan_show_exposes_complete_phase_contract_and_preserves_legacy_commands(self):
        phase = self.document["phases"][0]
        phase["review_paths"] = ["src/**/*.py", "docs/**"]
        phase["required_commands"] = [{"command": "python3 -m pytest -q", "timeout_seconds": 180}]
        phase["blocking_criteria"] = ["No unresolved safety regression"]
        phase["required_integrations"] = ["vercel"]
        phase["expected_evidence"] = ["Focused test report", "Reviewer evidence bundle"]
        self.document["preflight"] = {
            "schema": "cw.preflight.policy.v1",
            "requirements": [{
                "id": "python-runtime",
                "target": {"scope": "project"},
                "operations": ["start"],
                "enforcement": "required",
                "probe": {"type": "executable.present", "tool": "python"},
            }],
        }
        self.write_source()

        code, output = self.invoke("plan", "import", "--file", "candidate.json", "--output=json", "--expand")
        self.assertEqual(0, code, output)
        code, output = self.invoke("plan", "show", "--json")
        self.assertEqual(0, code, output)
        plan_output = json.loads(output)
        phase_output = plan_output["phases"][0]

        self.assertEqual(["src/**/*.py", "docs/**"], phase_output["review_paths"])
        self.assertEqual(["python3 -m pytest -q"], phase_output["required_commands"])
        self.assertEqual(
            [{"command": "python3 -m pytest -q", "timeout_seconds": 180}],
            phase_output["required_command_details"],
        )
        self.assertEqual(["No unresolved safety regression"], phase_output["blocking_criteria"])
        self.assertEqual(["vercel"], phase_output["required_integrations"])
        self.assertEqual(["Focused test report", "Reviewer evidence bundle"], phase_output["expected_evidence"])
        self.assertEqual(["FUNCTIONAL"], phase_output["completion_requirements"])
        self.assertEqual(self.document["preflight"], plan_output["preflight"])

    def test_plan_show_omits_absent_preflight_for_legacy_plan_projection(self):
        code, output = self.invoke("plan", "import", "--file", "candidate.json")
        self.assertEqual(0, code, output)
        code, output = self.invoke("plan", "show", "--json")
        self.assertEqual(0, code, output)
        self.assertNotIn("preflight", json.loads(output))

    def test_invalid_import_leaves_state_and_workflow_unchanged(self):
        self.document["phases"][0]["artifacts"] = ["docs/*.md"]
        self.write_source()
        state_before = (self.root / ".cw/state.json").read_bytes()
        workflow_before = (self.root / ".codex/workflow/phases.yaml").read_bytes()
        code, output = self.invoke("plan", "import", "--file", "candidate.json", "--output=json", "--expand")
        self.assertNotEqual(0, code)
        self.assertIn("literal", output.lower())
        self.assertEqual(state_before, (self.root / ".cw/state.json").read_bytes())
        self.assertEqual(workflow_before, (self.root / ".codex/workflow/phases.yaml").read_bytes())
        self.assertFalse((self.root / ".cw/plan-imports").exists())

    def test_import_rejects_artifact_outside_review_scope_without_mutation(self):
        self.document["phases"][0]["review_paths"] = ["src/**"]
        self.write_source()
        state_before = (self.root / ".cw/state.json").read_bytes()
        workflow_before = (self.root / ".codex/workflow/phases.yaml").read_bytes()

        code, output = self.invoke("plan", "import", "--file", "candidate.json", "--output=json")

        self.assertNotEqual(0, code)
        self.assertIn("covered by review_paths", output)
        self.assertEqual(state_before, (self.root / ".cw/state.json").read_bytes())
        self.assertEqual(workflow_before, (self.root / ".codex/workflow/phases.yaml").read_bytes())
        self.assertFalse((self.root / ".cw/plan-imports").exists())

    def test_import_rejects_shell_command_and_duplicate_ids_without_mutation(self):
        self.document["phases"][0]["required_commands"] = [{"command": "pytest && echo unsafe"}]
        self.write_source()
        before = (self.root / ".cw/state.json").read_bytes()
        code, output = self.invoke("plan", "import", "--file", "candidate.json")
        self.assertNotEqual(0, code)
        self.assertEqual(before, (self.root / ".cw/state.json").read_bytes())
        self.document["phases"][0]["required_commands"] = []
        self.document["completion_target"]["requirements"].append(dict(self.document["completion_target"]["requirements"][0]))
        self.write_source()
        code, output = self.invoke("plan", "import", "--file", "candidate.json")
        self.assertNotEqual(0, code)
        self.assertIn("schema", output.lower())
        self.assertEqual(before, (self.root / ".cw/state.json").read_bytes())

    def test_import_rejects_external_command_path_without_mutation(self):
        outside = Path(self.temporary.name) / "outside-test.py"
        outside.write_text("raise SystemExit(0)\n", encoding="utf-8")
        self.document["phases"][0]["required_commands"] = [
            {"command": f"{shlex.quote(sys.executable)} {shlex.quote(str(outside))}"}
        ]
        self.write_source()
        state_before = (self.root / ".cw/state.json").read_bytes()
        workflow_before = (self.root / ".codex/workflow/phases.yaml").read_bytes()

        code, output = self.invoke("plan", "import", "--file", "candidate.json", "--output=json")

        self.assertNotEqual(0, code)
        self.assertIn("escapes the project", output.lower())
        self.assertEqual(state_before, (self.root / ".cw/state.json").read_bytes())
        self.assertEqual(workflow_before, (self.root / ".codex/workflow/phases.yaml").read_bytes())
        self.assertFalse((self.root / ".cw/plan-imports").exists())

    def test_import_rejects_symlink_source(self):
        alias = self.root / "alias.json"
        alias.symlink_to(self.source)
        code, output = self.invoke("plan", "import", "--file", "alias.json")
        self.assertNotEqual(0, code)
        self.assertIn("symlink", output.lower())
        self.assertEqual("INITIALIZED", load_state(self.root)["status"])

    def test_existing_receipt_is_preserved_when_import_conflicts(self):
        receipt_dir = self.root / ".cw" / "plan-imports"
        receipt_dir.mkdir()
        digest = hashlib.sha256(self.source.read_bytes()).hexdigest()
        receipt = receipt_dir / f"pi-{digest}.json"
        original_receipt = b'{"kind":"prior-import-evidence"}\n'
        receipt.write_bytes(original_receipt)
        state_before = (self.root / ".cw/state.json").read_bytes()
        workflow_before = (self.root / ".codex/workflow/phases.yaml").read_bytes()

        code, output = self.invoke("plan", "import", "--file", "candidate.json", "--output=json", "--expand")

        self.assertNotEqual(0, code)
        self.assertIn("already imported", output.lower())
        self.assertEqual(original_receipt, receipt.read_bytes())
        self.assertEqual(state_before, (self.root / ".cw/state.json").read_bytes())
        self.assertEqual(workflow_before, (self.root / ".codex/workflow/phases.yaml").read_bytes())

    def test_import_rejects_symlink_receipt_directory(self):
        external = Path(self.temporary.name) / "external-receipts"
        external.mkdir()
        receipt_dir = self.root / ".cw" / "plan-imports"
        receipt_dir.symlink_to(external, target_is_directory=True)
        state_before = (self.root / ".cw/state.json").read_bytes()
        workflow_before = (self.root / ".codex/workflow/phases.yaml").read_bytes()

        code, output = self.invoke("plan", "import", "--file", "candidate.json", "--output=json", "--expand")

        self.assertNotEqual(0, code)
        self.assertIn("symlink", output.lower())
        self.assertEqual([], list(external.iterdir()))
        self.assertEqual(state_before, (self.root / ".cw/state.json").read_bytes())
        self.assertEqual(workflow_before, (self.root / ".codex/workflow/phases.yaml").read_bytes())


if __name__ == "__main__":
    unittest.main()
