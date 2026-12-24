from __future__ import annotations

import hashlib
import json
import platform
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from cw.preflight.adapters import adapter_for

from .errors import CwError, ErrorCode
from .workflow import load_workflow_snapshot

POLICY_SCHEMA = "cw.preflight.policy.v1"
RESULT_SCHEMA = "cw.preflight.v1"
OPERATIONS = frozenset({"start", "validate", "review"})
ENFORCEMENTS = frozenset({"required", "recommended"})
_REQUIREMENT_ID = re.compile(r"[a-z][a-z0-9._-]{0,63}")
_MAX_REQUIREMENTS = 64


def _invalid(message: str, details: str | None = None) -> CwError:
    return CwError(message, ErrorCode.SCHEMA_VALIDATION_ERROR, details=details)


def _canonical_json(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def validate_policy(policy: Any, phase_ids: set[str]) -> None:
    if policy is None:
        return
    if not isinstance(policy, dict) or set(policy) != {"schema", "requirements"}:
        raise _invalid("Preflight policy fields are invalid")
    if policy.get("schema") != POLICY_SCHEMA:
        raise _invalid("Preflight policy schema is unsupported")
    requirements = policy.get("requirements")
    if (
        not isinstance(requirements, list)
        or not requirements
        or len(requirements) > _MAX_REQUIREMENTS
    ):
        raise _invalid(
            f"Preflight policy must contain between 1 and {_MAX_REQUIREMENTS} requirements"
        )
    identifiers: set[str] = set()
    for requirement in requirements:
        if not isinstance(requirement, dict) or set(requirement) != {
            "id",
            "target",
            "operations",
            "enforcement",
            "probe",
        }:
            raise _invalid("Preflight requirement fields are invalid")
        identifier = requirement.get("id")
        if (
            not isinstance(identifier, str)
            or not _REQUIREMENT_ID.fullmatch(identifier)
            or identifier in identifiers
        ):
            raise _invalid(
                "Preflight requirement IDs must be unique lowercase identifiers"
            )
        identifiers.add(identifier)
        target = requirement.get("target")
        if (
            not isinstance(target, dict)
            or not isinstance(target.get("scope"), str)
            or target.get("scope") not in {"project", "phase"}
        ):
            raise _invalid(f"Preflight target is invalid for {identifier}")
        if target.get("scope") == "project":
            if set(target) != {"scope"}:
                raise _invalid(
                    f"Project preflight target has phase fields: {identifier}"
                )
        elif (
            set(target) != {"scope", "phase_id"}
            or not isinstance(target.get("phase_id"), str)
            or target.get("phase_id") not in phase_ids
        ):
            raise _invalid(
                f"Preflight target references an unknown phase: {identifier}"
            )
        operations = requirement.get("operations")
        if (
            not isinstance(operations, list)
            or not operations
            or not all(isinstance(item, str) for item in operations)
            or len(operations) != len(set(operations))
            or any(item not in OPERATIONS for item in operations)
        ):
            raise _invalid(f"Preflight operations are invalid for {identifier}")
        if (
            not isinstance(requirement.get("enforcement"), str)
            or requirement.get("enforcement") not in ENFORCEMENTS
        ):
            raise _invalid(f"Preflight enforcement is invalid for {identifier}")
        probe = requirement.get("probe")
        if not isinstance(probe, dict):
            raise _invalid(f"Preflight probe is invalid for {identifier}")
        probe_type = probe.get("type")
        if not isinstance(probe_type, str):
            raise _invalid(f"Preflight probe type is invalid for {identifier}")
        adapter = adapter_for(probe_type)
        if adapter is None:
            raise _invalid(f"Preflight probe type is unsupported for {identifier}")
        adapter.validate(probe)


def evaluate_preflight(
    root: Path,
    workflow: Any,
    *,
    operation: str,
    phase_id: str | None,
) -> dict[str, Any]:
    if operation not in OPERATIONS:
        raise CwError(
            "Preflight operation is unsupported", ErrorCode.USAGE_ERROR, exit_code=2
        )
    current, current_workflow_hash = load_workflow_snapshot(root)
    # Project context enriches these values from static local policy after
    # parsing the source plan. Compare the plan-backed contract, not those
    # context-derived values.
    context_fields = {"allow_network", "protected_paths", "human_gate_categories"}
    changed_fields = [
        name
        for name in workflow.__dataclass_fields__
        if name not in context_fields
        and getattr(current, name) != getattr(workflow, name)
    ]
    if changed_fields:
        raise CwError(
            "Workflow changed during preflight setup",
            ErrorCode.STALE_WORKFLOW_SHA,
            "Reload project status and rerun the operation.",
            details="Changed fields: " + ", ".join(changed_fields),
            exit_code=3,
        )
    policy = current.preflight
    requirements = [] if policy is None else policy["requirements"]
    applicable: list[dict[str, Any]] = []
    for requirement in requirements:
        target = requirement["target"]
        if target["scope"] == "phase" and target["phase_id"] != phase_id:
            continue
        if operation not in requirement["operations"]:
            continue
        applicable.append(requirement)
    if not applicable:
        _require_same_workflow_snapshot(root, current_workflow_hash)
        return {
            "schema": RESULT_SCHEMA,
            "workflow_id": workflow.id,
            "workflow_sha256": current_workflow_hash,
            "policy_sha256": None
            if policy is None
            else hashlib.sha256(_canonical_json(policy)).hexdigest(),
            "phase_id": phase_id,
            "operation": operation,
            "evaluated_at": datetime.now(timezone.utc)
            .isoformat()
            .replace("+00:00", "Z"),
            "environment": {
                "platform": platform.system().lower(),
                "architecture": platform.machine().lower(),
            },
            "status": "NOT_APPLICABLE",
            "operation_allowed": True,
            "authority_effect": "none",
            "deduplicated_probe_count": 0,
            "checks": [],
        }
    observed_by_probe: dict[bytes, dict[str, Any]] = {}
    checks: list[dict[str, Any]] = []
    for requirement in applicable:
        probe = requirement["probe"]
        key = _canonical_json(probe)
        result = observed_by_probe.get(key)
        if result is None:
            adapter = adapter_for(str(probe["type"]))
            if adapter is None:
                raise _invalid("Preflight probe adapter is unavailable")
            result = adapter.evaluate(probe)
            observed_by_probe[key] = result
        checks.append(
            {
                "id": requirement["id"],
                "scope": requirement["target"]["scope"],
                "phase_id": requirement["target"].get("phase_id"),
                "operations": list(requirement["operations"]),
                "enforcement": requirement["enforcement"],
                "probe": dict(probe),
                **result,
            }
        )
    # Bind the result to the exact plan bytes evaluated. A plan edit while a
    # version probe is running must not produce a report for mixed revisions.
    _require_same_workflow_snapshot(root, current_workflow_hash)
    required = [item for item in checks if item["enforcement"] == "required"]
    required_unknown = any(item["status"] == "UNKNOWN" for item in required)
    required_blocked = any(item["status"] == "BLOCKED" for item in required)
    status = (
        "BLOCKED" if required_blocked else "UNKNOWN" if required_unknown else "PASS"
    )
    return {
        "schema": RESULT_SCHEMA,
        "workflow_id": workflow.id,
        "workflow_sha256": current_workflow_hash,
        "policy_sha256": hashlib.sha256(_canonical_json(policy)).hexdigest(),
        "phase_id": phase_id,
        "operation": operation,
        "evaluated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "environment": {
            "platform": platform.system().lower(),
            "architecture": platform.machine().lower(),
        },
        "status": status,
        "operation_allowed": status in {"PASS", "NOT_APPLICABLE"},
        "authority_effect": "none",
        "deduplicated_probe_count": len(observed_by_probe),
        "checks": checks,
    }


def _require_same_workflow_snapshot(root: Path, expected_sha256: str) -> None:
    _, current_sha256 = load_workflow_snapshot(root)
    if current_sha256 != expected_sha256:
        raise CwError(
            "Workflow changed during preflight evaluation",
            ErrorCode.STALE_WORKFLOW_SHA,
            "Reload project status and rerun the operation.",
            details=f"Expected {expected_sha256}; observed {current_sha256}.",
            exit_code=3,
        )


def require_preflight(
    root: Path,
    workflow: Any,
    *,
    operation: str,
    phase_id: str | None,
) -> dict[str, Any]:
    report = evaluate_preflight(root, workflow, operation=operation, phase_id=phase_id)
    if not report["operation_allowed"]:
        raise CwError(
            "Required preflight checks are blocked or unknown",
            ErrorCode.PREFLIGHT_BLOCKED,
            f"Inspect: cw preflight --operation {operation}",
            details=json.dumps(report, sort_keys=True, ensure_ascii=False),
            exit_code=3,
        )
    return report
