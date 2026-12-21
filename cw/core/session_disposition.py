from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import subprocess
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from cw import __version__

from .authorization import OperationContext, validate_authorization
from .errors import CwError, ErrorCode
from .initialize import backup_metadata
from .layout import safe_directory, safe_file, validate_project_layout
from .models import WorkflowState
from .platform import fsync_directory, process_is_alive
from .project import project_id as expected_project_id
from .revisions import active_revision
from .schema import SCHEMA_VERSION, schema_version
from .state import load_state, validate_state
from .utils import (
    atomic_json_new,
    atomic_write_bytes,
    load_json,
    safe_project_path,
    sha256_bytes,
    sha256_file,
    utc_now,
)
from .workflow import load_workflow, workflow_hash

PROPOSALS = ".cw/session-disposition-proposals"
RECEIPTS = ".cw/session-dispositions"
TRANSACTION = ".cw/runtime/session-disposition-transaction.json"
SESSION = ".cw/runtime/implementer-session.json"
READINESS = ".cw/runtime/READY_FOR_REVIEW.json"
AUTHORIZATION_ACTION = "session.disposition.apply"
_PROPOSAL_ID = re.compile(r"sd-[0-9a-f]{64}")
_RUN_ID = re.compile(r"run_[0-9a-f]{32}")
_SESSION_ID = re.compile(r"[0-9a-f]{32}")
_SHA256 = re.compile(r"sha256:[0-9a-f]{64}")
_MAX_SESSION_BYTES = 1024 * 1024
_MAX_RUN_BYTES = 16 * 1024 * 1024
_MAX_RUN_EVENTS_BYTES = 64 * 1024 * 1024
FailureInjector = Callable[[str], None]


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _document_bytes(value: dict[str, Any]) -> bytes:
    return (json.dumps(value, indent=2, ensure_ascii=False, sort_keys=False) + "\n").encode("utf-8")


def _digest(value: dict[str, Any]) -> str:
    return "sha256:" + hashlib.sha256(_canonical(value)).hexdigest()


def _read_regular(root: Path, reference: str, *, maximum: int) -> tuple[bytes, str]:
    path = safe_project_path(root, reference, must_exist=True)
    safe_file(path, reference, required=True)
    metadata = path.stat(follow_symlinks=False)
    if not path.is_file() or metadata.st_size > maximum:
        raise CwError("Session disposition input is not a bounded regular file", ErrorCode.INTEGRITY_ERROR, details=reference)
    try:
        content = path.read_bytes()
    except OSError as exc:
        raise CwError("Session disposition input cannot be read", ErrorCode.INTEGRITY_ERROR, details=reference) from exc
    return content, sha256_bytes(content)


def _hash_regular(root: Path, reference: str, *, maximum: int) -> str:
    path = safe_project_path(root, reference, must_exist=True)
    safe_file(path, reference, required=True)
    metadata = path.stat(follow_symlinks=False)
    if not path.is_file() or metadata.st_size > maximum:
        raise CwError("Session disposition input is not a bounded regular file", ErrorCode.INTEGRITY_ERROR, details=reference)
    try:
        return sha256_file(path)
    except OSError as exc:
        raise CwError("Session disposition input cannot be hashed", ErrorCode.INTEGRITY_ERROR, details=reference) from exc


def _optional_regular(root: Path, reference: str, *, maximum: int) -> tuple[bytes | None, str | None]:
    path = root / reference
    if not path.exists() and not path.is_symlink():
        return None, None
    return _read_regular(root, reference, maximum=maximum)


def _optional_hash(root: Path, reference: str, *, maximum: int) -> str | None:
    path = root / reference
    if not path.exists() and not path.is_symlink():
        return None
    return _hash_regular(root, reference, maximum=maximum)


def _json_bytes(content: bytes, label: str) -> dict[str, Any]:
    try:
        value = json.loads(content.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CwError(f"{label} is invalid JSON", ErrorCode.INTEGRITY_ERROR) from exc
    if not isinstance(value, dict):
        raise CwError(f"{label} is invalid", ErrorCode.INTEGRITY_ERROR)
    return value


def _repository_identity(root: Path) -> tuple[str, str]:
    identity_path = root / ".cw/project.json"
    safe_file(identity_path, ".cw/project.json", required=True)
    identity = load_json(identity_path)
    schema_version(identity, "Project identity")
    if not isinstance(identity, dict):
        raise CwError("Project identity is invalid", ErrorCode.WORKFLOW_PROJECT_MISMATCH)
    configured_project = identity.get("project_id")
    configured_fingerprint = identity.get("repository_root_fingerprint")
    if configured_project != expected_project_id(root):
        raise CwError("Project identity does not match this repository", ErrorCode.WORKFLOW_PROJECT_MISMATCH)
    if not isinstance(configured_fingerprint, str) or re.fullmatch(r"[0-9a-f]{64}", configured_fingerprint) is None:
        raise CwError("Repository fingerprint is invalid", ErrorCode.WORKFLOW_PROJECT_MISMATCH)
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "config", "--local", "--get", "cw.repository-id"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=5, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CwError("Repository identity cannot be verified", ErrorCode.WORKFLOW_PROJECT_MISMATCH) from exc
    repository_id = result.stdout.strip()
    if result.returncode != 0 or not repository_id:
        raise CwError("Repository identity cannot be verified", ErrorCode.WORKFLOW_PROJECT_MISMATCH)
    fingerprint = hashlib.sha256(f"cw-repository\0{repository_id}".encode()).hexdigest()
    if fingerprint != configured_fingerprint:
        raise CwError("Repository identity changed", ErrorCode.WORKFLOW_PROJECT_MISMATCH)
    return configured_project, fingerprint


def _ensure_no_transaction(root: Path) -> None:
    path = root / TRANSACTION
    if path.exists() or path.is_symlink():
        raise CwError(
            "An interrupted session disposition requires recovery before other workflow operations",
            ErrorCode.TRANSACTION_RECOVERY_REQUIRED,
            "Run: cw repair --dispose-session --recover",
        )


def ensure_no_pending_session_disposition(root: Path) -> None:
    _ensure_no_transaction(root)


def _validate_target(root: Path, *, allowed_lock_operations: tuple[str, ...] = ()) -> dict[str, Any]:
    _ensure_no_transaction(root)
    validate_project_layout(root)
    lock_path = root / ".cw/locks/operation.lock"
    if lock_path.exists() or lock_path.is_symlink():
        safe_file(lock_path, ".cw/locks/operation.lock", required=True)
        lock_data = load_json(lock_path)
        lock_pid = lock_data.get("pid") if isinstance(lock_data, dict) else None
        lock_operation = lock_data.get("operation") if isinstance(lock_data, dict) else None
        if (
            isinstance(lock_pid, bool)
            or not isinstance(lock_pid, int)
            or lock_pid <= 0
            or not process_is_alive(lock_pid)
            or lock_pid != os.getpid()
            or lock_operation not in allowed_lock_operations
        ):
            raise CwError("Another or stale CW operation lock is present", ErrorCode.LOCKED)
    for relative in (
        ".cw/runtime/plan-rebaseline-transaction.json",
        ".cw/runtime/plan-amend-transaction.json",
        ".cw/runtime/rebaseline-recovery-transaction.json",
        ".cw/runtime/candidate-adoption-transaction.json",
        ".cw/runtime/protected-metadata-reconciliation-transaction.json",
        ".cw/runtime/batch.json",
    ):
        path = root / relative
        if path.exists() or path.is_symlink():
            raise CwError("Another workflow transaction or batch is active", ErrorCode.TRANSACTION_RECOVERY_REQUIRED, details=relative)
    workflow = load_workflow(root)
    state = load_state(root)
    validate_state(root, state, workflow)
    from .audit import audit_history

    audit_history(root, workflow, state)
    project, fingerprint = _repository_identity(root)
    phase_id = state.get("current_phase")
    if not isinstance(phase_id, str) or phase_id not in {phase.id for phase in workflow.phases}:
        raise CwError("Session disposition requires the active workflow phase", ErrorCode.INVALID_STATE)
    if state.get("status") != WorkflowState.IN_PROGRESS.value:
        raise CwError("Workflow state is not eligible for session disposition", ErrorCode.INVALID_STATE)
    phase = workflow.phase(phase_id)

    active_run_path = root / ".cw/runtime/active-run.json"
    if active_run_path.exists() or active_run_path.is_symlink():
        raise CwError("A managed run is still registered; session disposition is blocked", ErrorCode.LOCKED)

    session_bytes, session_sha = _read_regular(root, SESSION, maximum=_MAX_SESSION_BYTES)
    session = _json_bytes(session_bytes, "Implementer session")
    schema_version(session, "Implementer session")
    required = {"schema_version", "session_id", "workflow", "phase", "status", "started_at", "owner_pid", "run_id"}
    if (
        not required.issubset(session)
        or set(session) - required
        or session.get("workflow") != workflow.id
        or session.get("phase") != phase_id
        or session.get("status") != "ACTIVE"
        or not isinstance(session.get("started_at"), str)
        or not isinstance(session.get("session_id"), str)
        or _SESSION_ID.fullmatch(session["session_id"]) is None
        or not isinstance(session.get("owner_pid"), int)
        or isinstance(session.get("owner_pid"), bool)
        or session["owner_pid"] <= 0
        or not isinstance(session.get("run_id"), str)
        or _RUN_ID.fullmatch(session["run_id"]) is None
    ):
        raise CwError("Implementer session metadata is inconsistent", ErrorCode.INTEGRITY_ERROR)
    owner_pid = session["owner_pid"]
    if process_is_alive(owner_pid):
        raise CwError("Implementer session owner is still active", ErrorCode.LOCKED)

    run_reference = f".cw/logs/runs/{session['run_id']}.json"
    run_bytes, run_sha = _read_regular(root, run_reference, maximum=_MAX_RUN_BYTES)
    run = _json_bytes(run_bytes, "Managed run record")
    schema_version(run, "Managed run")
    if (
        run.get("run_id") != session["run_id"]
        or run.get("role") != "implementation"
        or run.get("phase") != phase_id
        or run.get("session_id") != session["session_id"]
        or run.get("status") != "COMPLETED"
        or not isinstance(run.get("finished_at"), str)
        or not run["finished_at"]
    ):
        raise CwError("Completed run does not match the implementer session", ErrorCode.INTEGRITY_ERROR)
    observation = run.get("project_change_observation")
    if not isinstance(observation, dict) or observation.get("status") != "unavailable":
        raise CwError("Session disposition applies only when historical project-change observation is unavailable", ErrorCode.INVALID_STATE)
    run_pids: dict[str, int] = {}
    for key in ("supervisor_pid", "process_pid"):
        pid = run.get(key)
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
            raise CwError("Completed run process identity is unavailable", ErrorCode.INTEGRITY_ERROR, details=key)
        if process_is_alive(pid):
            raise CwError("A process from the implementation run is still active", ErrorCode.LOCKED, details=key)
        run_pids[key] = pid

    run_events_reference = f".cw/logs/runs/{session['run_id']}.jsonl"
    run_events_sha = _optional_hash(
        root, run_events_reference, maximum=_MAX_RUN_EVENTS_BYTES,
    )

    readiness_bytes, readiness_sha = _optional_regular(root, READINESS, maximum=_MAX_SESSION_BYTES)
    if readiness_bytes is not None:
        readiness = _json_bytes(readiness_bytes, "Readiness manifest")
        schema_version(readiness, "Readiness manifest")
        if (
            readiness.get("schema_version") not in {1, 2}
            or readiness.get("phase") != phase_id
            or readiness.get("session_id") != session["session_id"]
            or readiness.get("status") != "READY_FOR_REVIEW"
        ):
            raise CwError("Readiness manifest does not match the completed session", ErrorCode.INTEGRITY_ERROR)
    revision, revision_sha = active_revision(root, state, workflow)
    return {
        "workflow": workflow,
        "state": state,
        "phase": phase,
        "project_id": project,
        "repository_root_fingerprint": fingerprint,
        "workflow_sha256": workflow_hash(root / ".codex/workflow/phases.yaml"),
        "state_sha256": sha256_file(root / ".cw/state.json"),
        "plan_revision_id": revision,
        "plan_revision_sha256": revision_sha,
        "session": session,
        "session_sha256": session_sha,
        "readiness_sha256": readiness_sha,
        "run": run,
        "run_reference": run_reference,
        "run_sha256": run_sha,
        "run_events_reference": run_events_reference,
        "run_events_sha256": run_events_sha,
        "observation": copy.deepcopy(observation),
        "process_observation": {
            "session_owner_pid": owner_pid,
            "session_owner_status": "not_alive",
            "run_supervisor_pid": run_pids["supervisor_pid"],
            "run_supervisor_status": "not_alive",
            "run_process_pid": run_pids["process_pid"],
            "run_process_status": "not_alive",
            "active_run_status": "absent",
        },
    }


def _proposal_body(root: Path, target: dict[str, Any]) -> dict[str, Any]:
    workflow = target["workflow"]
    phase = target["phase"]
    session = target["session"]
    last_review = target["state"].get("last_review")
    review_sha = None
    if isinstance(last_review, str):
        review_path = safe_project_path(root, last_review, must_exist=True)
        review_sha = sha256_file(review_path)
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": "unavailable_session_disposition_proposal",
        "created_at": utc_now(),
        "project_id": target["project_id"],
        "repository_root_fingerprint": target["repository_root_fingerprint"],
        "workflow": workflow.id,
        "phase": phase.id,
        "expected_state": target["state"]["status"],
        "state_sha256": target["state_sha256"],
        "workflow_sha256": target["workflow_sha256"],
        "plan_revision_id": target["plan_revision_id"],
        "plan_revision_sha256": target["plan_revision_sha256"],
        "review_identity": {
            "history_sha256": _digest(target["state"].get("history", [])),
            "last_review_reference": last_review,
            "last_review_sha256": review_sha,
        },
        "session_id": session["session_id"],
        "run_id": session["run_id"],
        "observation": target["observation"],
        "process_observation": target["process_observation"],
        "inputs": {
            "session": {"reference": SESSION, "sha256": target["session_sha256"]},
            "readiness": {"reference": READINESS, "sha256": target["readiness_sha256"]},
            "run": {"reference": target["run_reference"], "sha256": target["run_sha256"]},
            "run_events": {"reference": target["run_events_reference"], "sha256": target["run_events_sha256"]},
        },
        "effects": [
            "preserve the current metadata tree in a backup and reference the original session and readiness bytes",
            "remove only the stale implementer session and matching readiness manifest",
            "append one audit event describing this exact unavailable-observation disposition",
            "leave workflow phase, review, retry history, gates, readiness state, and Completion Contract decisions unchanged",
            "grant no validation, review, gate, acceptance, or completion result",
        ],
    }


def _make_proposal(root: Path, target: dict[str, Any]) -> dict[str, Any]:
    body = _proposal_body(root, target)
    digest = _digest(body)
    return {
        **body,
        "proposal_id": "sd-" + digest.removeprefix("sha256:"),
        "proposal_sha256": digest,
    }


def _validate_proposal(root: Path, proposal_id: str) -> dict[str, Any]:
    if not isinstance(proposal_id, str) or _PROPOSAL_ID.fullmatch(proposal_id) is None:
        raise CwError("Session disposition proposal ID is invalid", ErrorCode.USAGE_ERROR, exit_code=2)
    directory = safe_directory(root / PROPOSALS, PROPOSALS)
    path = directory / f"{proposal_id}.json"
    safe_file(path, f"{PROPOSALS}/{proposal_id}.json", required=True)
    content, _ = _read_regular(root, f"{PROPOSALS}/{proposal_id}.json", maximum=_MAX_SESSION_BYTES)
    proposal = _json_bytes(content, "Session disposition proposal")
    digest = proposal.get("proposal_sha256")
    body = {key: value for key, value in proposal.items() if key not in {"proposal_id", "proposal_sha256"}}
    if (
        proposal.get("kind") != "unavailable_session_disposition_proposal"
        or proposal.get("proposal_id") != proposal_id
        or not isinstance(digest, str)
        or _SHA256.fullmatch(digest) is None
        or digest != _digest(body)
        or proposal_id != "sd-" + digest.removeprefix("sha256:")
    ):
        raise CwError("Session disposition proposal integrity check failed", ErrorCode.INTEGRITY_ERROR)
    return proposal


def _proposal_status(root: Path, proposal: dict[str, Any]) -> tuple[str, list[str]]:
    state_path = root / ".cw/state.json"
    history: list[Any] = []
    if state_path.is_file() and not state_path.is_symlink():
        state = load_state(root)
        history = state.get("history", []) if isinstance(state, dict) else []
    applied = next((
        event for event in reversed(history)
        if isinstance(event, dict)
        and event.get("action") == "session_disposition_applied"
        and event.get("proposal_id") == proposal["proposal_id"]
    ), None)
    if applied is not None:
        validate_session_disposition_event(root, applied)
        return "APPLIED", []
    reasons: list[str] = []
    try:
        target = _validate_target(root)
        current = _make_proposal(root, target)
        for field in ("project_id", "repository_root_fingerprint", "workflow", "phase", "state_sha256", "workflow_sha256", "plan_revision_id", "plan_revision_sha256", "review_identity", "session_id", "run_id", "inputs", "observation", "process_observation"):
            if current[field] != proposal.get(field):
                reasons.append(f"{field} changed")
    except CwError as exc:
        reasons.append(exc.message)
    return ("STALE" if reasons else "PENDING"), reasons


def _public(proposal: dict[str, Any], status: str, stale_reasons: list[str], reference: str | None) -> dict[str, Any]:
    return {
        **proposal,
        "status": status,
        "stale_reasons": stale_reasons,
        "persisted": reference is not None,
        "proposal_reference": reference,
        "approval_required": status in {"PENDING", "DRY_RUN"},
        "automatic_approval": False,
        "next_action": (
            "Authorize this exact proposal SHA-256 to dispose the unavailable-observation session."
            if status == "DRY_RUN" else
            "Authorize this exact proposal SHA-256 to dispose the unavailable-observation session."
            if status == "PENDING" else
            "Inspect the applied receipt." if status == "APPLIED" else
            "Create a fresh proposal after resolving the stale precondition."
        ),
    }


def prepare_session_disposition(root: Path) -> dict[str, Any]:
    proposal = _make_proposal(root, _validate_target(root))
    return _public(proposal, "DRY_RUN", [], None)


def create_session_disposition_proposal(root: Path) -> dict[str, Any]:
    from .locking import operation_lock

    with operation_lock(root, "session-disposition-propose"):
        proposal = _make_proposal(root, _validate_target(root, allowed_lock_operations=("session-disposition-propose",)))
        directory = safe_directory(root / PROPOSALS, PROPOSALS, create=True)
        reference = f"{PROPOSALS}/{proposal['proposal_id']}.json"
        path = directory / f"{proposal['proposal_id']}.json"
        if path.exists() or path.is_symlink():
            existing = _validate_proposal(root, proposal["proposal_id"])
            if existing != proposal:
                raise CwError("Session disposition proposal identity collision", ErrorCode.INTEGRITY_ERROR)
        else:
            atomic_json_new(path, proposal)
        return _public(proposal, "PENDING", [], reference)


def show_session_disposition_proposal(root: Path, proposal_id: str) -> dict[str, Any]:
    proposal = _validate_proposal(root, proposal_id)
    status, reasons = _proposal_status(root, proposal)
    return _public(proposal, status, reasons, f"{PROPOSALS}/{proposal_id}.json")


def _receipt_path(root: Path, proposal_id: str) -> Path:
    directory = safe_directory(root / RECEIPTS, RECEIPTS)
    path = directory / f"{proposal_id}.json"
    safe_file(path, f"{RECEIPTS}/{proposal_id}.json")
    return path


def _receipt_body(receipt: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in receipt.items() if key != "receipt_sha256"}


def _validate_receipt(root: Path, reference: str, expected_sha: str | None = None) -> dict[str, Any]:
    if not reference.startswith(f"{RECEIPTS}/") or not reference.endswith(".json"):
        raise CwError("Session disposition receipt reference is invalid", ErrorCode.INTEGRITY_ERROR)
    content, _actual_sha = _read_regular(root, reference, maximum=_MAX_SESSION_BYTES)
    receipt = _json_bytes(content, "Session disposition receipt")
    schema_version(receipt, "Session disposition receipt")
    receipt_sha = receipt.get("receipt_sha256")
    if (
        receipt.get("kind") != "unavailable_session_disposition_receipt"
        or not isinstance(receipt_sha, str)
        or _SHA256.fullmatch(receipt_sha) is None
        or receipt_sha != _digest(_receipt_body(receipt))
        or expected_sha is not None and receipt_sha != expected_sha
    ):
        raise CwError("Session disposition receipt integrity check failed", ErrorCode.INTEGRITY_ERROR)
    return receipt


def _event(proposal: dict[str, Any], receipt_reference: str, receipt_sha: str, backup: str, timestamp: str) -> dict[str, Any]:
    event_id = "sde-" + sha256_bytes(_canonical({"action": "session_disposition_applied", "proposal_id": proposal["proposal_id"]})).removeprefix("sha256:")
    return {
        "timestamp": timestamp,
        "phase": proposal["phase"],
        "action": "session_disposition_applied",
        "event_id": event_id,
        "proposal_id": proposal["proposal_id"],
        "proposal_sha256": proposal["proposal_sha256"],
        "session_id": proposal["session_id"],
        "run_id": proposal["run_id"],
        "observation_status": "unavailable",
        "backup": backup,
        "receipt": receipt_reference,
        "receipt_sha256": receipt_sha,
    }


def _authorization_evidence(authorization: OperationContext, proposal: dict[str, Any]) -> dict[str, Any]:
    if authorization is None:
        raise CwError("Explicit human authorization is required", ErrorCode.AUTHORIZATION_REQUIRED)
    grant = validate_authorization(
        authorization.authorization,
        action=AUTHORIZATION_ACTION,
        resource_id=proposal["proposal_sha256"],
    )
    if (
        authorization.requested_capability != AUTHORIZATION_ACTION
        or authorization.operation_id != proposal["proposal_id"]
        or grant.operation_id != proposal["proposal_id"]
        or authorization.actor != grant.actor
    ):
        raise CwError("Authorization is not bound to this exact session disposition", ErrorCode.AUTHORIZATION_REQUIRED)
    return {
        **grant.as_evidence(),
        "explicit_user_intent": True,
    }


def _backup_reference(root: Path, backup: str, relative: str, expected: str | None) -> None:
    if expected is None:
        return
    reference = f"{backup}/{relative}"
    maximum = _MAX_RUN_EVENTS_BYTES if relative.endswith(".jsonl") else _MAX_RUN_BYTES
    actual = _hash_regular(root, reference, maximum=maximum)
    if actual != expected:
        raise CwError("Session disposition backup does not preserve its input", ErrorCode.INTEGRITY_ERROR, details=reference)


def _make_after_state(state: dict[str, Any], event: dict[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(state)
    result.setdefault("history", []).append(event)
    return result


def _verify_transaction(root: Path, transaction: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    transaction_sha = transaction.get("transaction_sha256")
    body = {key: value for key, value in transaction.items() if key != "transaction_sha256"}
    if transaction.get("kind") != "session_disposition_transaction" or transaction_sha != _digest(body):
        raise CwError("Session disposition transaction integrity check failed", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
    proposal = _validate_proposal(root, str(transaction.get("proposal_id", "")))
    if proposal.get("proposal_sha256") != transaction.get("proposal_sha256"):
        raise CwError("Session disposition transaction proposal changed", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
    receipt = transaction.get("receipt")
    if not isinstance(receipt, dict) or receipt.get("proposal_id") != proposal["proposal_id"]:
        raise CwError("Session disposition transaction receipt is invalid", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
    if receipt.get("receipt_sha256") != _digest(_receipt_body(receipt)):
        raise CwError("Session disposition transaction receipt is corrupt", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
    authorization = receipt.get("authorization")
    if (
        not isinstance(authorization, dict)
        or authorization.get("action") != AUTHORIZATION_ACTION
        or authorization.get("resource_id") != proposal["proposal_sha256"]
        or authorization.get("operation_id") != proposal["proposal_id"]
        or authorization.get("explicit_user_intent") is not True
        or authorization.get("actor_origin") not in {"human_cli", "chatgpt_app", "codex_plugin"}
        or not isinstance(authorization.get("actor_id"), str)
        or re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", authorization.get("actor_id", "")) is None
        or not isinstance(authorization.get("authorization_nonce"), str)
        or re.fullmatch(r"[0-9a-f]{32}", authorization.get("authorization_nonce", "")) is None
    ):
        raise CwError("Session disposition transaction lacks exact human authorization", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
    try:
        issued = datetime.fromisoformat(authorization["issued_at"].replace("Z", "+00:00"))
        expires = datetime.fromisoformat(authorization["expires_at"].replace("Z", "+00:00"))
        applied = datetime.fromisoformat(receipt["applied_at"].replace("Z", "+00:00"))
    except (KeyError, TypeError, ValueError) as exc:
        raise CwError("Session disposition authorization time is invalid", ErrorCode.TRANSACTION_RECOVERY_REQUIRED) from exc
    if issued > applied or expires <= applied or expires <= issued:
        raise CwError("Session disposition authorization was not valid at application time", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
    return proposal, receipt


def _validate_backup_inputs(root: Path, proposal: dict[str, Any], backup: str, backup_state_sha: str) -> None:
    _backup_reference(root, backup, "state.json", backup_state_sha)
    inputs = proposal["inputs"]
    _backup_reference(root, backup, "runtime/implementer-session.json", inputs["session"]["sha256"])
    _backup_reference(root, backup, "runtime/READY_FOR_REVIEW.json", inputs["readiness"]["sha256"])
    _backup_reference(root, backup, f"logs/runs/{proposal['run_id']}.json", inputs["run"]["sha256"])
    _backup_reference(
        root, backup, f"logs/runs/{proposal['run_id']}.jsonl", inputs["run_events"]["sha256"],
    )


def _validate_current_inputs(root: Path, proposal: dict[str, Any], *, allow_missing: bool) -> None:
    for key, item in proposal["inputs"].items():
        if item["sha256"] is None:
            continue
        path = root / item["reference"]
        if not path.exists() and not path.is_symlink():
            if allow_missing and key in {"session", "readiness"}:
                continue
            raise CwError("Session disposition input disappeared before commit", ErrorCode.OPERATION_CONFLICT, details=item["reference"])
        maximum = _MAX_RUN_EVENTS_BYTES if key == "run_events" else _MAX_RUN_BYTES if key == "run" else _MAX_SESSION_BYTES
        actual = (
            _hash_regular(root, item["reference"], maximum=maximum)
            if key == "run_events" else _read_regular(root, item["reference"], maximum=maximum)[1]
        )
        if actual != item["sha256"]:
            raise CwError("Session disposition input changed after authorization", ErrorCode.OPERATION_CONFLICT, details=item["reference"])


def _ensure_processes_absent(proposal: dict[str, Any]) -> None:
    observations = proposal.get("process_observation")
    if not isinstance(observations, dict):
        raise CwError("Session disposition process observation is invalid", ErrorCode.INTEGRITY_ERROR)
    for key in ("session_owner_pid", "run_supervisor_pid", "run_process_pid"):
        pid = observations.get(key)
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0 or process_is_alive(pid):
            raise CwError("A session or run process may still be active", ErrorCode.LOCKED, details=key)


def _remove_inputs(root: Path, proposal: dict[str, Any], *, allow_missing: bool) -> None:
    for key in ("session", "readiness"):
        item = proposal["inputs"][key]
        if item["sha256"] is None:
            continue
        path = root / item["reference"]
        if not path.exists() and not path.is_symlink():
            if allow_missing:
                continue
            raise CwError("Session disposition input disappeared during commit", ErrorCode.OPERATION_CONFLICT, details=item["reference"])
        _content, actual = _read_regular(root, item["reference"], maximum=_MAX_SESSION_BYTES)
        if actual != item["sha256"]:
            raise CwError("Session disposition input changed during commit", ErrorCode.OPERATION_CONFLICT, details=item["reference"])
        path.unlink()
        fsync_directory(path.parent)


def _apply_transaction(root: Path, transaction: dict[str, Any], injector: FailureInjector | None, *, recovering: bool) -> dict[str, Any]:
    proposal, receipt = _verify_transaction(root, transaction)
    _ensure_processes_absent(proposal)
    active_run = root / ".cw/runtime/active-run.json"
    if active_run.exists() or active_run.is_symlink():
        raise CwError("A managed run became active during session disposition", ErrorCode.LOCKED)
    current_plan_sha = workflow_hash(root / ".codex/workflow/phases.yaml")
    if current_plan_sha != proposal["workflow_sha256"]:
        raise CwError("Workflow changed during session disposition", ErrorCode.STALE_WORKFLOW_SHA)
    current_project, current_fingerprint = _repository_identity(root)
    if current_project != proposal["project_id"] or current_fingerprint != proposal["repository_root_fingerprint"]:
        raise CwError("Project identity changed during session disposition", ErrorCode.WORKFLOW_PROJECT_MISMATCH)
    backup = transaction.get("backup")
    backup_state_sha = transaction.get("backup_state_sha256")
    previous_state_sha = transaction.get("previous_state_sha256")
    resulting_state_sha = transaction.get("resulting_state_sha256")
    state_after = transaction.get("resulting_state")
    if (
        not isinstance(backup, str)
        or not backup.startswith(".cw/backups/")
        or not isinstance(backup_state_sha, str)
        or not isinstance(previous_state_sha, str)
        or not isinstance(resulting_state_sha, str)
        or not isinstance(state_after, dict)
        or sha256_bytes(_document_bytes(state_after)) != resulting_state_sha
    ):
        raise CwError("Session disposition transaction fields are invalid", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
    _validate_backup_inputs(root, proposal, backup, backup_state_sha)
    state_path = root / ".cw/state.json"
    current_state_sha = sha256_file(state_path)
    receipt_reference = f"{RECEIPTS}/{proposal['proposal_id']}.json"
    if current_state_sha == previous_state_sha:
        _validate_current_inputs(root, proposal, allow_missing=False)
        current_state = load_state(root)
        current_workflow = load_workflow(root)
        validate_state(root, current_state, current_workflow)
        current_revision, current_revision_sha = active_revision(root, current_state, current_workflow)
        if current_revision != proposal["plan_revision_id"] or current_revision_sha != proposal["plan_revision_sha256"]:
            raise CwError("Plan revision changed during session disposition", ErrorCode.OPERATION_CONFLICT)
        if state_after.get("history", [])[:-1] != current_state.get("history", []):
            raise CwError("Session disposition would change existing history", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
        if state_after.get("history", [])[-1] != _event(
            proposal, receipt_reference, receipt["receipt_sha256"], backup, receipt["applied_at"],
        ):
            raise CwError("Session disposition transition does not match its receipt", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
        result_state_bytes = _document_bytes(state_after)
        receipt_path = _receipt_path(root, proposal["proposal_id"])
        if receipt_path.exists() or receipt_path.is_symlink():
            existing = _validate_receipt(root, receipt_reference)
            if existing != receipt:
                raise CwError("Session disposition receipt conflicts with its transaction", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
        else:
            safe_directory(receipt_path.parent, RECEIPTS, create=True)
            atomic_json_new(receipt_path, receipt)
        if injector:
            injector("after_receipt")
        if sha256_file(state_path) != previous_state_sha:
            raise CwError("Workflow state changed during session disposition", ErrorCode.STALE_STATE_SHA)
        atomic_write_bytes(state_path, result_state_bytes)
        if injector:
            injector("after_state")
    elif current_state_sha == resulting_state_sha:
        _validate_current_inputs(root, proposal, allow_missing=True)
        state = load_state(root)
        workflow = load_workflow(root)
        validate_state(root, state, workflow)
        current_revision, current_revision_sha = active_revision(root, state, workflow)
        if current_revision != proposal["plan_revision_id"] or current_revision_sha != proposal["plan_revision_sha256"]:
            raise CwError("Plan revision changed during session disposition recovery", ErrorCode.OPERATION_CONFLICT)
        event = next((
            item for item in reversed(state.get("history", []))
            if isinstance(item, dict) and item.get("proposal_id") == proposal["proposal_id"]
            and item.get("action") == "session_disposition_applied"
        ), None)
        expected_event = _event(proposal, receipt_reference, receipt["receipt_sha256"], backup, receipt["applied_at"])
        if event != expected_event:
            raise CwError("Session disposition state event changed during recovery", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
        receipt_path = _receipt_path(root, proposal["proposal_id"])
        if receipt_path.exists() or receipt_path.is_symlink():
            existing = _validate_receipt(root, receipt_reference)
            if existing != receipt:
                raise CwError("Session disposition receipt conflicts with its transaction", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
        else:
            safe_directory(receipt_path.parent, RECEIPTS, create=True)
            atomic_json_new(receipt_path, receipt)
    else:
        raise CwError("Workflow state changed during session disposition recovery", ErrorCode.STALE_STATE_SHA)

    _remove_inputs(root, proposal, allow_missing=recovering)
    if injector:
        injector("after_inputs_removed")
    transaction_path = root / TRANSACTION
    transaction_path.unlink(missing_ok=True)
    fsync_directory(transaction_path.parent)
    return {
        "status": "APPLIED" if not recovering else "RECOVERED",
        "proposal_id": proposal["proposal_id"],
        "proposal_sha256": proposal["proposal_sha256"],
        "receipt": receipt_reference,
        "receipt_sha256": receipt["receipt_sha256"],
        "backup": backup,
        "idempotent_replay": current_state_sha == resulting_state_sha,
        "gate_created": False,
        "acceptance_granted": False,
    }


def apply_session_disposition(
    root: Path,
    proposal_id: str,
    proposal_sha256: str,
    authorization: OperationContext,
    *,
    failure_injector: FailureInjector | None = None,
) -> dict[str, Any]:
    proposal = _validate_proposal(root, proposal_id)
    if proposal.get("proposal_sha256") != proposal_sha256:
        raise CwError("Session disposition proposal SHA-256 does not match", ErrorCode.AUTHORIZATION_REQUIRED)
    _authorization_evidence(authorization, proposal)
    from .locking import operation_lock

    with operation_lock(root, "session-disposition-apply"):
        _authorization_evidence(authorization, proposal)
        _ensure_no_transaction(root)
        state_now = load_state(root)
        replay = next((
            event for event in reversed(state_now.get("history", []))
            if isinstance(event, dict)
            and event.get("action") == "session_disposition_applied"
            and event.get("proposal_id") == proposal_id
        ), None)
        if replay is not None:
            receipt = validate_session_disposition_event(root, replay)
            return {
                "status": "APPLIED",
                "proposal_id": proposal_id,
                "proposal_sha256": proposal_sha256,
                "receipt": replay["receipt"],
                "receipt_sha256": receipt["receipt_sha256"],
                "backup": receipt["backup"],
                "idempotent_replay": True,
                "gate_created": False,
                "acceptance_granted": False,
            }
        current = _validate_target(root, allowed_lock_operations=("session-disposition-apply",))
        current_proposal = _make_proposal(root, current)
        for field in ("project_id", "repository_root_fingerprint", "workflow", "phase", "state_sha256", "workflow_sha256", "plan_revision_id", "plan_revision_sha256", "review_identity", "session_id", "run_id", "inputs", "observation", "process_observation"):
            if current_proposal[field] != proposal.get(field):
                raise CwError("Session disposition proposal became stale", ErrorCode.OPERATION_CONFLICT, details=field)
        state = current["state"]
        previous_state_sha = current["state_sha256"]
        backup_path = backup_metadata(root)
        backup = backup_path.relative_to(root).as_posix()
        backup_state_sha = sha256_file(backup_path / "state.json")
        if backup_state_sha != previous_state_sha:
            raise CwError("Session disposition backup does not match the workflow state", ErrorCode.INTEGRITY_ERROR)
        _validate_backup_inputs(root, proposal, backup, backup_state_sha)
        _validate_current_inputs(root, proposal, allow_missing=False)
        if (
            sha256_file(root / ".cw/state.json") != previous_state_sha
            or workflow_hash(root / ".codex/workflow/phases.yaml") != proposal["workflow_sha256"]
        ):
            raise CwError("Workflow changed immediately before session disposition", ErrorCode.OPERATION_CONFLICT)
        applied_at = utc_now()
        receipt_reference = f"{RECEIPTS}/{proposal_id}.json"
        receipt: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "kind": "unavailable_session_disposition_receipt",
            "proposal_id": proposal_id,
            "proposal_sha256": proposal_sha256,
            "project_id": proposal["project_id"],
            "repository_root_fingerprint": proposal["repository_root_fingerprint"],
            "workflow": proposal["workflow"],
            "phase": proposal["phase"],
            "plan_revision_id": proposal["plan_revision_id"],
            "plan_revision_sha256": proposal["plan_revision_sha256"],
            "review_identity": proposal["review_identity"],
            "session_id": proposal["session_id"],
            "run_id": proposal["run_id"],
            "observation": proposal["observation"],
            "inputs": proposal["inputs"],
            "backup": backup,
            "backup_state_sha256": backup_state_sha,
            "before_state_sha256": previous_state_sha,
            "authorization": _authorization_evidence(authorization, proposal),
            "applied_at": applied_at,
            "cw_version": __version__,
            "gate_created": False,
            "acceptance_granted": False,
        }
        receipt["receipt_sha256"] = _digest(receipt)
        event = _event(proposal, receipt_reference, receipt["receipt_sha256"], backup, applied_at)
        state_after = _make_after_state(state, event)
        state_bytes = _document_bytes(state_after)
        resulting_state_sha = sha256_bytes(state_bytes)
        transaction: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "kind": "session_disposition_transaction",
            "proposal_id": proposal_id,
            "proposal_sha256": proposal_sha256,
            "previous_state_sha256": previous_state_sha,
            "resulting_state_sha256": resulting_state_sha,
            "backup": backup,
            "backup_state_sha256": backup_state_sha,
            "receipt": receipt,
            "resulting_state": state_after,
        }
        transaction["transaction_sha256"] = _digest(transaction)
        transaction_path = root / TRANSACTION
        safe_file(transaction_path, TRANSACTION)
        atomic_json_new(transaction_path, transaction)
        if failure_injector:
            failure_injector("after_transaction")
        return _apply_transaction(root, transaction, failure_injector, recovering=False)


def recover_session_disposition_transaction(
    root: Path, *, failure_injector: FailureInjector | None = None,
) -> dict[str, Any] | None:
    from .locking import operation_lock

    transaction_path = root / TRANSACTION
    with operation_lock(root, "session-disposition-recover"):
        if not transaction_path.exists() and not transaction_path.is_symlink():
            return None
        safe_file(transaction_path, TRANSACTION, required=True)
        content, _ = _read_regular(root, TRANSACTION, maximum=_MAX_RUN_BYTES)
        transaction = _json_bytes(content, "Session disposition transaction")
        _verify_transaction(root, transaction)
        return _apply_transaction(root, transaction, failure_injector, recovering=True)


def validate_session_disposition_event(root: Path, event: dict[str, Any]) -> dict[str, Any]:
    proposal_id = event.get("proposal_id")
    if not isinstance(proposal_id, str) or _PROPOSAL_ID.fullmatch(proposal_id) is None:
        raise CwError("Session disposition history identity is invalid", ErrorCode.INVALID_STATE)
    proposal = _validate_proposal(root, proposal_id)
    receipt_reference = event.get("receipt")
    receipt_sha = event.get("receipt_sha256")
    if not isinstance(receipt_reference, str) or not isinstance(receipt_sha, str) or _SHA256.fullmatch(receipt_sha) is None:
        raise CwError("Session disposition history receipt is invalid", ErrorCode.INVALID_STATE)
    receipt = _validate_receipt(root, receipt_reference, receipt_sha)
    backup = receipt.get("backup")
    if (
        not isinstance(backup, str)
        or not backup.startswith(".cw/backups/")
        or event.get("event_id") != "sde-" + sha256_bytes(_canonical({"action": "session_disposition_applied", "proposal_id": proposal_id})).removeprefix("sha256:")
        or event.get("proposal_sha256") != proposal["proposal_sha256"]
        or event.get("phase") != proposal["phase"]
        or event.get("session_id") != proposal["session_id"]
        or event.get("run_id") != proposal["run_id"]
        or event.get("observation_status") != "unavailable"
        or event.get("backup") != backup
        or receipt.get("proposal_sha256") != proposal["proposal_sha256"]
        or receipt.get("review_identity") != proposal["review_identity"]
        or receipt.get("observation") != proposal["observation"]
        or receipt.get("inputs") != proposal["inputs"]
        or receipt.get("gate_created") is not False
        or receipt.get("acceptance_granted") is not False
        or receipt.get("before_state_sha256") != proposal["state_sha256"]
        or receipt.get("applied_at") != event.get("timestamp")
    ):
        raise CwError("Session disposition history does not match its receipt", ErrorCode.INTEGRITY_ERROR)
    _validate_backup_inputs(root, proposal, str(backup), str(receipt.get("backup_state_sha256", "")))
    backup_state_path = safe_project_path(root, f"{backup}/state.json", must_exist=True)
    backup_state = load_json(backup_state_path)
    if (
        not isinstance(backup_state, dict)
        or sha256_file(backup_state_path) != proposal["state_sha256"]
        or backup_state.get("history") is None
    ):
        raise CwError("Session disposition backup does not preserve the prior workflow state", ErrorCode.INTEGRITY_ERROR)
    current_state = load_state(root)
    matching = [
        index for index, item in enumerate(current_state.get("history", []))
        if isinstance(item, dict)
        and item.get("action") == "session_disposition_applied"
        and item.get("proposal_id") == proposal_id
    ]
    if len(matching) != 1 or current_state["history"][:matching[0]] != backup_state.get("history"):
        raise CwError("Session disposition did not preserve the original workflow history", ErrorCode.INTEGRITY_ERROR)
    return receipt
