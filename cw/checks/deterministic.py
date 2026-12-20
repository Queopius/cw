from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from cw.checks.verification import VerificationExecutor
from cw.core.errors import CwError, ErrorCode
from cw.core.models import Phase, ValidationResult, Workflow
from cw.core.session import load_session, readiness_path
from cw.core.utils import atomic_json, load_json, safe_project_path


def load_readiness(root: Path, phase: Phase) -> dict[str, Any]:
    path = readiness_path(root)
    if not path.is_file() or path.is_symlink():
        raise CwError("Readiness manifest is missing", ErrorCode.SCHEMA_VALIDATION_ERROR, "Complete the phase and create .cw/runtime/READY_FOR_REVIEW.json")
    data = load_json(path)
    if not isinstance(data, dict):
        raise CwError("Readiness manifest must be an object", ErrorCode.SCHEMA_VALIDATION_ERROR)
    version = data.get("schema_version")
    if isinstance(version, bool) or version not in {1, 2}:
        message = (
            "Readiness manifest schema version is invalid"
            if version is None or isinstance(version, bool) or not isinstance(version, int)
            else "Readiness manifest schema version is unsupported"
        )
        raise CwError(message, ErrorCode.SCHEMA_VERSION_ERROR)
    allowed = {"schema_version", "session_id", "candidate_context", "phase", "status", "artifacts", "checks_executed", "verification_receipt"}
    if set(data) - allowed:
        raise CwError("Readiness manifest has unknown fields", ErrorCode.SCHEMA_VALIDATION_ERROR)
    if version == 1:
        if "candidate_context" in data or not isinstance(data.get("session_id"), str) or re.fullmatch(r"[0-9a-f]{32}", data["session_id"]) is None:
            raise CwError("Readiness session ID is invalid", ErrorCode.SCHEMA_VALIDATION_ERROR)
    elif not isinstance(data.get("candidate_context"), dict):
        raise CwError("Adopted-candidate readiness identity is invalid", ErrorCode.SCHEMA_VALIDATION_ERROR)
    elif set(data["candidate_context"]) != {
        "adoption_id", "receipt_reference", "receipt_sha256", "inventory_sha256",
        "candidate_inventory_sha256",
    }:
        raise CwError("Adopted-candidate readiness context fields are invalid", ErrorCode.SCHEMA_VALIDATION_ERROR)
    elif "session_id" in data and (
        not isinstance(data["session_id"], str)
        or re.fullmatch(r"[0-9a-f]{32}", data["session_id"]) is None
    ):
        raise CwError("Adopted-candidate readiness session ID is invalid", ErrorCode.SCHEMA_VALIDATION_ERROR)
    if data.get("phase") != phase.id or data.get("status") != "READY_FOR_REVIEW":
        raise CwError("Readiness manifest phase or status mismatch", ErrorCode.SCHEMA_VALIDATION_ERROR)
    artifacts = data.get("artifacts")
    checks = data.get("checks_executed")
    if not isinstance(artifacts, list) or not all(isinstance(v, str) for v in artifacts):
        raise CwError("Readiness artifacts must be a string list", ErrorCode.SCHEMA_VALIDATION_ERROR)
    if len(artifacts) != len(set(artifacts)):
        raise CwError("Readiness artifacts contain duplicates", ErrorCode.SCHEMA_VALIDATION_ERROR)
    if set(artifacts) - set(phase.artifacts):
        raise CwError("Readiness contains unknown artifacts", ErrorCode.SCHEMA_VALIDATION_ERROR)
    if not isinstance(checks, list):
        raise CwError("checks_executed must be a list", ErrorCode.SCHEMA_VALIDATION_ERROR)
    approved_commands = {item.command for item in phase.required_commands}
    for item in checks:
        if not isinstance(item, dict) or set(item) - {"command", "exit_code"}:
            raise CwError("Invalid readiness check entry", ErrorCode.SCHEMA_VALIDATION_ERROR)
        if item.get("command") not in approved_commands:
            raise CwError("Readiness contains an arbitrary command", ErrorCode.SCHEMA_VALIDATION_ERROR)
        if not isinstance(item.get("exit_code"), int):
            raise CwError("Readiness check exit code is invalid", ErrorCode.SCHEMA_VALIDATION_ERROR)
    for artifact in artifacts:
        safe_project_path(root, artifact, must_exist=True)
    if version == 2:
        from cw.core.artifact_adoption import validate_candidate_context
        from cw.core.state import load_state
        from cw.core.workflow import load_workflow

        workflow = load_workflow(root)
        state = load_state(root)
        try:
            current_phase = workflow.phase(phase.id)
        except KeyError as exc:
            raise CwError("Adopted readiness phase is not in the active plan", ErrorCode.INTEGRITY_ERROR) from exc
        validate_candidate_context(
            root, workflow, state, current_phase, data["candidate_context"],
            session_id=data.get("session_id"),
        )
    receipt = data.get("verification_receipt")
    if receipt is not None and (
        not isinstance(receipt, dict)
        or set(receipt) != {"reference", "sha256", "digest", "receipt_id"}
        or not all(isinstance(value, str) and value for value in receipt.values())
    ):
        raise CwError("Readiness verification receipt reference is invalid", ErrorCode.SCHEMA_VALIDATION_ERROR)
    return data


def inspect_completed_work(root: Path, workflow: Workflow, phase: Phase) -> ValidationResult:
    """Validate implemented work without trusting or requiring a readiness manifest."""
    return VerificationExecutor().execute(root, workflow, phase)


def regenerate_adopted_readiness(
    root: Path, workflow: Workflow, state: dict[str, Any], phase: Phase,
    validation: ValidationResult, candidate: dict[str, Any],
) -> dict[str, Any]:
    if not validation.passed or validation.receipt is None:
        raise CwError("Adopted candidate has no successful deterministic validation", ErrorCode.INVALID_STATE)
    from cw.core.artifact_adoption import (
        _adoption_content_reference_ids,
        active_candidate,
        build_candidate_inventory,
        candidate_context,
    )

    current = active_candidate(root, workflow, state, phase)
    if current is None or current.get("receipt_sha256") != candidate.get("receipt_sha256"):
        raise CwError("Adopted candidate changed during readiness recovery", ErrorCode.OPERATION_CONFLICT)
    manifest = {
        "schema_version": 2,
        **({"session_id": session["session_id"]} if (session := load_session(root, workflow, phase)) is not None else {}),
        "candidate_context": candidate_context(
            current,
            build_candidate_inventory(
                root, workflow, state, phase,
                content_reference_ids=_adoption_content_reference_ids(root, current),
            )["inventory_sha256"],
        ),
        "phase": phase.id,
        "status": "READY_FOR_REVIEW",
        "artifacts": list(phase.artifacts),
        "checks_executed": [
            {"command": check["command"], "exit_code": check["exit_code"]}
            for check in validation.checks if check.get("name") == "Required command"
        ],
        "verification_receipt": validation.receipt,
    }
    atomic_json(readiness_path(root), manifest)
    return manifest


def validate_phase(root: Path, workflow: Workflow, phase: Phase) -> ValidationResult:
    result = ValidationResult(passed=False)
    try:
        readiness = readiness_path(root)
        adopted_candidate = None
        if readiness.is_file() and not readiness.is_symlink():
            manifest = load_readiness(root, phase)
            if manifest["schema_version"] == 1:
                session = load_session(root, workflow, phase)
                if session is None:
                    raise CwError("Readiness manifest has no active implementer session", ErrorCode.SCHEMA_VALIDATION_ERROR)
                if manifest["session_id"] != session["session_id"]:
                    raise CwError("Readiness manifest does not belong to the active implementer session", ErrorCode.SCHEMA_VALIDATION_ERROR)
            else:
                from cw.core.artifact_adoption import validate_candidate_context
                from cw.core.state import load_state

                adopted_candidate = validate_candidate_context(
                    root, workflow, load_state(root), phase, manifest["candidate_context"],
                    session_id=manifest.get("session_id"),
                )
        else:
            from cw.core.artifact_adoption import active_candidate, candidate_context
            from cw.core.state import load_state

            adopted_candidate = active_candidate(root, workflow, load_state(root), phase)
            if adopted_candidate is None:
                raise CwError("Readiness manifest is missing", ErrorCode.SCHEMA_VALIDATION_ERROR, "Complete or adopt the current phase before validating.")
            if adopted_candidate["compatibility"] != "COMPATIBLE":
                raise CwError(
                    "Partial candidate must complete its missing artifacts before validation",
                    ErrorCode.INVALID_STATE,
                    "Run: cw start to continue focused implementation.",
                    details=", ".join(_missing_candidate_artifacts(root, adopted_candidate)),
                )
            manifest = {
                "schema_version": 2,
                "candidate_context": candidate_context(adopted_candidate),
                "phase": phase.id,
                "status": "READY_FOR_REVIEW",
                "artifacts": list(phase.artifacts),
                "checks_executed": [],
            }
        result.checks.append({"name": "Manifest", "status": "passed"})
        required = set(phase.artifacts)
        declared = set(manifest["artifacts"])
        missing = required - declared
        if missing:
            raise CwError(f"Required artifacts are not declared: {', '.join(sorted(missing))}", ErrorCode.SCHEMA_VALIDATION_ERROR)
        # Persisted receipts are evidence only. Regenerate verification unless
        # an independent in-memory expectation is available.
        # Establish existence before commands, recheck dependency gates after
        # commands, and bind final file bytes into the semantic review.
        verified = VerificationExecutor().execute(root, workflow, phase)
        result.checks.extend(verified.checks)
        result.artifact_hashes = verified.artifact_hashes
        result.error_code = verified.error_code
        result.receipt = verified.receipt
        result.receipt_payload = verified.receipt_payload
        result.passed = verified.passed
        if not verified.passed:
            result.errors.extend(verified.errors)
        elif verified.receipt is not None:
            if adopted_candidate is not None:
                from cw.core.artifact_adoption import validate_candidate_context
                from cw.core.state import load_state

                validate_candidate_context(
                    root, workflow, load_state(root), phase,
                    manifest["candidate_context"],
                    session_id=manifest.get("session_id"),
                )
            manifest["verification_receipt"] = verified.receipt
            atomic_json(readiness_path(root), manifest)
    except CwError as exc:
        message = str(exc)
        result.errors.append(message)
        result.checks.append({"name": "Validation", "status": "failed", "detail": message})
    return result


def _missing_candidate_artifacts(root: Path, receipt: dict[str, Any]) -> list[str]:
    from cw.core.artifact_adoption import proposal_for_receipt

    return list(proposal_for_receipt(root, receipt)["missing_artifacts"])
