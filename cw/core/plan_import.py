from __future__ import annotations

import copy
import hashlib
import json
import os
import stat
from pathlib import Path
from typing import Any

from cw import __version__
from cw.core.errors import CwError, ErrorCode
from cw.core.models import PlanStatus, Workflow, WorkflowState
from cw.core.state import bind_plan, save_state, transition
from cw.core.utils import (
    atomic_json_new,
    atomic_write_bytes,
    safe_project_path,
    sha256_bytes,
    sha256_file,
    utc_now,
)
from cw.core.workflow import (
    workflow_document_from_text,
    workflow_from_document,
    workflow_hash,
    write_workflow,
)
from cw.planning.planner import Planner

MAX_IMPORT_BYTES = 1_048_576
MAX_IMPORT_PHASES = 200
_IMPORT_RECEIPTS = ".cw/plan-imports"


def _read_import_file(root: Path, reference: str) -> tuple[dict[str, Any], str]:
    path = safe_project_path(root, reference, must_exist=True)
    if path.is_symlink():
        raise CwError("Imported plan file cannot be a symlink", ErrorCode.SCHEMA_VALIDATION_ERROR)
    try:
        before = path.lstat()
    except OSError as exc:
        raise CwError("Imported plan file is unavailable", ErrorCode.SCHEMA_VALIDATION_ERROR) from exc
    if not stat.S_ISREG(before.st_mode) or before.st_size > MAX_IMPORT_BYTES:
        raise CwError("Imported plan must be a regular file no larger than 1 MiB", ErrorCode.SCHEMA_VALIDATION_ERROR)
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise CwError("Imported plan file could not be opened safely", ErrorCode.SCHEMA_VALIDATION_ERROR) from exc
    try:
        opened = os.fstat(descriptor)
        if not stat.S_ISREG(opened.st_mode) or (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
            raise CwError("Imported plan file identity changed", ErrorCode.INTEGRITY_ERROR)
        chunks: list[bytes] = []
        size = 0
        while True:
            block = os.read(descriptor, min(65_536, MAX_IMPORT_BYTES + 1 - size))
            if not block:
                break
            chunks.append(block)
            size += len(block)
            if size > MAX_IMPORT_BYTES:
                raise CwError("Imported plan exceeds the 1 MiB limit", ErrorCode.SCHEMA_VALIDATION_ERROR)
        after = os.fstat(descriptor)
        if (after.st_dev, after.st_ino, after.st_size) != (opened.st_dev, opened.st_ino, size):
            raise CwError("Imported plan changed while it was read", ErrorCode.INTEGRITY_ERROR)
    finally:
        os.close(descriptor)
    raw = b"".join(chunks)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CwError("Imported plan is not UTF-8", ErrorCode.SCHEMA_VALIDATION_ERROR) from exc
    return workflow_document_from_text(text), hashlib.sha256(raw).hexdigest()


def _string_list(value: Any, label: str, *, nonempty: bool = False, limit: int = 200) -> None:
    if (
        not isinstance(value, list) or len(value) > limit
        or (nonempty and not value)
        or any(not isinstance(item, str) or not item for item in value)
    ):
        raise CwError(f"Imported plan {label} is invalid", ErrorCode.SCHEMA_VALIDATION_ERROR)


def _validate_document_shape(document: dict[str, Any], project_id: str) -> None:
    allowed_top = {
        "schema_version", "workflow", "settings", "reviewer", "planning",
        "completion_target", "phases", "preflight",
    }
    if set(document) - allowed_top or not {"schema_version", "workflow", "phases"}.issubset(document):
        raise CwError("Imported plan has unsupported or missing top-level fields", ErrorCode.SCHEMA_VALIDATION_ERROR)
    meta = document.get("workflow")
    if not isinstance(meta, dict) or set(meta) != {"id", "repository", "version", "status", "goal"}:
        raise CwError("Imported plan workflow identity fields are invalid", ErrorCode.SCHEMA_VALIDATION_ERROR)
    if (
        meta.get("id") != project_id or meta.get("repository") != project_id
        or isinstance(meta.get("version"), bool) or not isinstance(meta.get("version"), int) or meta["version"] < 1
        or meta.get("status") != PlanStatus.PROPOSED.value
        or not isinstance(meta.get("goal"), str) or not meta["goal"].strip()
    ):
        raise CwError("Imported plan must match this project and have status PROPOSED", ErrorCode.SCHEMA_VALIDATION_ERROR)
    settings = document.get("settings", {})
    if not isinstance(settings, dict) or set(settings) - {"max_review_attempts", "command_timeout_seconds"}:
        raise CwError("Imported plan settings are unsupported", ErrorCode.SCHEMA_VALIDATION_ERROR)
    for key in ("max_review_attempts", "command_timeout_seconds"):
        value = settings.get(key)
        if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 1):
            raise CwError(f"Imported plan setting {key} must be a positive integer", ErrorCode.SCHEMA_VALIDATION_ERROR)
    reviewer = document.get("reviewer", {})
    if not isinstance(reviewer, dict) or set(reviewer) - {"command", "timeout_seconds", "sandbox"}:
        raise CwError("Imported plan reviewer configuration is unsupported", ErrorCode.SCHEMA_VALIDATION_ERROR)
    if reviewer and (
        reviewer.get("command", "codex") != "codex"
        or reviewer.get("sandbox", "read-only") != "read-only"
        or isinstance(reviewer.get("timeout_seconds", 1200), bool)
        or not isinstance(reviewer.get("timeout_seconds", 1200), int)
        or reviewer.get("timeout_seconds", 1200) < 1
    ):
        raise CwError("Imported plan reviewer must use Codex with the read-only sandbox and a positive timeout", ErrorCode.SCHEMA_VALIDATION_ERROR)
    planning = document.get("planning")
    if planning is not None:
        if not isinstance(planning, dict) or set(planning) - {"backend", "stacks", "evidence"}:
            raise CwError("Imported plan provenance metadata is invalid", ErrorCode.SCHEMA_VALIDATION_ERROR)
        for key in ("stacks", "evidence"):
            if key in planning:
                _string_list(planning[key], f"planning.{key}")
    phases = document.get("phases")
    if not isinstance(phases, list) or not 1 <= len(phases) <= MAX_IMPORT_PHASES:
        raise CwError("Imported plan must contain 1 to 200 phases", ErrorCode.SCHEMA_VALIDATION_ERROR)
    expected = {
        "id", "name", "objective", "depends_on", "artifacts", "review_paths", "required_commands",
        "acceptance_criteria", "blocking_criteria", "requires_human_approval",
    }
    optional = {"required_integrations", "expected_evidence", "completion_requirements"}
    projected: list[dict[str, Any]] = []
    for index, phase in enumerate(phases):
        if not isinstance(phase, dict) or not expected.issubset(phase) or set(phase) - expected - optional:
            raise CwError(f"Imported plan phase {index + 1} has unsupported or missing fields", ErrorCode.SCHEMA_VALIDATION_ERROR)
        if not all(isinstance(phase[key], str) for key in ("id", "name", "objective")):
            raise CwError(f"Imported plan phase {index + 1} text fields are invalid", ErrorCode.SCHEMA_VALIDATION_ERROR)
        if isinstance(phase["requires_human_approval"], bool) is False:
            raise CwError(f"Imported plan phase {phase['id']} approval flag must be boolean", ErrorCode.SCHEMA_VALIDATION_ERROR)
        for key, nonempty in (("depends_on", False), ("artifacts", True), ("review_paths", True), ("blocking_criteria", False)):
            _string_list(phase[key], f"phase {phase['id']} {key}", nonempty=nonempty)
        if not isinstance(phase["required_commands"], list) or len(phase["required_commands"]) > 200:
            raise CwError(f"Imported plan phase {phase['id']} required_commands is invalid", ErrorCode.SCHEMA_VALIDATION_ERROR)
        for command in phase["required_commands"]:
            if not isinstance(command, dict) or set(command) - {"command", "timeout_seconds"} or not isinstance(command.get("command"), str):
                raise CwError(f"Imported plan phase {phase['id']} required command is invalid", ErrorCode.SCHEMA_VALIDATION_ERROR)
            if "timeout_seconds" in command and (
                isinstance(command["timeout_seconds"], bool)
                or not isinstance(command["timeout_seconds"], int)
                or command["timeout_seconds"] < 1
            ):
                raise CwError(f"Imported plan phase {phase['id']} command timeout is invalid", ErrorCode.SCHEMA_VALIDATION_ERROR)
        criteria = phase["acceptance_criteria"]
        if not isinstance(criteria, list) or not criteria or len(criteria) > 200:
            raise CwError(f"Imported plan phase {phase['id']} acceptance_criteria is invalid", ErrorCode.SCHEMA_VALIDATION_ERROR)
        for key in optional:
            if key in phase:
                _string_list(phase[key], f"phase {phase['id']} {key}")
        projected.append({key: value for key, value in phase.items() if key in expected})
    target = document.get("completion_target")
    if target is not None:
        Planner._validate_contract_shape(target, meta["goal"])
    Planner._validate_backend_shape(projected)


def import_plan(
    root: Path,
    project_id: str,
    source_reference: str,
    state: dict[str, Any],
    current_workflow: Workflow,
    *,
    expected_state_sha256: str,
    expected_workflow_sha256: str,
) -> dict[str, Any]:
    if (
        current_workflow.status != PlanStatus.NOT_CREATED.value
        or state.get("status") not in {WorkflowState.INITIALIZED.value, WorkflowState.UNINITIALIZED.value}
        or current_workflow.phases
    ):
        raise CwError("A structured plan can only be imported before any plan is created", ErrorCode.INVALID_STATE)
    state_path = root / ".cw" / "state.json"
    workflow_path = root / ".codex" / "workflow" / "phases.yaml"
    if sha256_file(state_path) != expected_state_sha256 or workflow_hash(workflow_path) != expected_workflow_sha256:
        raise CwError("Project state changed before plan import", ErrorCode.OPERATION_CONFLICT)
    document, source_sha256 = _read_import_file(root, source_reference)
    _validate_document_shape(document, project_id)
    imported = workflow_from_document(root, document)
    if imported.status != PlanStatus.PROPOSED.value or imported.id != project_id:
        raise CwError("Imported plan must be a PROPOSED plan for this project", ErrorCode.SCHEMA_VALIDATION_ERROR)
    Planner().validate_plan(root, document)
    canonical_workflow_sha256 = sha256_bytes(
        (json.dumps(document, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    )
    receipt_id = f"pi-{source_sha256}"
    receipt_reference = f"{_IMPORT_RECEIPTS}/{receipt_id}.json"
    metadata_root = root / ".cw"
    receipt_dir = metadata_root / "plan-imports"
    if metadata_root.is_symlink() or not metadata_root.is_dir():
        raise CwError("Plan import metadata directory is unsafe", ErrorCode.INTEGRITY_ERROR)
    if receipt_dir.is_symlink():
        raise CwError("Plan import receipt directory cannot be a symlink", ErrorCode.INTEGRITY_ERROR)
    try:
        receipt_dir.mkdir(mode=0o700)
    except FileExistsError:
        pass
    except OSError as exc:
        raise CwError("Plan import receipt directory is unavailable", ErrorCode.INTEGRITY_ERROR) from exc
    try:
        if not receipt_dir.is_dir():
            raise CwError("Plan import receipt path is not a directory", ErrorCode.INTEGRITY_ERROR)
        receipt_dir.resolve(strict=True).relative_to(root.resolve(strict=True))
    except (OSError, ValueError) as exc:
        raise CwError("Plan import receipt directory escapes the repository", ErrorCode.INTEGRITY_ERROR) from exc
    receipt_path = root / receipt_reference
    if receipt_path.exists() or receipt_path.is_symlink():
        raise CwError("This exact plan source was already imported", ErrorCode.OPERATION_CONFLICT)
    receipt = {
        "schema_version": 1,
        "kind": "cw_plan_import",
        "receipt_id": receipt_id,
        "project_id": project_id,
        "source_reference": source_reference,
        "source_sha256": f"sha256:{source_sha256}",
        "workflow_sha256": canonical_workflow_sha256,
        "status": PlanStatus.PROPOSED.value,
        "imported_at": utc_now(),
        "cw_version": __version__,
    }
    old_workflow = workflow_path.read_bytes()
    old_state = state_path.read_bytes()
    receipt_created = False
    try:
        document_to_write = copy.deepcopy(document)
        write_workflow(workflow_path, document_to_write)
        actual_workflow_hash = workflow_hash(workflow_path)
        if actual_workflow_hash != canonical_workflow_sha256:
            raise CwError("Canonical imported plan hash did not match its provenance", ErrorCode.INTEGRITY_ERROR)
        bind_plan(root, state, imported)
        state["plan_import"] = {"reference": receipt_reference, "source_sha256": f"sha256:{source_sha256}"}
        transition(root, state, WorkflowState.PLANNING)
        transition(root, state, WorkflowState.PLAN_PROPOSED)
        atomic_json_new(receipt_path, receipt)
        receipt_created = True
        receipt_digest = sha256_file(receipt_path)
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["plan_import"]["receipt_sha256"] = f"sha256:{receipt_digest}"
        save_state(root, state)
    except BaseException:
        atomic_write_bytes(workflow_path, old_workflow)
        atomic_write_bytes(state_path, old_state)
        if receipt_created:
            receipt_path.unlink(missing_ok=True)
        raise
    return {
        "status": PlanStatus.PROPOSED.value,
        "workflow": imported.id,
        "phase_count": len(imported.phases),
        "source_sha256": f"sha256:{source_sha256}",
        "workflow_sha256": canonical_workflow_sha256,
        "provenance_receipt": receipt_reference,
        "approval_required": True,
    }
