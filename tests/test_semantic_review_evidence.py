from __future__ import annotations

import base64
import copy
import unittest
from dataclasses import FrozenInstanceError, replace

from cw.adapters.result import CodexResult
from cw.agents.reviewer import reviewer_prompt, run_review
from cw.checks.deterministic import load_readiness, validate_phase
from cw.checks.review_evidence import (
    MAX_ARTIFACT_BYTES,
    SemanticReviewEvidenceBundle,
    build_semantic_review_evidence_bundle,
)
from cw.checks.verification import validate_verification_receipt
from cw.core.errors import CwError, ErrorCode
from cw.core.models import (
    CompletionContract,
    CompletionRequirement,
    RequiredCommand,
)
from cw.core.utils import sha256_bytes, sha256_file
from tests.helpers import FakeAdapter, TempRepo, result


class CapturingAdapter:
    def __init__(self, payload: dict[str, object] | None = None) -> None:
        self.payload = payload or result()
        self.prompt: str | None = None
        self.calls = 0

    def run_reviewer(self, root, prompt, schema, timeout):
        self.calls += 1
        self.prompt = prompt
        return CodexResult(self.payload, "")


class SemanticReviewEvidenceBundleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = TempRepo()
        self.repo.artifact(content="first\r\nsecond\rthird\n")
        self.repo.ready()

    def tearDown(self) -> None:
        self.repo.close()

    def validated_materials(self):
        phase = self.repo.workflow.phases[0]
        validation = validate_phase(self.repo.root, self.repo.workflow, phase)
        self.assertTrue(validation.passed, validation.errors)
        self.assertIsNotNone(validation.receipt)
        reference = validation.receipt
        assert reference is not None
        receipt = validate_verification_receipt(
            self.repo.root,
            self.repo.workflow,
            phase,
            reference["reference"],
            reference["sha256"],
        )
        return phase, load_readiness(self.repo.root, phase), reference, receipt

    def bundle(self) -> SemanticReviewEvidenceBundle:
        phase, readiness, reference, receipt = self.validated_materials()
        return build_semantic_review_evidence_bundle(
            self.repo.root,
            self.repo.workflow,
            phase,
            readiness,
            reference,
            receipt,
        )

    def test_bundle_is_immutable_and_built_from_valid_readiness_and_receipt(self) -> None:
        bundle = self.bundle()
        payload = bundle.to_dict()

        self.assertEqual("cw.semantic-review-evidence.v1", payload["schema"])
        self.assertEqual("READY_FOR_REVIEW", payload["readiness"]["status"])
        self.assertEqual("PASSED", payload["deterministic_verification"]["result"])
        self.assertEqual(
            payload["verification_receipt"]["receipt_id"],
            payload["readiness"]["verification_receipt"]["receipt_id"],
        )
        self.assertEqual(
            sha256_bytes(bundle.canonical_json.encode("utf-8")), bundle.sha256
        )
        with self.assertRaises(FrozenInstanceError):
            bundle.sha256 = "sha256:" + "0" * 64  # type: ignore[misc]

    def test_declared_artifact_content_is_normalized_and_hash_verified(self) -> None:
        bundle = self.bundle().to_dict()
        artifact = bundle["artifacts"][0]

        self.assertEqual("docs/phase-1.md", artifact["path"])
        self.assertEqual("first\nsecond\nthird\n", artifact["content"])
        self.assertEqual(
            sha256_file(self.repo.root / "docs/phase-1.md"), artifact["sha256"]
        )
        self.assertEqual("line-endings-to-lf", artifact["text_normalization"])

    def test_supplemental_changed_file_is_bundled_and_citable(self) -> None:
        extra = self.repo.root / "docs" / "extra.md"
        extra.write_text("Additional reviewed context.\n", encoding="utf-8")
        phase, readiness, reference, receipt = self.validated_materials()

        bundle = build_semantic_review_evidence_bundle(
            self.repo.root,
            self.repo.workflow,
            phase,
            readiness,
            reference,
            receipt,
            observed_changes=[{
                "path": "docs/extra.md",
                "kind": "added",
                "sha256": sha256_file(extra),
            }],
        )

        payload = bundle.to_dict()
        self.assertEqual("Additional reviewed context.\n", payload["observed_changes"][0]["content"])
        self.assertIn("docs/extra.md", bundle.artifact_paths)

    def test_supplemental_non_utf8_file_is_losslessly_bundled_without_text_claims(self) -> None:
        extra = self.repo.root / "docs" / "icon.png"
        raw = b"\x89PNG\r\n\x1a\n\x00fixture-bytes\xff"
        extra.write_bytes(raw)
        phase, readiness, reference, receipt = self.validated_materials()

        bundle = build_semantic_review_evidence_bundle(
            self.repo.root,
            self.repo.workflow,
            phase,
            readiness,
            reference,
            receipt,
            observed_changes=[{
                "path": "docs/icon.png",
                "kind": "added",
                "sha256": sha256_file(extra),
            }],
        )

        payload = bundle.to_dict()
        self.assertEqual([], payload["observed_changes"])
        binary = payload["binary_observed_changes"][0]
        self.assertEqual("docs/icon.png", binary["path"])
        self.assertEqual("base64", binary["content_encoding"])
        self.assertEqual(len(raw), binary["size_bytes"])
        self.assertEqual(sha256_file(extra), binary["sha256"])
        self.assertEqual(raw, base64.b64decode(binary["content_base64"], validate=True))
        self.assertTrue(payload["binary_observed_change_content_format"]["content_is_lossless"])
        self.assertIn("docs/icon.png", bundle.artifact_paths)
        self.assertIn("not readable artifact text", reviewer_prompt(bundle))

    def test_non_utf8_supplemental_secret_like_bytes_are_rejected(self) -> None:
        extra = self.repo.root / "docs" / "icon.png"
        extra.write_bytes(b"\x89PNG\r\napi_key = local-private-value\xff")
        phase, readiness, reference, receipt = self.validated_materials()

        with self.assertRaises(CwError) as raised:
            build_semantic_review_evidence_bundle(
                self.repo.root,
                self.repo.workflow,
                phase,
                readiness,
                reference,
                receipt,
                observed_changes=[{
                    "path": "docs/icon.png",
                    "kind": "added",
                    "sha256": sha256_file(extra),
                }],
            )

        self.assertEqual(ErrorCode.REVIEW_EVIDENCE_UNAVAILABLE, raised.exception.code)
        self.assertIn("supplemental_content_requires_redaction", raised.exception.details)
        self.assertNotIn("local-private-value", raised.exception.details)

    def test_malformed_hierarchical_reference_fails_closed(self) -> None:
        extra = self.repo.root / "docs" / "extra.md"
        extra.write_text("Reviewed fixture content.\n", encoding="utf-8")
        phase, readiness, reference, receipt = self.validated_materials()
        candidate_reference = {
            "reference_id": "gcr-" + "a" * 64,
            "reference_record_sha256": "sha256:" + "a" * 64,
            "reference_receipt_sha256": "sha256:" + "b" * 64,
            "reference_sha256": "sha256:" + "c" * 64,
            "reference_manifest_sha256": "sha256:" + "d" * 64,
            "root_sha256": "sha256:" + "e" * 64,
            "vendor_path": "docs/vendor",
            "inventory_status": "COMPLETE",
            "file_count": 1,
            "comparison": [],
            "authorization": "EXACT_GOVERNED_REFERENCE",
            "authenticity": "NOT_ASSESSED",
            "provenance": "NOT_ASSESSED",
            "offline_closure": "UNKNOWN",
            "authority_effect": "none",
        }

        with self.assertRaises(CwError) as raised:
            build_semantic_review_evidence_bundle(
                self.repo.root,
                self.repo.workflow,
                phase,
                readiness,
                reference,
                receipt,
                observed_changes=[{
                    "path": "docs/extra.md",
                    "kind": "added",
                    "sha256": sha256_file(extra),
                }],
                candidate_content_references=[candidate_reference],
            )
        self.assertEqual(ErrorCode.REVIEW_EVIDENCE_UNAVAILABLE, raised.exception.code)

    def test_oversized_review_prompt_is_rejected_before_reviewer_or_state_transition(self) -> None:
        from unittest.mock import patch

        import cw.agents.reviewer as reviewer_module
        from cw.adapters.prompt_transport import MAX_PROMPT_BYTES
        from cw.core.state import load_state

        class NoCallAdapter:
            calls = 0

            def run_reviewer(self, root, prompt, schema, timeout):
                self.calls += 1
                raise AssertionError("oversized reviewer prompt reached an adapter")

        oversized = SemanticReviewEvidenceBundle(
            canonical_json="x" * MAX_PROMPT_BYTES,
            sha256="sha256:" + "a" * 64,
            artifact_paths=(),
        )
        adapter = NoCallAdapter()
        state_sha_before = sha256_file(self.repo.root / ".cw/state.json")

        with patch.object(reviewer_module, "build_semantic_review_evidence_bundle", return_value=oversized), \
             self.assertRaises(CwError) as raised:
            run_review(
                self.repo.root,
                self.repo.workflow,
                self.repo.workflow.phases[0],
                load_state(self.repo.root),
                adapter=adapter,
            )

        self.assertEqual(ErrorCode.REVIEWER_INFRASTRUCTURE_ERROR, raised.exception.code)
        self.assertEqual(0, adapter.calls)
        self.assertEqual(state_sha_before, sha256_file(self.repo.root / ".cw/state.json"))

    def test_supplemental_secret_like_content_blocks_review_without_leaking_value(self) -> None:
        extra = self.repo.root / "docs" / "extra.md"
        extra.write_text("api_key = local-private-value\n", encoding="utf-8")
        phase, readiness, reference, receipt = self.validated_materials()

        with self.assertRaises(CwError) as caught:
            build_semantic_review_evidence_bundle(
                self.repo.root,
                self.repo.workflow,
                phase,
                readiness,
                reference,
                receipt,
                observed_changes=[{
                    "path": "docs/extra.md",
                    "kind": "added",
                    "sha256": sha256_file(extra),
                }],
            )

        self.assertEqual(ErrorCode.REVIEW_EVIDENCE_UNAVAILABLE, caught.exception.code)
        self.assertIn("supplemental_content_requires_redaction", caught.exception.details)
        self.assertNotIn("local-private-value", caught.exception.details)

    def test_undeclared_file_is_excluded(self) -> None:
        private = self.repo.root / "docs/private-note.md"
        private.write_text("PRIVATE-CONTENT-MUST-NOT-LEAK", encoding="utf-8")

        serialized = self.bundle().canonical_json

        self.assertNotIn("private-note.md", serialized)
        self.assertNotIn("PRIVATE-CONTENT-MUST-NOT-LEAK", serialized)

    def test_traversal_is_rejected(self) -> None:
        _, readiness, reference, receipt = self.validated_materials()
        phase = replace(self.repo.workflow.phases[0], artifacts=("../private.md",))
        workflow = replace(
            self.repo.workflow, phases=(phase, *self.repo.workflow.phases[1:])
        )
        readiness = copy.deepcopy(readiness)
        receipt = copy.deepcopy(receipt)
        readiness["artifacts"] = ["../private.md"]
        receipt["artifact_identities"] = {
            "../private.md": "sha256:" + "0" * 64
        }

        with self.assertRaises(CwError) as raised:
            build_semantic_review_evidence_bundle(
                self.repo.root, workflow, phase, readiness, reference, receipt
            )

        self.assertEqual(ErrorCode.REVIEW_EVIDENCE_UNAVAILABLE, raised.exception.code)
        self.assertIn("unsafe_relative_path", raised.exception.details or "")

    def test_external_symlink_is_rejected(self) -> None:
        _, readiness, reference, receipt = self.validated_materials()
        outside = self.repo.root.parent / "outside-private.md"
        outside.write_text("outside", encoding="utf-8")
        link = self.repo.root / "docs/external.md"
        link.symlink_to(outside)
        phase = replace(self.repo.workflow.phases[0], artifacts=("docs/external.md",))
        workflow = replace(
            self.repo.workflow, phases=(phase, *self.repo.workflow.phases[1:])
        )
        readiness = copy.deepcopy(readiness)
        receipt = copy.deepcopy(receipt)
        readiness["artifacts"] = ["docs/external.md"]
        receipt["artifact_identities"] = {
            "docs/external.md": sha256_file(outside)
        }

        with self.assertRaises(CwError) as raised:
            build_semantic_review_evidence_bundle(
                self.repo.root, workflow, phase, readiness, reference, receipt
            )

        self.assertEqual(ErrorCode.REVIEW_EVIDENCE_UNAVAILABLE, raised.exception.code)
        self.assertIn("missing_or_outside_project", raised.exception.details or "")

    def test_hash_mismatch_is_rejected(self) -> None:
        phase, readiness, reference, receipt = self.validated_materials()
        receipt = copy.deepcopy(receipt)
        receipt["artifact_identities"][phase.artifacts[0]] = "sha256:" + "0" * 64

        with self.assertRaises(CwError) as raised:
            build_semantic_review_evidence_bundle(
                self.repo.root,
                self.repo.workflow,
                phase,
                readiness,
                reference,
                receipt,
            )

        self.assertEqual(ErrorCode.REVIEW_EVIDENCE_UNAVAILABLE, raised.exception.code)
        self.assertIn("hash_mismatch", raised.exception.details or "")

    def test_oversized_artifact_fails_closed_before_reviewer(self) -> None:
        self.repo.artifact(content="x" * (MAX_ARTIFACT_BYTES + 1))
        adapter = CapturingAdapter()

        with self.assertRaises(CwError) as raised:
            run_review(
                self.repo.root,
                self.repo.workflow,
                self.repo.workflow.phases[0],
                self.repo.state(),
                adapter,
            )

        self.assertEqual(ErrorCode.REVIEW_EVIDENCE_UNAVAILABLE, raised.exception.code)
        self.assertEqual(0, adapter.calls)
        self.assertEqual(0, self.repo.state()["attempt"])

    def test_prompt_contains_criteria_artifacts_commands_and_completion_contract(self) -> None:
        phase, readiness, reference, receipt = self.validated_materials()
        command = RequiredCommand("python -c pass", 30)
        phase = replace(
            phase,
            required_commands=(command,),
            required_integrations=("vercel",),
            expected_evidence=("A verified test report demonstrates the result",),
            completion_requirements=("DELIVERED",),
        )
        workflow = replace(
            self.repo.workflow,
            phases=(phase, *self.repo.workflow.phases[1:]),
            completion_target=CompletionContract(
                id="complete",
                name="Complete",
                description="All work is delivered",
                target_type="project",
                requirements=(
                    CompletionRequirement(
                        id="DELIVERED",
                        description="The phase is delivered",
                        evidence_expectations=("declared artifact",),
                    ),
                ),
            ),
        )
        readiness = copy.deepcopy(readiness)
        receipt = copy.deepcopy(receipt)
        readiness["checks_executed"] = [
            {"command": command.command, "exit_code": 0}
        ]
        receipt["commands"] = [
            {
                "index": 0,
                "command": command.command,
                "argv": ["python", "-c", "pass"],
                "cwd": ".",
                "timeout_seconds": 30,
                "exit_code": 0,
                "duration_ms": 1,
                "stdout_sha256": sha256_bytes(b""),
                "stderr_sha256": sha256_bytes(b""),
            }
        ]
        bundle = build_semantic_review_evidence_bundle(
            self.repo.root, workflow, phase, readiness, reference, receipt
        )

        prompt = reviewer_prompt(bundle)

        self.assertIn("P1-001", prompt)
        self.assertIn("docs/phase-1.md", prompt)
        self.assertIn("A verified test report demonstrates the result", prompt)
        self.assertIn('"required_integrations":["vercel"]', prompt)
        self.assertIn('"exit_code":0', prompt)
        self.assertIn("DELIVERED", prompt)
        self.assertIn("NEVER calculate or recalculate hashes", prompt)
        self.assertIn("NEVER explore or read the filesystem", prompt)
        self.assertIn("judge acceptance only against that phase's acceptance", prompt)
        self.assertIn("never reject an earlier phase solely", prompt)

    def test_complete_bundle_allows_normal_semantic_flow_without_commands(self) -> None:
        adapter = CapturingAdapter()

        report = run_review(
            self.repo.root,
            self.repo.workflow,
            self.repo.workflow.phases[0],
            self.repo.state(),
            adapter,
        )

        self.assertEqual("APPROVE", report["decision"])
        self.assertEqual(1, report["attempt"])
        self.assertEqual(1, adapter.calls)
        self.assertIn("first\\nsecond\\nthird\\n", adapter.prompt or "")

    def test_private_artifact_content_is_not_in_public_failure_evidence(self) -> None:
        marker = "PRIVATE-ARTIFACT-CONTENT-93A7"
        self.repo.artifact(content=marker)
        error = CwError(
            "provider included private evidence",
            ErrorCode.REVIEWER_PROCESS_ERROR,
            details=f"provider diagnostic echoed {marker}",
        )

        with self.assertRaises(CwError) as raised:
            run_review(
                self.repo.root,
                self.repo.workflow,
                self.repo.workflow.phases[0],
                self.repo.state(),
                FakeAdapter(error=error),
            )

        state = self.repo.state()
        report = (self.repo.root / state["last_review"]).read_text(encoding="utf-8")
        self.assertNotIn(marker, raised.exception.message)
        self.assertNotIn(marker, raised.exception.details or "")
        self.assertNotIn(marker, state["last_error"])
        self.assertNotIn(marker, report)
        self.assertEqual(0, state["attempt"])


if __name__ == "__main__":
    unittest.main()
