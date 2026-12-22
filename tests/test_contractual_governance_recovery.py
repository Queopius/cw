from __future__ import annotations

import copy
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

from cw.cli.main import main
from cw.core.errors import CwError, ErrorCode
from cw.core.initialize import initialize
from cw.core.models import WorkflowState
from cw.core.state import load_state, transition
from cw.core.utils import sha256_file
from cw.core.workflow import workflow_from_document, workflow_hash

FIXTURE = Path(__file__).parent / "fixtures" / "contractual-governance" / "legacy-approved-plan.json"


class ContractualGovernanceRecoveryReproductionTests(unittest.TestCase):
    """ENG-01/02/06/08; Q-SEC SEC-01/02/03, Q-PERF PERF-01, Q-ECO ECO-01, Q-RES RES-01/02/04."""

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="cw-contractual-repro-")
        self.root = Path(self.temporary.name) / "contractual-legacy-fixture"
        self.root.mkdir()
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        initialize(self.root)
        self.previous_cwd = Path.cwd()

    def tearDown(self) -> None:
        os.chdir(self.previous_cwd)
        self.temporary.cleanup()

    def fixture_document(self) -> dict:
        return json.loads(FIXTURE.read_text(encoding="utf-8"))

    def invoke(self, *args: str) -> tuple[int, str]:
        output = StringIO()
        with redirect_stdout(output):
            code = main(args)
        return code, output.getvalue()

    def test_approved_legacy_plan_loads_but_proposed_transition_rejects_future_coverage_gap(self) -> None:
        source_bytes = FIXTURE.read_bytes()
        legacy = self.fixture_document()

        loaded = workflow_from_document(self.root, legacy)
        self.assertEqual("APPROVED", loaded.status)

        proposed = copy.deepcopy(legacy)
        proposed["workflow"]["status"] = "PROPOSED"
        with self.assertRaises(CwError) as raised:
            workflow_from_document(self.root, proposed)

        self.assertEqual(ErrorCode.SCHEMA_VALIDATION_ERROR, raised.exception.code)
        self.assertEqual(
            "Phase 02-reviewer artifacts must be covered by review_paths",
            raised.exception.message,
        )
        self.assertEqual("vendor/release-index.json", raised.exception.details)

        proposed_with_explicit_coverage = copy.deepcopy(proposed)
        proposed_with_explicit_coverage["phases"][1]["review_paths"].extend(
            ["vendor/**", "src/assets/branding/**"]
        )
        valid_proposal = workflow_from_document(self.root, proposed_with_explicit_coverage)
        self.assertEqual("PROPOSED", valid_proposal.status)
        self.assertNotIn(
            "src/assets/branding/cw-lockup-dark.png",
            proposed_with_explicit_coverage["phases"][1]["artifacts"],
        )
        self.assertEqual(source_bytes, FIXTURE.read_bytes())

    def test_active_file_amendment_stays_unavailable_but_cross_phase_review_is_proposable(self) -> None:
        document = self.fixture_document()
        document["workflow"]["status"] = "PROPOSED"
        document["phases"][1]["review_paths"].append("vendor/**")
        candidate = self.root / "candidate.json"
        candidate.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")

        os.chdir(self.root)
        code, output = self.invoke("plan", "import", "--file", "candidate.json", "--json")
        self.assertEqual(0, code, output)
        code, output = self.invoke("plan", "approve", "--yes", "--json")
        self.assertEqual(0, code, output)

        state = load_state(self.root)
        transition(self.root, state, WorkflowState.IN_PROGRESS)
        workflow_path = self.root / ".codex/workflow/phases.yaml"
        state_path = self.root / ".cw/state.json"
        workflow_before = workflow_path.read_bytes()
        state_before = state_path.read_bytes()
        workflow_sha = workflow_hash(workflow_path)

        corrected = copy.deepcopy(document)
        corrected["phases"][1]["review_paths"].append("src/assets/branding/**")
        (self.root / "corrected.json").write_text(
            json.dumps(corrected, ensure_ascii=False), encoding="utf-8",
        )
        code, output = self.invoke(
            "plan", "amend", "--file", "corrected.json",
            "--expected-workflow-sha256", workflow_sha, "--json",
        )
        self.assertEqual(3, code, output)
        self.assertIn("INVALID_STATE", output)
        self.assertEqual(workflow_before, workflow_path.read_bytes())
        self.assertEqual(state_before, state_path.read_bytes())

        code, output = self.invoke(
            "plan", "amend", "--phase", "01-producer",
            "--cover-future-artifact", "02-reviewer",
            "src/assets/branding/cw-lockup-dark.png",
            "D2 must review the artifact produced by D1.",
            "--expected-workflow-sha256", workflow_sha,
            "--expected-state-sha256", sha256_file(state_path),
            "--reason", "Reproduce a non-owner cross-phase review reference.",
            "--propose", "--json",
        )
        self.assertEqual(0, code, output)
        proposal_summary = json.loads(output)
        self.assertEqual("PENDING", proposal_summary["status"])
        self.assertEqual(workflow_before, workflow_path.read_bytes())
        self.assertEqual(state_before, state_path.read_bytes())

        code, output = self.invoke(
            "plan", "amend", "--proposal-id", proposal_summary["proposal_id"], "--json",
        )
        self.assertEqual(0, code, output)
        proposal = json.loads(output)
        self.assertEqual(3, proposal["schema_version"])
        self.assertEqual(
            [{
                "phase_id": "02-reviewer",
                "producer_phase_id": "01-producer",
                "path": "src/assets/branding/cw-lockup-dark.png",
                "justification": "D2 must review the artifact produced by D1.",
                "observed_sha256": None,
            }],
            proposal["future_artifact_review_paths"],
        )
        self.assertEqual(workflow_before, workflow_path.read_bytes())
        self.assertEqual(state_before, state_path.read_bytes())
