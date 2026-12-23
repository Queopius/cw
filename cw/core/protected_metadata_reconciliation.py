from __future__ import annotations

import copy
import json
import re
import stat
from collections.abc import Callable
from pathlib import Path
from typing import Any

from cw import __version__

from .authorization import OperationContext, validate_authorization
from .errors import CwError, ErrorCode
from .initialize import backup_metadata
from .layout import safe_directory, safe_file, validate_tree
from .platform import fsync_directory
from .revisions import active_revision
from .schema import SCHEMA_VERSION
from .state import load_state, validate_state
from .utils import (
    atomic_json_new,
    atomic_write_bytes,
    load_json,
    sha256_bytes,
    sha256_file,
    utc_now,
)
from .workflow import load_workflow, workflow_hash

PROPOSALS = ".cw/protected-metadata-proposals"
RECEIPTS = ".cw/protected-metadata-reconciliations"
TRANSACTION = ".cw/runtime/protected-metadata-reconciliation-transaction.json"
AUTHORIZATION_ACTION = "protected_metadata.reconcile.apply"
PROPOSAL_ID = re.compile(r"pmr-[0-9a-f]{64}")
SHA256 = re.compile(r"sha256:[0-9a-f]{64}")
HEX_ID = re.compile(r"[0-9a-f]{64}")
_PROPOSAL_FIELDS = {
    "schema_version", "kind", "project_id", "repository_root_fingerprint", "workflow_id", "phase",
    "workflow_sha256", "state_sha256", "plan_revision_id", "plan_revision_sha256", "core_version",
    "entries", "effects", "reason", "created_at", "proposal_id", "proposal_sha256",
}
_RECEIPT_FIELDS = {
    "schema_version", "kind", "proposal_id", "proposal_sha256", "project_id",
    "repository_root_fingerprint", "workflow_id", "phase", "workflow_sha256",
    "plan_revision_id", "plan_revision_sha256", "metadata_sha256", "entries", "backup",
    "backup_sha256", "backup_state_sha256", "before_state_sha256", "authorization", "applied_at",
    "cw_version", "readiness_granted", "gate_created", "acceptance_granted", "completion_granted",
    "receipt_sha256",
}
_EVENT_FIELDS = {
    "timestamp", "phase", "action", "event_id", "proposal_id", "proposal_sha256", "receipt",
    "receipt_sha256", "metadata_sha256", "workflow_sha256", "plan_revision_id", "operation_id",
    "actor_id", "actor_origin", "authorization_nonce",
}
FailureInjector = Callable[[str], None]
PROTECTED_PATHS = (
    ".codex/hooks.json",
    ".codex/hooks/phase_gate.py",
    ".codex/prompts/reviewer.md",
    ".codex/schemas/phase-review.schema.json",
    ".codex/schemas/ready-for-review.schema.json",
    ".codex/workflow/phases.yaml",
)


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _digest(value: dict[str, Any], *, omit: tuple[str, ...] = ()) -> str:
    return sha256_bytes(_canonical({key: item for key, item in value.items() if key not in omit}))


def _read_protected_file(root: Path, relative: str) -> tuple[bytes, str]:
    path = safe_file(root / relative, relative, required=True)
    metadata = path.stat(follow_symlinks=False)
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1 or metadata.st_size > 4 * 1024 * 1024:
        raise CwError("Protected metadata is not a bounded, singly linked regular file", ErrorCode.INTEGRITY_ERROR, details=relative)
    content = path.read_bytes()
    return content, sha256_bytes(content)


def _metadata_entries(root: Path) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    from .initialize import managed_codex_assets

    workflow = load_workflow(root)
    state = load_state(root)
    validate_state(root, state, workflow)
    if workflow.id != workflow.repository:
        raise CwError("Protected workflow identity does not match the repository", ErrorCode.WORKFLOW_PROJECT_MISMATCH)
    if workflow.status != "APPROVED" or state.get("current_phase") is None:
        raise CwError("Protected metadata reconciliation requires an approved active workflow", ErrorCode.INVALID_STATE)
    revision_id, revision_sha = active_revision(root, state, workflow)
    if state.get("active_plan_revision") is None:
        raise CwError("Protected workflow has no explicit governed plan revision", ErrorCode.PLAN_REVISION_INVALID)
    from .audit import audit_history

    history_audit = audit_history(root, workflow, state)
    from .artifact_adoption import _project_identity

    project = _project_identity(root, workflow)
    generated = managed_codex_assets()
    entries: list[dict[str, Any]] = []
    for relative in PROTECTED_PATHS[:-1]:
        content, actual_sha = _read_protected_file(root, relative)
        expected = generated[relative]
        expected_sha = sha256_bytes(expected)
        if content != expected:
            raise CwError(
                "Protected metadata does not match the current trusted Core generator",
                ErrorCode.INTEGRITY_ERROR,
                "Preserve the file and recover it from a verified backup or trusted Core source before proposing reconciliation.",
                details=f"{relative}: expected {expected_sha}, observed {actual_sha}",
            )
        entries.append({
            "path": relative,
            "classification": "current_core_generator_equivalent",
            "historical_writer": "not_attested",
            "generator_version": __version__,
            "expected_sha256": expected_sha,
            "observed_sha256": actual_sha,
        })

    plan_relative = PROTECTED_PATHS[-1]
    _, plan_sha = _read_protected_file(root, plan_relative)
    if workflow_hash(root / plan_relative) != state.get("workflow_sha256"):
        raise CwError("Protected workflow bytes do not match the state binding", ErrorCode.OPERATION_CONFLICT)

    # A supported recovery backup is useful corroboration, but the active
    # workflow is trusted only because Core validates its explicit revision,
    # identity, and complete current history above.
    matching_backups: list[str] = []
    for event in state.get("history", []):
        if not isinstance(event, dict) or event.get("action") not in {
            "reopened", "rebaseline_recovery_applied", "session_disposition_applied",
        }:
            continue
        reference = event.get("backup")
        if not isinstance(reference, str) or not re.fullmatch(r"\.cw/backups/[A-Za-z0-9._-]+", reference):
            continue
        backup = root / reference
        plan = backup / "phases.yaml"
        if backup.is_symlink() or not backup.is_dir() or plan.is_symlink() or not plan.is_file():
            continue
        if sha256_file(plan) == plan_sha:
            matching_backups.append(reference)
    entries.append({
        "path": plan_relative,
        "classification": "active_governed_workflow",
        "historical_writer": "governed_revision_and_audited_backup",
        "plan_revision_id": revision_id,
        "plan_revision_sha256": revision_sha,
        "observed_sha256": plan_sha,
        "matching_governed_backups": sorted(set(matching_backups)),
        "history_events_verified": history_audit.get("events", 0),
        "plan_revisions_verified": history_audit.get("plan_revisions", 1),
    })
    return entries, {
        "project_id": project["project_id"],
        "repository_root_fingerprint": project["repository_root_fingerprint"],
        "workflow_id": workflow.id,
        "workflow_sha256": plan_sha,
        "phase": state.get("current_phase"),
        "state_sha256": sha256_file(root / ".cw/state.json"),
        "plan_revision_id": revision_id,
        "plan_revision_sha256": revision_sha,
    }


def _make_proposal(root: Path, reason: str, *, created_at: str | None = None) -> dict[str, Any]:
    if not isinstance(reason, str) or not reason.strip() or len(reason.encode("utf-8")) > 4096:
        raise CwError("Protected metadata reconciliation requires a bounded reason", ErrorCode.USAGE_ERROR, exit_code=2)
    entries, identity = _metadata_entries(root)
    body = {
        "schema_version": SCHEMA_VERSION,
        "kind": "protected_metadata_reconciliation_proposal",
        "project_id": identity["project_id"],
        "repository_root_fingerprint": identity["repository_root_fingerprint"],
        "workflow_id": identity["workflow_id"],
        "phase": identity["phase"],
        "workflow_sha256": identity["workflow_sha256"],
        "state_sha256": identity["state_sha256"],
        "plan_revision_id": identity["plan_revision_id"],
        "plan_revision_sha256": identity["plan_revision_sha256"],
        "core_version": __version__,
        "entries": entries,
        "effects": [
            "back up the exact CW metadata and six protected .codex files",
            "record the exact verified metadata hashes in CW history and a durable receipt",
            "preserve .codex bytes, current phase and status, existing history, readiness, gates, reviews, and Completion Contract decisions; append one reconciliation audit event",
            "grant no readiness, gate, acceptance, or completion result",
        ],
        "reason": reason.strip(),
        "created_at": created_at or utc_now(),
    }
    digest = _digest(body)
    return {**body, "proposal_id": "pmr-" + digest.removeprefix("sha256:"), "proposal_sha256": digest}


def _proposal_path(root: Path, identifier: str) -> Path:
    if not isinstance(identifier, str) or PROPOSAL_ID.fullmatch(identifier) is None:
        raise CwError("Protected metadata proposal identity is invalid", ErrorCode.USAGE_ERROR, exit_code=2)
    directory = safe_directory(root / PROPOSALS, PROPOSALS)
    return safe_file(directory / f"{identifier}.json", f"{PROPOSALS}/{identifier}.json", required=True)


def _validate_proposal(root: Path, identifier: str) -> dict[str, Any]:
    payload = load_json(_proposal_path(root, identifier))
    if (
        not isinstance(payload, dict)
        or set(payload) != _PROPOSAL_FIELDS
        or payload.get("schema_version") != SCHEMA_VERSION
        or payload.get("kind") != "protected_metadata_reconciliation_proposal"
        or payload.get("proposal_id") != identifier
        or payload.get("proposal_id") != "pmr-" + str(payload.get("proposal_sha256", "")).removeprefix("sha256:")
        or not isinstance(payload.get("proposal_sha256"), str)
        or SHA256.fullmatch(payload["proposal_sha256"]) is None
        or payload["proposal_sha256"] != _digest(payload, omit=("proposal_id", "proposal_sha256"))
        or not isinstance(payload.get("entries"), list)
        or [item.get("path") for item in payload["entries"] if isinstance(item, dict)] != list(PROTECTED_PATHS)
        or not isinstance(payload.get("repository_root_fingerprint"), str)
        or HEX_ID.fullmatch(payload["repository_root_fingerprint"]) is None
        or any(
            not isinstance(payload.get(key), str) or SHA256.fullmatch(payload[key]) is None
            for key in ("workflow_sha256", "state_sha256", "plan_revision_sha256")
        )
        or not isinstance(payload.get("plan_revision_id"), str)
        or re.fullmatch(r"pr-[0-9a-f]{64}", payload["plan_revision_id"]) is None
        or any(
            not isinstance(item, dict)
            or item.get("classification") != "current_core_generator_equivalent"
            or item.get("historical_writer") != "not_attested"
            or set(item) != {"path", "classification", "historical_writer", "generator_version", "expected_sha256", "observed_sha256"}
            or item.get("expected_sha256") != item.get("observed_sha256")
            or any(not isinstance(item.get(key), str) or SHA256.fullmatch(item[key]) is None for key in ("expected_sha256", "observed_sha256"))
            for item in payload["entries"][:-1]
        )
        or not isinstance(payload["entries"][-1], dict)
        or payload["entries"][-1].get("classification") != "active_governed_workflow"
        or set(payload["entries"][-1]) != {
            "path", "classification", "historical_writer", "plan_revision_id", "plan_revision_sha256", "observed_sha256",
            "matching_governed_backups", "history_events_verified", "plan_revisions_verified",
        }
        or payload["entries"][-1].get("historical_writer") != "governed_revision_and_audited_backup"
        or not isinstance(payload["entries"][-1].get("matching_governed_backups"), list)
        or any(
            not isinstance(value, str) or re.fullmatch(r"\.cw/backups/[A-Za-z0-9._-]+", value) is None
            for value in payload["entries"][-1]["matching_governed_backups"]
        )
        or any(
            isinstance(payload["entries"][-1].get(key), bool)
            or not isinstance(payload["entries"][-1].get(key), int)
            or payload["entries"][-1][key] < 0
            for key in ("history_events_verified", "plan_revisions_verified")
        )
        or any(
            not isinstance(payload["entries"][-1].get(key), str) or SHA256.fullmatch(payload["entries"][-1][key]) is None
            for key in ("plan_revision_sha256", "observed_sha256")
        )
        or not isinstance(payload.get("reason"), str)
        or not payload["reason"].strip()
    ):
        raise CwError("Protected metadata proposal integrity check failed", ErrorCode.INTEGRITY_ERROR)
    return payload


def _receipt_path(root: Path, identifier: str) -> Path:
    if PROPOSAL_ID.fullmatch(identifier) is None:
        raise CwError("Protected metadata receipt identity is invalid", ErrorCode.INTEGRITY_ERROR)
    directory = safe_directory(root / RECEIPTS, RECEIPTS)
    return safe_file(directory / f"{identifier}.json", f"{RECEIPTS}/{identifier}.json")


def _backup_protected_hashes(root: Path, backup: str, entries: list[dict[str, Any]]) -> bool:
    if not isinstance(backup, str) or re.fullmatch(r"\.cw/backups/[A-Za-z0-9._-]+", backup) is None:
        return False
    directory = root / backup
    if directory.is_symlink() or not directory.is_dir():
        return False
    for item in entries:
        relative = str(item.get("path", ""))
        archived = directory / "protected-codex" / relative.removeprefix(".codex/")
        if archived.is_symlink() or not archived.is_file() or sha256_file(archived) != item.get("observed_sha256"):
            return False
    return True


def _backup_digest(root: Path, backup: str) -> str:
    if not isinstance(backup, str) or re.fullmatch(r"\.cw/backups/[A-Za-z0-9._-]+", backup) is None:
        raise CwError("Protected metadata backup reference is invalid", ErrorCode.INTEGRITY_ERROR)
    directory = root / backup
    if directory.is_symlink() or not directory.is_dir():
        raise CwError("Protected metadata backup is unsafe", ErrorCode.INTEGRITY_ERROR)
    validate_tree(directory, "Protected metadata backup")
    records: list[tuple[str, str | None]] = []
    for path in sorted(directory.rglob("*")):
        relative = path.relative_to(directory).as_posix()
        records.append((f"{relative}/", None) if path.is_dir() else (relative, sha256_file(path)))
    return sha256_bytes(_canonical(records))


def _receipt_digest(receipt: dict[str, Any]) -> str:
    return _digest(receipt, omit=("receipt_sha256",))


def _validate_receipt(root: Path, identifier: str, expected_sha: str | None = None) -> dict[str, Any]:
    path = _receipt_path(root, identifier)
    payload = load_json(path)
    if not isinstance(payload, dict) or set(payload) != _RECEIPT_FIELDS or payload.get("kind") != "protected_metadata_reconciliation_receipt":
        raise CwError("Protected metadata reconciliation receipt is invalid", ErrorCode.INTEGRITY_ERROR)
    if (
        payload.get("proposal_id") != identifier
        or payload.get("receipt_sha256") != _receipt_digest(payload)
        or (expected_sha is not None and payload.get("receipt_sha256") != expected_sha)
        or payload.get("readiness_granted") is not False
        or payload.get("gate_created") is not False
        or payload.get("acceptance_granted") is not False
        or payload.get("completion_granted") is not False
        or not isinstance(payload.get("entries"), list)
        or [item.get("path") for item in payload["entries"] if isinstance(item, dict)] != list(PROTECTED_PATHS)
        or payload.get("backup_sha256") != _backup_digest(root, str(payload.get("backup", "")))
        or payload.get("backup_state_sha256") != payload.get("before_state_sha256")
        or sha256_file(root / str(payload.get("backup", "")) / "state.json") != payload.get("before_state_sha256")
        or not _backup_protected_hashes(root, str(payload.get("backup", "")), payload["entries"])
        or not isinstance(payload.get("authorization"), dict)
        or set(payload["authorization"]) != {
            "action", "resource_id", "operation_id", "actor_id", "actor_origin", "issued_at", "expires_at", "authorization_nonce",
        }
        or payload["authorization"].get("action") != AUTHORIZATION_ACTION
        or payload["authorization"].get("operation_id") != identifier
        or payload["authorization"].get("resource_id") != payload.get("proposal_sha256")
        or payload["authorization"].get("actor_origin") not in {"human_cli", "chatgpt_app", "codex_plugin"}
        or not isinstance(payload["authorization"].get("authorization_nonce"), str)
        or re.fullmatch(r"[0-9a-f]{32}", payload["authorization"]["authorization_nonce"]) is None
    ):
        raise CwError("Protected metadata reconciliation receipt does not match its backup", ErrorCode.INTEGRITY_ERROR)
    proposal = _validate_proposal(root, identifier)
    if payload.get("proposal_sha256") != proposal.get("proposal_sha256") or payload.get("entries") != proposal.get("entries"):
        raise CwError("Protected metadata receipt does not match its proposal", ErrorCode.INTEGRITY_ERROR)
    return payload


def validate_protected_metadata_event(root: Path, event: dict[str, Any]) -> dict[str, Any]:
    if set(event) != _EVENT_FIELDS:
        raise CwError("Protected metadata history event fields are invalid", ErrorCode.INTEGRITY_ERROR)
    identifier = event.get("proposal_id")
    proposal = _validate_proposal(root, identifier)
    receipt_reference = event.get("receipt")
    expected_reference = f"{RECEIPTS}/{identifier}.json"
    if receipt_reference != expected_reference:
        raise CwError("Protected metadata history receipt path is invalid", ErrorCode.INTEGRITY_ERROR)
    receipt = _validate_receipt(root, identifier, event.get("receipt_sha256"))
    if (
        event.get("action") != "protected_metadata_reconciled"
        or event.get("proposal_sha256") != proposal["proposal_sha256"]
        or event.get("phase") != proposal["phase"]
        or event.get("workflow_sha256") != proposal["workflow_sha256"]
        or event.get("plan_revision_id") != proposal["plan_revision_id"]
        or event.get("metadata_sha256") != receipt.get("metadata_sha256")
        or event.get("timestamp") != receipt.get("applied_at")
        or event.get("operation_id") != identifier
        or event.get("actor_id") != receipt.get("authorization", {}).get("actor_id")
        or event.get("actor_origin") != receipt.get("authorization", {}).get("actor_origin")
        or event.get("authorization_nonce") != receipt.get("authorization", {}).get("authorization_nonce")
        or event.get("event_id") != "pmre-" + sha256_bytes(_canonical({"proposal_id": identifier})).removeprefix("sha256:")
        or receipt.get("authorization", {}).get("action") != AUTHORIZATION_ACTION
        or receipt.get("authorization", {}).get("resource_id") != proposal["proposal_sha256"]
    ):
        raise CwError("Protected metadata history does not match its receipt", ErrorCode.INTEGRITY_ERROR)
    return receipt


def candidate_metadata_evidence(
    root: Path,
    identifier: str,
    workflow: Any,
    state: dict[str, Any],
    phase: Any,
) -> dict[str, Any]:
    event = next((
        item for item in reversed(state.get("history", []))
        if isinstance(item, dict)
        and item.get("action") == "protected_metadata_reconciled"
        and item.get("proposal_id") == identifier
    ), None)
    if not isinstance(event, dict):
        raise CwError("Protected metadata reconciliation is not present in workflow history", ErrorCode.INTEGRITY_ERROR)
    receipt = validate_protected_metadata_event(root, event)
    revision_id, revision_sha = active_revision(root, state, workflow)
    project = _project_identity_readonly(root, workflow)
    if (
        receipt.get("project_id") != project["project_id"]
        or receipt.get("repository_root_fingerprint") != project["repository_root_fingerprint"]
        or receipt.get("workflow_id") != workflow.id
        or receipt.get("phase") != phase.id
        or state.get("current_phase") != phase.id
        or receipt.get("workflow_sha256") != workflow_hash(root / ".codex/workflow/phases.yaml")
        or receipt.get("plan_revision_id") != revision_id
        or receipt.get("plan_revision_sha256") != revision_sha
    ):
        raise CwError("Protected metadata reconciliation is stale for this workflow revision", ErrorCode.OPERATION_CONFLICT)
    for item in receipt["entries"]:
        _, observed = _read_protected_file(root, str(item["path"]))
        if observed != item.get("observed_sha256"):
            raise CwError("Protected metadata changed after reconciliation", ErrorCode.OPERATION_CONFLICT, details=str(item["path"]))
    return {
        "reconciliation_id": identifier,
        "receipt_sha256": receipt["receipt_sha256"],
        "metadata_sha256": receipt["metadata_sha256"],
        "entries": [
            {
                "path": item["path"],
                "classification": item["classification"],
                "historical_writer": item["historical_writer"],
                "observed_sha256": item["observed_sha256"],
            }
            for item in receipt["entries"]
        ],
        "authority_effect": "inventory_only",
    }


def _project_identity_readonly(root: Path, workflow: Any) -> dict[str, str]:
    from .artifact_adoption import _project_identity

    return _project_identity(root, workflow)


def _check_quiescent(root: Path, workflow: Any, state: dict[str, Any]) -> None:
    from .artifact_adoption import _check_eligibility

    phase = workflow.phase(str(state.get("current_phase")))
    _check_eligibility(root, workflow, state, phase)
    for relative in (TRANSACTION, ".cw/runtime/plan-rebaseline-transaction.json", ".cw/runtime/plan-amend-transaction.json"):
        path = root / relative
        if path.exists() or path.is_symlink():
            raise CwError("Protected metadata reconciliation requires pending transactions to be recovered", ErrorCode.TRANSACTION_RECOVERY_REQUIRED, details=relative)


def prepare_protected_metadata_reconciliation(root: Path, reason: str) -> dict[str, Any]:
    workflow = load_workflow(root)
    state = load_state(root)
    _check_quiescent(root, workflow, state)
    return {**_make_proposal(root, reason), "status": "DRY_RUN", "approval_required": True, "automatic_approval": False}


def create_protected_metadata_reconciliation_proposal(root: Path, reason: str) -> dict[str, Any]:
    from .locking import operation_lock

    with operation_lock(root, "protected-metadata-propose"):
        workflow = load_workflow(root)
        state = load_state(root)
        _check_quiescent(root, workflow, state)
        proposal = _make_proposal(root, reason)
        directory = safe_directory(root / PROPOSALS, PROPOSALS, create=True)
        path = directory / f"{proposal['proposal_id']}.json"
        if path.exists() or path.is_symlink():
            if _validate_proposal(root, proposal["proposal_id"]) != proposal:
                raise CwError("Protected metadata proposal identity collision", ErrorCode.INTEGRITY_ERROR)
        else:
            atomic_json_new(path, proposal)
        return {**proposal, "status": "PENDING", "approval_required": True, "automatic_approval": False, "proposal_reference": path.relative_to(root).as_posix()}


def show_protected_metadata_reconciliation_proposal(root: Path, identifier: str) -> dict[str, Any]:
    proposal = _validate_proposal(root, identifier)
    state = load_state(root)
    applied = next((event for event in reversed(state.get("history", [])) if isinstance(event, dict) and event.get("action") == "protected_metadata_reconciled" and event.get("proposal_id") == identifier), None)
    if applied is not None:
        receipt = validate_protected_metadata_event(root, applied)
        return {**proposal, "status": "APPLIED", "receipt": applied["receipt"], "receipt_sha256": receipt["receipt_sha256"], "approval_required": False}
    try:
        current = _make_proposal(root, proposal["reason"], created_at=proposal.get("created_at"))
        status = "PENDING" if current == proposal else "STALE"
        reasons = [] if status == "PENDING" else ["protected metadata, workflow, state, identity, or plan revision changed"]
    except CwError as exc:
        status, reasons = "STALE", [exc.message]
    return {**proposal, "status": status, "stale_reasons": reasons, "approval_required": status == "PENDING", "automatic_approval": False}


def apply_protected_metadata_reconciliation(
    root: Path, identifier: str, proposal_sha256: str, authorization: OperationContext,
    *, failure_injector: FailureInjector | None = None,
) -> dict[str, Any]:
    from .locking import operation_lock

    proposal = _validate_proposal(root, identifier)
    grant = validate_authorization(authorization.authorization, action=AUTHORIZATION_ACTION, resource_id=proposal_sha256)
    if (
        proposal.get("proposal_sha256") != proposal_sha256
        or authorization.requested_capability != AUTHORIZATION_ACTION
        or authorization.operation_id != identifier
        or grant.operation_id != identifier
        or authorization.actor != grant.actor
    ):
        raise CwError("Protected metadata authorization does not match the exact proposal", ErrorCode.AUTHORIZATION_REQUIRED)
    with operation_lock(root, "protected-metadata-apply"):
        grant = validate_authorization(authorization.authorization, action=AUTHORIZATION_ACTION, resource_id=proposal_sha256)
        if (root / TRANSACTION).exists() or (root / TRANSACTION).is_symlink():
            raise CwError("Protected metadata transaction requires recovery", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
        state = load_state(root)
        replay = next((event for event in reversed(state.get("history", [])) if isinstance(event, dict) and event.get("action") == "protected_metadata_reconciled" and event.get("proposal_id") == identifier), None)
        if replay is not None:
            receipt = validate_protected_metadata_event(root, replay)
            return {"status": "APPLIED", "proposal_id": identifier, "proposal_sha256": proposal_sha256, "receipt": replay["receipt"], "receipt_sha256": receipt["receipt_sha256"], "idempotent_replay": True, "gate_created": False, "acceptance_granted": False}
        current = _make_proposal(root, proposal["reason"], created_at=proposal.get("created_at"))
        if current != proposal:
            raise CwError("Protected metadata proposal became stale", ErrorCode.OPERATION_CONFLICT)
        workflow = load_workflow(root)
        _check_quiescent(root, workflow, state)
        before_state_sha = sha256_file(root / ".cw/state.json")
        backup_path = backup_metadata(root)
        backup = backup_path.relative_to(root).as_posix()
        if sha256_file(backup_path / "state.json") != before_state_sha or not _backup_protected_hashes(root, backup, proposal["entries"]):
            raise CwError("Protected metadata backup does not match the proposed files", ErrorCode.INTEGRITY_ERROR)
        applied_at = utc_now()
        metadata_sha256 = sha256_bytes(_canonical(proposal["entries"]))
        receipt: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "kind": "protected_metadata_reconciliation_receipt",
            "proposal_id": identifier,
            "proposal_sha256": proposal_sha256,
            "project_id": proposal["project_id"],
            "repository_root_fingerprint": proposal["repository_root_fingerprint"],
            "workflow_id": proposal["workflow_id"],
            "phase": proposal["phase"],
            "workflow_sha256": proposal["workflow_sha256"],
            "plan_revision_id": proposal["plan_revision_id"],
            "plan_revision_sha256": proposal["plan_revision_sha256"],
            "metadata_sha256": metadata_sha256,
            "entries": proposal["entries"],
            "backup": backup,
            "backup_sha256": _backup_digest(root, backup),
            "backup_state_sha256": sha256_file(backup_path / "state.json"),
            "before_state_sha256": before_state_sha,
            "authorization": grant.as_evidence(),
            "applied_at": applied_at,
            "cw_version": __version__,
            "readiness_granted": False,
            "gate_created": False,
            "acceptance_granted": False,
            "completion_granted": False,
        }
        receipt["receipt_sha256"] = _receipt_digest(receipt)
        receipt_reference = f"{RECEIPTS}/{identifier}.json"
        event = {
            "timestamp": applied_at,
            "phase": proposal["phase"],
            "action": "protected_metadata_reconciled",
            "event_id": "pmre-" + sha256_bytes(_canonical({"proposal_id": identifier})).removeprefix("sha256:"),
            "proposal_id": identifier,
            "proposal_sha256": proposal_sha256,
            "receipt": receipt_reference,
            "receipt_sha256": receipt["receipt_sha256"],
            "metadata_sha256": metadata_sha256,
            "workflow_sha256": proposal["workflow_sha256"],
            "plan_revision_id": proposal["plan_revision_id"],
            "operation_id": identifier,
            "actor_id": grant.actor.actor_id,
            "actor_origin": grant.actor.origin.value,
            "authorization_nonce": grant.nonce,
        }
        after = copy.deepcopy(state)
        after.setdefault("history", []).append(event)
        after["updated_at"] = applied_at
        state_bytes = (json.dumps(after, indent=2, ensure_ascii=False, sort_keys=False) + "\n").encode("utf-8")
        transaction = {
            "schema_version": SCHEMA_VERSION,
            "kind": "protected_metadata_reconciliation_transaction",
            "proposal_id": identifier,
            "proposal_sha256": proposal_sha256,
            "previous_state_sha256": before_state_sha,
            "resulting_state_sha256": sha256_bytes(state_bytes),
            "backup": backup,
            "receipt": receipt,
            "resulting_state": after,
        }
        transaction["transaction_sha256"] = _digest(transaction)
        atomic_json_new(root / TRANSACTION, transaction)
        if failure_injector:
            failure_injector("after_transaction")
        atomic_write_bytes(root / ".cw/state.json", state_bytes)
        if failure_injector:
            failure_injector("after_state")
        receipt_path = _receipt_path(root, identifier)
        safe_directory(receipt_path.parent, RECEIPTS, create=True)
        atomic_json_new(receipt_path, receipt)
        if failure_injector:
            failure_injector("after_receipt")
        (root / TRANSACTION).unlink()
        fsync_directory((root / TRANSACTION).parent)
        return {"status": "APPLIED", "proposal_id": identifier, "proposal_sha256": proposal_sha256, "receipt": receipt_reference, "receipt_sha256": receipt["receipt_sha256"], "backup": backup, "idempotent_replay": False, "gate_created": False, "acceptance_granted": False}


def recover_protected_metadata_reconciliation(root: Path) -> dict[str, Any] | None:
    from .locking import operation_lock

    with operation_lock(root, "protected-metadata-recover"):
        path = root / TRANSACTION
        if not path.exists() and not path.is_symlink():
            return None
        safe_file(path, TRANSACTION, required=True)
        transaction = load_json(path)
        if not isinstance(transaction, dict):
            raise CwError("Protected metadata transaction is invalid", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
        identifier = transaction.get("proposal_id")
        if (
            transaction.get("kind") != "protected_metadata_reconciliation_transaction"
            or set(transaction) != {
                "schema_version", "kind", "proposal_id", "proposal_sha256", "previous_state_sha256",
                "resulting_state_sha256", "backup", "receipt", "resulting_state", "transaction_sha256",
            }
            or transaction.get("transaction_sha256") != _digest(transaction, omit=("transaction_sha256",))
            or PROPOSAL_ID.fullmatch(str(identifier or "")) is None
            or not isinstance(transaction.get("receipt"), dict)
            or transaction["receipt"].get("proposal_id") != identifier
        ):
            raise CwError("Protected metadata transaction integrity failed", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
        proposal = _validate_proposal(root, str(identifier))
        receipt_data = transaction["receipt"]
        if (
            transaction.get("proposal_sha256") != proposal.get("proposal_sha256")
            or receipt_data.get("proposal_sha256") != proposal.get("proposal_sha256")
            or receipt_data.get("entries") != proposal.get("entries")
            or receipt_data.get("receipt_sha256") != _receipt_digest(receipt_data)
            or receipt_data.get("backup_sha256") != _backup_digest(root, str(receipt_data.get("backup", "")))
            or not _backup_protected_hashes(root, str(receipt_data.get("backup", "")), proposal["entries"])
        ):
            raise CwError("Protected metadata transaction does not match its proposal or backup", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
        current_state_sha = sha256_file(root / ".cw/state.json")
        if current_state_sha == transaction.get("previous_state_sha256"):
            path.unlink()
            fsync_directory(path.parent)
            return {"recovered": True, "committed": False, "proposal_id": identifier}
        if current_state_sha != transaction.get("resulting_state_sha256"):
            raise CwError("Protected metadata transaction state matches neither CAS value", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
        state = load_state(root)
        expected = transaction.get("resulting_state")
        if state != expected:
            raise CwError("Protected metadata transaction history changed", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
        receipt = transaction["receipt"]
        event = next((item for item in reversed(state.get("history", [])) if isinstance(item, dict) and item.get("proposal_id") == identifier and item.get("action") == "protected_metadata_reconciled"), None)
        if not isinstance(event, dict) or event.get("receipt_sha256") != receipt.get("receipt_sha256"):
            raise CwError("Protected metadata transaction receipt does not match history", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
        receipt_path = _receipt_path(root, str(identifier))
        if receipt_path.exists() or receipt_path.is_symlink():
            if _validate_receipt(root, str(identifier)) != receipt:
                raise CwError("Protected metadata receipt conflicts with transaction", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
        else:
            safe_directory(receipt_path.parent, RECEIPTS, create=True)
            atomic_json_new(receipt_path, receipt)
        path.unlink()
        fsync_directory(path.parent)
        return {"recovered": True, "committed": True, "proposal_id": identifier, "receipt": receipt_path.relative_to(root).as_posix()}


def ensure_no_pending_protected_metadata_reconciliation(root: Path) -> None:
    path = root / TRANSACTION
    if path.exists() or path.is_symlink():
        raise CwError(
            "An interrupted protected metadata reconciliation requires recovery",
            ErrorCode.TRANSACTION_RECOVERY_REQUIRED,
            "Run: cw repair --reconcile-protected-metadata --recover",
            details=TRANSACTION,
        )
