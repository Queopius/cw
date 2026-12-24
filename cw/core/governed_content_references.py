"""Governed, immutable references to external content snapshots.

This module records an operator-authorized comparison reference without
granting workflow, scope, quality, or release authority. The first closed
reference kind is the synthetic/static Cargo vendor bundle produced for B.3.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import stat
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any

from cw.checks.cargo_vendor_inventory import (
    CARGO_REFERENCE_SCHEMA,
    cargo_reference_sha256,
)
from cw.core.artifact_adoption import (
    _backup_state_sha256,
    _check_eligibility,
    _scope_matches,
    _scope_may_include_directory,
    _secure_json,
)
from cw.core.authorization import OperationContext, validate_authorization
from cw.core.completion import contract_hash
from cw.core.errors import CwError, ErrorCode
from cw.core.initialize import backup_metadata
from cw.core.layout import safe_directory, safe_file
from cw.core.locking import operation_lock
from cw.core.models import Phase
from cw.core.revisions import active_revision
from cw.core.utils import atomic_json_new, sha256_bytes, sha256_file, utc_now
from cw.core.workflow import load_workflow, workflow_hash

CONTENT_REFERENCE_INPUT_SCHEMA = "cw.content-reference-input.v1"
CONTENT_REFERENCE_PROPOSAL_SCHEMA = "cw.content-reference-proposal.v1"
GOVERNED_CONTENT_REFERENCE_SCHEMA = "cw.governed-content-reference.v1"
CONTENT_REFERENCE_RECEIPT_SCHEMA = "cw.content-reference-receipt.v1"
CONTENT_REFERENCE_AUTHORIZATION = "content.reference.apply"

REFERENCE_PROPOSALS = ".cw/adoptions/content-reference-proposals"
REFERENCES = ".cw/adoptions/content-references"
_PROPOSAL_ID = re.compile(r"gcrp-[0-9a-f]{64}")
_REFERENCE_ID = re.compile(r"gcr-[0-9a-f]{64}")
_SHA256 = re.compile(r"sha256:[0-9a-f]{64}")
_MAX_INPUT_BYTES = 16 * 1024 * 1024
_MAX_REFERENCE_ENTRIES = 100_000
_MAX_SOURCE_CLAIM_BYTES = 1024
_REFERENCE_TRANSACTION = ".cw/runtime/content-reference-transaction.json"
_AUTHORIZATION_EVIDENCE_FIELDS = {
    "action", "resource_id", "operation_id", "actor_id", "actor_origin", "issued_at", "expires_at",
    "authorization_nonce",
}
_HUMAN_AUTHORIZATION_ORIGINS = {"human_cli", "chatgpt_app", "codex_plugin"}

_POLICY_BODY: dict[str, Any] = {
    "schema": "cw.content-reference-policy.v1",
    "policy_id": "core.cargo-vendor-reference.v1",
    "reference_kind": "cargo-vendor",
    "scope": "all reference paths must already be in the active approved phase scope",
    "scope_expansion": False,
    "directory_review_scope": "exact recursive <vendor_path>/** pattern required",
    "content_exclusions": [],
    "unknown_or_unsupported": "fail-closed-for-required-use",
    "limits": {
        "input_bytes": _MAX_INPUT_BYTES,
        "entries": _MAX_REFERENCE_ENTRIES,
    },
    "authority_effect": "none",
}
_POLICY_SHA256 = sha256_bytes(json.dumps(
    _POLICY_BODY, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
).encode("utf-8"))


def _canonical(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False,
    ).encode("utf-8")


def _digest(value: Any) -> str:
    return f"sha256:{hashlib.sha256(_canonical(value)).hexdigest()}"


def _proposal_digest(payload: Mapping[str, Any]) -> str:
    return _digest({key: value for key, value in payload.items() if key not in {"proposal_id", "proposal_sha256"}})


def _record_digest(payload: Mapping[str, Any]) -> str:
    return _digest({key: value for key, value in payload.items() if key not in {"record_sha256", "receipt"}})


def _receipt_digest(payload: Mapping[str, Any]) -> str:
    return _digest({key: value for key, value in payload.items() if key != "receipt_sha256"})


def _parse_aware_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _authorization_evidence_matches(
    value: Any, proposal: Mapping[str, Any], *, applied_at: Any | None = None,
) -> bool:
    if (
        not isinstance(value, dict)
        or set(value) != _AUTHORIZATION_EVIDENCE_FIELDS
        or value.get("action") != CONTENT_REFERENCE_AUTHORIZATION
        or value.get("resource_id") != proposal.get("proposal_sha256")
        or value.get("operation_id") != proposal.get("proposal_id")
        or value.get("actor_origin") not in _HUMAN_AUTHORIZATION_ORIGINS
        or not all(isinstance(value.get(key), str) and value[key] for key in _AUTHORIZATION_EVIDENCE_FIELDS)
        or re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", value.get("actor_id", "")) is None
        or re.fullmatch(r"[0-9a-f]{32}", value.get("authorization_nonce", "")) is None
    ):
        return False
    issued = _parse_aware_timestamp(value["issued_at"])
    expires = _parse_aware_timestamp(value["expires_at"])
    applied = _parse_aware_timestamp(applied_at) if applied_at is not None else None
    if issued is None or expires is None or expires <= issued:
        return False
    return applied_at is None or (applied is not None and issued <= applied < expires)


def _reject_duplicate_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON object key")
        result[key] = value
    return result


def _reject_json_constant(_: str) -> None:
    raise ValueError("non-finite JSON value")


def _read_external_file(root: Path, source: Path) -> tuple[bytes, str]:
    """Read one canonical regular file outside the project without following links."""
    if not source.is_absolute():
        raise CwError("Content reference source must be an absolute path", ErrorCode.PROJECT_SCOPE_VIOLATION)
    if os.open not in os.supports_dir_fd or not hasattr(os, "O_NOFOLLOW"):
        raise CwError("External reference cannot be opened with no-follow descriptors", ErrorCode.PROJECT_SCOPE_VIOLATION)
    parts = source.parts
    if not parts or parts[0] != os.path.sep or any(item in {"", ".", ".."} for item in parts[1:]):
        raise CwError("External reference path is not canonical", ErrorCode.PROJECT_SCOPE_VIOLATION)
    canonical_lexical = Path(os.path.sep, *parts[1:])
    project = root.resolve(strict=True)
    try:
        canonical_lexical.relative_to(project)
    except ValueError:
        pass
    else:
        raise CwError("Content reference must be outside the inspected project tree", ErrorCode.PROJECT_SCOPE_VIOLATION)
    if len(parts) < 2:
        raise CwError("External reference path must identify a file", ErrorCode.PROJECT_SCOPE_VIOLATION)

    directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | os.O_NOFOLLOW
    file_flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | os.O_NOFOLLOW
    opened: list[int] = []
    try:
        current = os.open(os.path.sep, directory_flags)
        opened.append(current)
        for component in parts[1:-1]:
            current = os.open(component, directory_flags, dir_fd=current)
            opened.append(current)
        descriptor = os.open(parts[-1], file_flags, dir_fd=current)
        opened.append(descriptor)
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > _MAX_INPUT_BYTES:
            raise CwError("External reference is not a bounded single-link regular file", ErrorCode.INTEGRITY_ERROR)
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(descriptor, min(65_536, _MAX_INPUT_BYTES - total + 1))
            if not chunk:
                break
            total += len(chunk)
            if total > _MAX_INPUT_BYTES:
                raise CwError("External reference exceeds its size limit", ErrorCode.INTEGRITY_ERROR)
            chunks.append(chunk)
        after = os.fstat(descriptor)
        if total != after.st_size or (
            before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns,
        ) != (
            after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns,
        ):
            raise CwError("External reference changed while it was read", ErrorCode.OPERATION_CONFLICT)
        raw = b"".join(chunks)
        return raw, f"sha256:{hashlib.sha256(str(canonical_lexical).encode('utf-8')).hexdigest()}"
    except CwError:
        raise
    except OSError as exc:
        raise CwError("External reference cannot be opened safely", ErrorCode.PROJECT_SCOPE_VIOLATION) from exc
    finally:
        for descriptor in reversed(opened):
            try:
                os.close(descriptor)
            except OSError:
                pass


def _validate_input_document(document: Any) -> tuple[dict[str, Any], list[dict[str, Any]], str, str | None]:
    from cw.core.content_inventory import (
        InventoryReferenceEntry,
        reference_manifest_sha256,
    )

    if not isinstance(document, dict) or set(document) - {"schema", "reference", "expected_entries", "source_claim"}:
        raise CwError("Content reference input shape is invalid", ErrorCode.INTEGRITY_ERROR)
    if set(document) != {"schema", "reference", "expected_entries"} and set(document) != {
        "schema", "reference", "expected_entries", "source_claim",
    }:
        raise CwError("Content reference input is incomplete", ErrorCode.INTEGRITY_ERROR)
    if document.get("schema") != CONTENT_REFERENCE_INPUT_SCHEMA:
        raise CwError("Content reference input schema is unsupported", ErrorCode.SCHEMA_VALIDATION_ERROR)
    reference = document.get("reference")
    if not isinstance(reference, dict) or reference.get("schema") != CARGO_REFERENCE_SCHEMA:
        raise CwError("Content reference kind is unsupported", ErrorCode.SCHEMA_VALIDATION_ERROR)
    try:
        reference_sha256 = cargo_reference_sha256(reference)
    except (ValueError, TypeError, RecursionError) as exc:
        raise CwError("Cargo reference document is invalid", ErrorCode.INTEGRITY_ERROR) from exc
    reference = copy.deepcopy(reference)
    reference["reference_sha256"] = reference_sha256.removeprefix("sha256:")

    raw_entries = document.get("expected_entries")
    if not isinstance(raw_entries, list) or len(raw_entries) > _MAX_REFERENCE_ENTRIES:
        raise CwError("Content reference entries are missing or exceed their limit", ErrorCode.INTEGRITY_ERROR)
    entries: list[dict[str, Any]] = []
    try:
        for item in raw_entries:
            if not isinstance(item, dict) or set(item) != {
                "path", "kind", "node_sha256", "mode", "size_bytes", "entry_count", "file_count", "directory_count",
            }:
                raise ValueError("reference entry shape invalid")
            entry = InventoryReferenceEntry(**item)
            entries.append({
                "path": entry.path, "kind": entry.kind, "node_sha256": entry.node_sha256,
                "mode": entry.mode, "size_bytes": entry.size_bytes, "entry_count": entry.entry_count,
                "file_count": entry.file_count, "directory_count": entry.directory_count,
            })
        manifest_sha = reference_manifest_sha256(
            (InventoryReferenceEntry(**item) for item in entries),
            root_sha256=reference["vendor_root_sha256"],
        )
    except (ValueError, TypeError, KeyError, RecursionError) as exc:
        raise CwError("Content reference tree manifest is invalid", ErrorCode.INTEGRITY_ERROR) from exc
    if manifest_sha != reference.get("vendor_manifest_sha256"):
        raise CwError("Content reference tree manifest does not match the Cargo reference", ErrorCode.INTEGRITY_ERROR)
    source_claim = document.get("source_claim")
    if source_claim is not None and (
        not isinstance(source_claim, str) or not source_claim.strip()
        or len(source_claim.encode("utf-8")) > _MAX_SOURCE_CLAIM_BYTES
    ):
        raise CwError("Content reference source claim is invalid", ErrorCode.SCHEMA_VALIDATION_ERROR)
    return reference, entries, f"sha256:{reference_sha256.removeprefix('sha256:')}", source_claim


def _scope_context(
    root: Path, phase: Phase, reference: dict[str, Any], entries: list[dict[str, Any]],
) -> dict[str, Any]:
    artifacts = sorted(set(phase.artifacts))
    review_paths = sorted(set(phase.review_paths))
    required_files = [reference[key] for key in ("manifest_path", "lock_path", "config_path")]
    vendor_path = reference["vendor_path"]
    for value in (*required_files, vendor_path):
        if not isinstance(value, str):
            raise CwError("Content reference scope path is invalid", ErrorCode.PROJECT_SCOPE_VIOLATION)
        path = PurePosixPath(value)
        if path.is_absolute() or path.as_posix() != value or any(item in {"", ".", ".."} for item in path.parts):
            raise CwError("Content reference scope path is unsafe", ErrorCode.PROJECT_SCOPE_VIOLATION, details=value)
    for value in required_files:
        if value not in artifacts and not _scope_matches(value, phase):
            raise CwError("Reference metadata is outside the approved phase scope", ErrorCode.PROJECT_SCOPE_VIOLATION, details=value)
    recursive_pattern = f"{vendor_path}/**"
    if recursive_pattern not in review_paths:
        raise CwError(
            "Vendor reference requires an exact recursive review path already present in the approved phase",
            ErrorCode.PROJECT_SCOPE_VIOLATION,
            details=recursive_pattern,
        )
    if not _scope_may_include_directory(vendor_path, phase):
        raise CwError("Vendor reference is outside the approved phase scope", ErrorCode.PROJECT_SCOPE_VIOLATION)
    for entry in entries:
        relative = entry.get("path") if isinstance(entry, dict) else None
        if not isinstance(relative, str):
            raise CwError("Vendor reference entry path is invalid", ErrorCode.INTEGRITY_ERROR)
        candidate = f"{vendor_path}/{relative}"
        if not _scope_matches(candidate, phase):
            raise CwError(
                "Vendor reference entry is outside the approved phase scope",
                ErrorCode.PROJECT_SCOPE_VIOLATION,
                details=candidate,
            )
    scope = {"artifacts": artifacts, "review_paths": review_paths}
    return {
        "scope": scope,
        "scope_sha256": _digest(scope),
        "reference_paths": sorted({*required_files, vendor_path}),
    }


def _context(
    root: Path,
    phase_id: str,
    reference: dict[str, Any],
    entries: list[dict[str, Any]],
    *,
    allow_pending_transaction: bool = False,
) -> tuple[dict[str, Any], dict[str, Any], Any, Phase]:
    if not allow_pending_transaction:
        transaction_path = root / _REFERENCE_TRANSACTION
        if transaction_path.exists() or transaction_path.is_symlink():
            raise CwError("A content reference transaction requires explicit recovery", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
    workflow_sha_before = workflow_hash(root / ".codex/workflow/phases.yaml")
    state_sha_before = sha256_file(root / ".cw/state.json")
    workflow = load_workflow(root)
    from cw.core.state import load_state, validate_state

    state = load_state(root)
    validate_state(root, state, workflow)
    try:
        phase = workflow.phase(phase_id)
    except KeyError as exc:
        raise CwError("Content reference phase is not in the active plan", ErrorCode.INVALID_STATE) from exc
    _check_eligibility(root, workflow, state, phase)
    revision_id, revision_sha256 = active_revision(root, state, workflow)
    completion_sha256 = contract_hash(workflow.completion_target) if workflow.completion_target else None
    scope = _scope_context(root, phase, reference, entries)
    context = {
        "project_id": workflow.id,
        "workflow_sha256": workflow_hash(root / ".codex/workflow/phases.yaml"),
        "phase_id": phase.id,
        "plan_revision_id": revision_id,
        "plan_revision_sha256": revision_sha256,
        "completion_contract_sha256": completion_sha256,
        **scope,
        "policy_id": _POLICY_BODY["policy_id"],
        "policy_sha256": _POLICY_SHA256,
    }
    if (
        workflow_hash(root / ".codex/workflow/phases.yaml") != workflow_sha_before
        or sha256_file(root / ".cw/state.json") != state_sha_before
    ):
        raise CwError("Workflow context changed while it was inspected", ErrorCode.OPERATION_CONFLICT)
    return context, state, workflow, phase


def _proposal_path(root: Path, proposal_id: str) -> Path:
    if _PROPOSAL_ID.fullmatch(proposal_id) is None:
        raise CwError("Content reference proposal ID is invalid", ErrorCode.INTEGRITY_ERROR)
    directory = safe_directory(root / REFERENCE_PROPOSALS, REFERENCE_PROPOSALS)
    path = directory / f"{proposal_id}.json"
    safe_file(path, f"{REFERENCE_PROPOSALS}/{proposal_id}.json", required=True)
    return path


def _reference_path(root: Path, reference_id: str) -> Path:
    if _REFERENCE_ID.fullmatch(reference_id) is None:
        raise CwError("Governed content reference ID is invalid", ErrorCode.INTEGRITY_ERROR)
    directory = safe_directory(root / REFERENCES, REFERENCES)
    path = directory / f"{reference_id}.json"
    safe_file(path, f"{REFERENCES}/{reference_id}.json", required=True)
    return path


def _make_proposal(
    *, context: dict[str, Any], expected_state_sha256: str, reference: dict[str, Any],
    entries: list[dict[str, Any]], reference_sha256: str, source_claim: str | None,
    source_file_sha256: str, source_locator_sha256: str, source_bytes: int,
    reason: str, operator: str,
) -> dict[str, Any]:
    if not isinstance(reason, str) or not reason.strip() or len(reason.encode("utf-8")) > 4096:
        raise CwError("Content reference proposal requires a bounded reason", ErrorCode.USAGE_ERROR, exit_code=2)
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", operator):
        raise CwError("Content reference operator identity is invalid", ErrorCode.AUTHORIZATION_REQUIRED)
    body: dict[str, Any] = {
        "schema": CONTENT_REFERENCE_PROPOSAL_SCHEMA,
        "proposal_id": "",
        "proposal_sha256": "",
        "reference_kind": "cargo-vendor",
        "project_id": context["project_id"],
        "phase_id": context["phase_id"],
        "expected_workflow_sha256": context["workflow_sha256"],
        "expected_state_sha256": expected_state_sha256,
        "plan_revision_id": context["plan_revision_id"],
        "plan_revision_sha256": context["plan_revision_sha256"],
        "completion_contract_sha256": context["completion_contract_sha256"],
        "scope": context["scope"],
        "scope_sha256": context["scope_sha256"],
        "reference_paths": context["reference_paths"],
        "policy_id": context["policy_id"],
        "policy_sha256": context["policy_sha256"],
        "reference_document": reference,
        "reference_sha256": reference_sha256,
        "expected_entries": entries,
        "source": {
            "kind": "operator_supplied_external_file",
            "source_claim": source_claim,
            "source_file_sha256": source_file_sha256,
            "source_locator_sha256": source_locator_sha256,
            "source_bytes": source_bytes,
            "authenticity": "NOT_ASSESSED",
            "provenance": "OPERATOR_DECLARED_ONLY",
        },
        "reason": reason.strip(),
        "operator": operator,
        "authorization_required": True,
        "authority_effect": "none",
        "created_at": utc_now(),
    }
    body["proposal_sha256"] = _proposal_digest(body)
    body["proposal_id"] = "gcrp-" + body["proposal_sha256"].removeprefix("sha256:")
    return body


def _read_proposal(root: Path, proposal_id: str) -> dict[str, Any]:
    path = _proposal_path(root, proposal_id)
    payload = _secure_json(root, path.relative_to(root).as_posix(), maximum_bytes=_MAX_INPUT_BYTES * 3)
    required = {
        "schema", "proposal_id", "proposal_sha256", "reference_kind", "project_id", "phase_id",
        "expected_workflow_sha256", "expected_state_sha256", "plan_revision_id", "plan_revision_sha256",
        "completion_contract_sha256", "scope", "scope_sha256", "reference_paths", "policy_id",
        "policy_sha256", "reference_document", "reference_sha256", "expected_entries", "source", "reason",
        "operator", "authorization_required", "authority_effect", "created_at",
    }
    if (
        not isinstance(payload, dict) or set(payload) != required
        or payload.get("schema") != CONTENT_REFERENCE_PROPOSAL_SCHEMA
        or payload.get("proposal_id") != proposal_id
        or payload.get("proposal_sha256") != _proposal_digest(payload)
        or proposal_id != "gcrp-" + str(payload.get("proposal_sha256", "")).removeprefix("sha256:")
        or payload.get("reference_kind") != "cargo-vendor"
        or payload.get("policy_id") != _POLICY_BODY["policy_id"]
        or payload.get("policy_sha256") != _POLICY_SHA256
        or payload.get("authorization_required") is not True
        or payload.get("authority_effect") != "none"
        or not isinstance(payload.get("scope"), dict)
        or set(payload["scope"]) != {"artifacts", "review_paths"}
        or not all(isinstance(item, str) for values in payload["scope"].values() if isinstance(values, list) for item in values)
        or any(not isinstance(values, list) for values in payload["scope"].values())
        or not isinstance(payload.get("reference_paths"), list)
        or not isinstance(payload.get("source"), dict)
        or set(payload["source"]) != {
            "kind", "source_claim", "source_file_sha256", "source_locator_sha256", "source_bytes",
            "authenticity", "provenance",
        }
        or payload["source"].get("kind") != "operator_supplied_external_file"
        or not isinstance(payload.get("reason"), str)
        or not payload["reason"].strip()
        or not isinstance(payload.get("operator"), str)
        or re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", payload.get("operator", "")) is None
        or not isinstance(payload.get("created_at"), str)
    ):
        raise CwError("Content reference proposal integrity check failed", ErrorCode.INTEGRITY_ERROR)
    reference, entries, reference_sha, source_claim = _validate_input_document({
        "schema": CONTENT_REFERENCE_INPUT_SCHEMA,
        "reference": payload["reference_document"],
        "expected_entries": payload["expected_entries"],
        **({"source_claim": payload["source"].get("source_claim")} if payload["source"].get("source_claim") is not None else {}),
    })
    if (
        reference != payload["reference_document"] or entries != payload["expected_entries"]
        or reference_sha != payload["reference_sha256"]
        or source_claim != payload["source"].get("source_claim")
        or not all(isinstance(payload.get(key), str) and _SHA256.fullmatch(payload[key]) for key in (
            "expected_workflow_sha256", "expected_state_sha256", "plan_revision_sha256", "scope_sha256", "reference_sha256",
        ))
        or (payload.get("completion_contract_sha256") is not None and (
            not isinstance(payload["completion_contract_sha256"], str)
            or _SHA256.fullmatch(payload["completion_contract_sha256"]) is None
        ))
        or payload["scope_sha256"] != _digest(payload["scope"])
        or payload["source"].get("authenticity") != "NOT_ASSESSED"
        or payload["source"].get("provenance") != "OPERATOR_DECLARED_ONLY"
        or isinstance(payload["source"].get("source_bytes"), bool)
        or not isinstance(payload["source"].get("source_bytes"), int)
        or not 1 <= payload["source"]["source_bytes"] <= _MAX_INPUT_BYTES
        or (payload["source"].get("source_claim") is not None and (
            not isinstance(payload["source"]["source_claim"], str)
            or not payload["source"]["source_claim"].strip()
            or len(payload["source"]["source_claim"].encode("utf-8")) > _MAX_SOURCE_CLAIM_BYTES
        ))
        or not all(isinstance(payload["source"].get(key), str) and _SHA256.fullmatch(payload["source"][key]) for key in (
            "source_file_sha256", "source_locator_sha256",
        ))
    ):
        raise CwError("Content reference proposal contract is invalid", ErrorCode.INTEGRITY_ERROR)
    return payload


def prepare_content_reference_proposal(
    root: Path, phase_id: str, source_file: Path, reason: str, *, operator: str = "local-operator",
) -> dict[str, Any]:
    raw, locator_sha256 = _read_external_file(root, source_file)
    try:
        document = json.loads(
            raw.decode("utf-8", errors="strict"),
            object_pairs_hook=_reject_duplicate_pairs,
            parse_constant=_reject_json_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError) as exc:
        raise CwError("External content reference is not strict bounded JSON", ErrorCode.INTEGRITY_ERROR) from exc
    reference, entries, reference_sha256, source_claim = _validate_input_document(document)
    state_sha256 = sha256_file(root / ".cw/state.json")
    context, state, _, _ = _context(root, phase_id, reference, entries)
    if sha256_file(root / ".cw/state.json") != state_sha256:
        raise CwError("Workflow state changed while the reference proposal was prepared", ErrorCode.OPERATION_CONFLICT)
    body = _make_proposal(
        context=context,
        expected_state_sha256=state_sha256,
        reference=reference,
        entries=entries,
        reference_sha256=reference_sha256,
        source_claim=source_claim,
        source_file_sha256=f"sha256:{hashlib.sha256(raw).hexdigest()}",
        source_locator_sha256=locator_sha256,
        source_bytes=len(raw),
        reason=reason,
        operator=operator,
    )
    _ = state
    return _public_proposal(body)


def _public_proposal(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        **payload,
        "status": "PENDING",
        "approval_required": True,
        "automatic_approval": False,
        "next_action": "Inspect this exact reference proposal and authorize its proposal SHA-256 before applying it.",
    }


def create_content_reference_proposal(
    root: Path, phase_id: str, source_file: Path, reason: str, *, operator: str = "local-operator",
) -> dict[str, Any]:
    expected_workflow = workflow_hash(root / ".codex/workflow/phases.yaml")
    expected_state = sha256_file(root / ".cw/state.json")
    with operation_lock(root, "content-reference-propose"):
        if (
            workflow_hash(root / ".codex/workflow/phases.yaml") != expected_workflow
            or sha256_file(root / ".cw/state.json") != expected_state
        ):
            raise CwError("Workflow context changed before reference proposal", ErrorCode.OPERATION_CONFLICT)
        prepared = prepare_content_reference_proposal(root, phase_id, source_file, reason, operator=operator)
        if (
            workflow_hash(root / ".codex/workflow/phases.yaml") != expected_workflow
            or sha256_file(root / ".cw/state.json") != expected_state
        ):
            raise CwError("Workflow context changed while the reference was inspected", ErrorCode.OPERATION_CONFLICT)
        path = root / REFERENCE_PROPOSALS / f"{prepared['proposal_id']}.json"
        safe_directory(path.parent, REFERENCE_PROPOSALS, create=True)
        if path.exists() or path.is_symlink():
            existing = _read_proposal(root, prepared["proposal_id"])
            if existing != {key: value for key, value in prepared.items() if key not in {"status", "approval_required", "automatic_approval", "next_action"}}:
                raise CwError("Content reference proposal identity collision", ErrorCode.INTEGRITY_ERROR)
        else:
            atomic_json_new(path, {key: value for key, value in prepared.items() if key not in {"status", "approval_required", "automatic_approval", "next_action"}})
        return _public_proposal(_read_proposal(root, prepared["proposal_id"])) | {
            "proposal_reference": path.relative_to(root).as_posix(), "persisted": True,
        }


def show_content_reference_proposal(root: Path, proposal_id: str) -> dict[str, Any]:
    payload = _read_proposal(root, proposal_id)
    stale: list[str] = []
    try:
        context, _, _, _ = _context(
            root, str(payload["phase_id"]), payload["reference_document"], payload["expected_entries"],
        )
        if context != {
            "project_id": payload["project_id"],
            "workflow_sha256": payload["expected_workflow_sha256"],
            "phase_id": payload["phase_id"],
            "plan_revision_id": payload["plan_revision_id"],
            "plan_revision_sha256": payload["plan_revision_sha256"],
            "completion_contract_sha256": payload["completion_contract_sha256"],
            "scope": payload["scope"],
            "scope_sha256": payload["scope_sha256"],
            "reference_paths": payload["reference_paths"],
            "policy_id": payload["policy_id"],
            "policy_sha256": payload["policy_sha256"],
        }:
            stale.append("workflow, phase, plan revision, scope, policy, or Completion Contract changed")
        if sha256_file(root / ".cw/state.json") != payload["expected_state_sha256"]:
            stale.append("workflow state changed")
    except (CwError, OSError):
        stale.append("current workflow context cannot be verified")
    result = _public_proposal(payload)
    result.update({
        "status": "STALE" if stale else "PENDING",
        "stale_reasons": stale,
        "current_workflow_sha256": workflow_hash(root / ".codex/workflow/phases.yaml"),
        "current_state_sha256": sha256_file(root / ".cw/state.json"),
    })
    return result


def _record_path(root: Path, reference_id: str) -> Path:
    if _REFERENCE_ID.fullmatch(reference_id) is None:
        raise CwError("Governed content reference ID is invalid", ErrorCode.INTEGRITY_ERROR)
    directory = safe_directory(root / REFERENCES, REFERENCES)
    path = directory / f"{reference_id}.json"
    safe_file(path, f"{REFERENCES}/{reference_id}.json", required=True)
    return path


def _read_record(root: Path, reference_id: str) -> dict[str, Any]:
    path = _record_path(root, reference_id)
    record = _secure_json(root, path.relative_to(root).as_posix(), maximum_bytes=_MAX_INPUT_BYTES * 3)
    required = {
        "schema", "reference_id", "reference_kind", "proposal_id", "proposal_sha256", "project_id",
        "phase_id", "reference_document", "reference_sha256", "expected_entries", "source", "context",
        "authorized_at", "authorization", "record_sha256", "receipt",
    }
    if (
        not isinstance(record, dict) or set(record) != required
        or record.get("schema") != GOVERNED_CONTENT_REFERENCE_SCHEMA
    ):
        raise CwError("Governed content reference schema is invalid", ErrorCode.INTEGRITY_ERROR)
    receipt = record.get("receipt")
    receipt_required = {
        "schema", "reference_id", "proposal_id", "proposal_sha256", "reference_sha256", "context_sha256",
        "policy_sha256", "record_sha256", "authorization", "backup", "backup_state_sha256",
        "previous_state_sha256", "applied_at", "authority_effect", "receipt_sha256",
    }
    context = record.get("context")
    context_required = {
        "project_id", "workflow_sha256", "phase_id", "plan_revision_id", "plan_revision_sha256",
        "completion_contract_sha256", "scope", "scope_sha256", "reference_paths", "policy_id", "policy_sha256",
    }
    if (
        not isinstance(receipt, dict) or set(receipt) != receipt_required
        or not isinstance(context, dict) or set(context) != context_required
        or receipt.get("schema") != CONTENT_REFERENCE_RECEIPT_SCHEMA
        or receipt.get("receipt_sha256") != _receipt_digest(receipt)
        or record.get("record_sha256") != _record_digest(record)
        or record.get("reference_id") != reference_id
        or reference_id != "gcr-" + str(record.get("proposal_sha256", "")).removeprefix("sha256:")
        or receipt.get("record_sha256") != record.get("record_sha256")
        or receipt.get("proposal_id") != record.get("proposal_id")
        or receipt.get("proposal_sha256") != record.get("proposal_sha256")
        or receipt.get("reference_sha256") != record.get("reference_sha256")
        or receipt.get("context_sha256") != _digest(context)
        or receipt.get("authorization") != record.get("authorization")
        or receipt.get("policy_sha256") != context.get("policy_sha256")
        or receipt.get("authority_effect") != "none"
        or receipt.get("applied_at") != record.get("authorized_at")
    ):
        raise CwError("Governed content reference receipt integrity failed", ErrorCode.INTEGRITY_ERROR)
    proposal_id = record.get("proposal_id")
    proposal = _read_proposal(root, proposal_id) if isinstance(proposal_id, str) else None
    expected_context = None if proposal is None else {
        "project_id": proposal["project_id"],
        "workflow_sha256": proposal["expected_workflow_sha256"],
        "phase_id": proposal["phase_id"],
        "plan_revision_id": proposal["plan_revision_id"],
        "plan_revision_sha256": proposal["plan_revision_sha256"],
        "completion_contract_sha256": proposal["completion_contract_sha256"],
        "scope": proposal["scope"],
        "scope_sha256": proposal["scope_sha256"],
        "reference_paths": proposal["reference_paths"],
        "policy_id": proposal["policy_id"],
        "policy_sha256": proposal["policy_sha256"],
    }
    authorization = record.get("authorization")
    if (
        proposal is None
        or proposal.get("proposal_sha256") != record.get("proposal_sha256")
        or record.get("reference_id") != "gcr-" + proposal["proposal_sha256"].removeprefix("sha256:")
        or record.get("reference_kind") != proposal.get("reference_kind")
        or record.get("project_id") != proposal.get("project_id")
        or record.get("phase_id") != proposal.get("phase_id")
        or record.get("reference_document") != proposal.get("reference_document")
        or record.get("reference_sha256") != proposal.get("reference_sha256")
        or record.get("expected_entries") != proposal.get("expected_entries")
        or record.get("source") != proposal.get("source")
        or context != expected_context
        or not _authorization_evidence_matches(authorization, proposal, applied_at=record.get("authorized_at"))
    ):
        raise CwError("Governed content reference does not match its exact authorized proposal", ErrorCode.INTEGRITY_ERROR)
    backup = receipt.get("backup")
    if not isinstance(backup, str) or not re.fullmatch(r"\.cw/backups/[A-Za-z0-9._-]+", backup):
        raise CwError("Governed content reference backup identity is invalid", ErrorCode.INTEGRITY_ERROR)
    try:
        backup_state_digest = _backup_state_sha256(root, backup)
    except CwError as exc:
        raise CwError("Governed content reference backup integrity failed", ErrorCode.INTEGRITY_ERROR) from exc
    if backup_state_digest != receipt.get("backup_state_sha256"):
        raise CwError("Governed content reference backup integrity failed", ErrorCode.INTEGRITY_ERROR)
    if receipt.get("previous_state_sha256") != backup_state_digest:
        raise CwError("Governed content reference pre-application state is inconsistent", ErrorCode.INTEGRITY_ERROR)
    source = record["source"]
    source_claim = source.get("source_claim")
    reference, entries, reference_sha, _ = _validate_input_document({
        "schema": CONTENT_REFERENCE_INPUT_SCHEMA,
        "reference": record.get("reference_document"),
        "expected_entries": record.get("expected_entries"),
        **({"source_claim": source_claim} if source_claim is not None else {}),
    })
    if (
        reference != record.get("reference_document") or entries != record.get("expected_entries")
        or reference_sha != record.get("reference_sha256")
        or record.get("reference_kind") != "cargo-vendor"
    ):
        raise CwError("Governed content reference content or context is invalid", ErrorCode.INTEGRITY_ERROR)
    return record


def _record_from_proposal(
    proposal: dict[str, Any], authorization_evidence: dict[str, str],
    backup: str, backup_state_sha256: str, previous_state_sha256: str,
    applied_at: str,
) -> dict[str, Any]:
    context = {
        "project_id": proposal["project_id"],
        "workflow_sha256": proposal["expected_workflow_sha256"],
        "phase_id": proposal["phase_id"],
        "plan_revision_id": proposal["plan_revision_id"],
        "plan_revision_sha256": proposal["plan_revision_sha256"],
        "completion_contract_sha256": proposal["completion_contract_sha256"],
        "scope": proposal["scope"],
        "scope_sha256": proposal["scope_sha256"],
        "reference_paths": proposal["reference_paths"],
        "policy_id": proposal["policy_id"],
        "policy_sha256": proposal["policy_sha256"],
    }
    body: dict[str, Any] = {
        "schema": GOVERNED_CONTENT_REFERENCE_SCHEMA,
        "reference_id": "gcr-" + proposal["proposal_sha256"].removeprefix("sha256:"),
        "reference_kind": proposal["reference_kind"],
        "proposal_id": proposal["proposal_id"],
        "proposal_sha256": proposal["proposal_sha256"],
        "project_id": proposal["project_id"],
        "phase_id": proposal["phase_id"],
        "reference_document": proposal["reference_document"],
        "reference_sha256": proposal["reference_sha256"],
        "expected_entries": proposal["expected_entries"],
        "source": proposal["source"],
        "context": context,
        "authorized_at": applied_at,
        "authorization": authorization_evidence,
        "record_sha256": "",
        "receipt": {},
    }
    body["record_sha256"] = _record_digest(body)
    receipt: dict[str, Any] = {
        "schema": CONTENT_REFERENCE_RECEIPT_SCHEMA,
        "reference_id": body["reference_id"],
        "proposal_id": proposal["proposal_id"],
        "proposal_sha256": proposal["proposal_sha256"],
        "reference_sha256": proposal["reference_sha256"],
        "context_sha256": _digest(context),
        "policy_sha256": proposal["policy_sha256"],
        "record_sha256": body["record_sha256"],
        "authorization": authorization_evidence,
        "backup": backup,
        "backup_state_sha256": backup_state_sha256,
        "previous_state_sha256": previous_state_sha256,
        "applied_at": applied_at,
        "authority_effect": "none",
        "receipt_sha256": "",
    }
    receipt["receipt_sha256"] = _receipt_digest(receipt)
    body["receipt"] = receipt
    return body


def apply_content_reference_proposal(
    root: Path, proposal_id: str, proposal_sha256: str, authorization: OperationContext,
) -> dict[str, Any]:
    if (
        not isinstance(proposal_sha256, str) or _SHA256.fullmatch(proposal_sha256) is None
        or authorization.requested_capability != CONTENT_REFERENCE_AUTHORIZATION
        or authorization.operation_id != proposal_id
        or authorization.actor != getattr(authorization.authorization, "actor", None)
    ):
        raise CwError("Authorization is not bound to this exact content reference proposal", ErrorCode.AUTHORIZATION_REQUIRED)
    grant = validate_authorization(
        authorization.authorization, action=CONTENT_REFERENCE_AUTHORIZATION, resource_id=proposal_sha256,
    )
    if grant.operation_id != proposal_id:
        raise CwError("Content reference authorization operation ID mismatch", ErrorCode.AUTHORIZATION_REQUIRED)
    with operation_lock(root, "content-reference-apply"):
        transaction_path = root / _REFERENCE_TRANSACTION
        if transaction_path.exists() or transaction_path.is_symlink():
            raise CwError("A content reference transaction requires explicit recovery", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
        proposal = _read_proposal(root, proposal_id)
        if proposal["proposal_sha256"] != proposal_sha256:
            raise CwError("Content reference proposal SHA-256 mismatch", ErrorCode.OPERATION_CONFLICT)
        reference_id = "gcr-" + proposal_sha256.removeprefix("sha256:")
        record_path = root / REFERENCES / f"{reference_id}.json"
        if record_path.exists() or record_path.is_symlink():
            existing = _read_record(root, reference_id)
            if existing.get("proposal_sha256") != proposal_sha256:
                raise CwError("Content reference identity collision", ErrorCode.INTEGRITY_ERROR)
            return {
                "status": "ALREADY_AUTHORIZED",
                "idempotent_replay": True,
                "reference_id": reference_id,
                "reference_sha256": existing["reference_sha256"],
                "receipt_sha256": existing["receipt"]["receipt_sha256"],
                "authority_effect": "none",
            }
        current_context, _, _, _ = _context(
            root, str(proposal["phase_id"]), proposal["reference_document"], proposal["expected_entries"],
        )
        expected_context = {key: proposal[key] for key in (
            "project_id", "expected_workflow_sha256", "phase_id", "plan_revision_id", "plan_revision_sha256",
            "completion_contract_sha256", "scope", "scope_sha256", "reference_paths", "policy_id", "policy_sha256",
        )}
        expected_context["workflow_sha256"] = expected_context.pop("expected_workflow_sha256")
        if current_context != expected_context or sha256_file(root / ".cw/state.json") != proposal["expected_state_sha256"]:
            raise CwError("Content reference proposal is stale; prepare a new exact proposal", ErrorCode.OPERATION_CONFLICT)
        backup = backup_metadata(root)
        backup_relative = backup.relative_to(root).as_posix()
        previous_state_sha256 = sha256_file(root / ".cw/state.json")
        backup_state_sha256 = sha256_file(backup / "state.json")
        if previous_state_sha256 != proposal["expected_state_sha256"] or backup_state_sha256 != previous_state_sha256:
            raise CwError("Content reference state changed during backup", ErrorCode.OPERATION_CONFLICT)
        # Revalidate context and CAS after the backup, immediately before the
        # single atomic record creation. Cooperative locking is not claimed to
        # exclude external writers; a last-moment mismatch fails closed.
        current_context, _, _, _ = _context(
            root, str(proposal["phase_id"]), proposal["reference_document"], proposal["expected_entries"],
        )
        grant = validate_authorization(
            authorization.authorization, action=CONTENT_REFERENCE_AUTHORIZATION, resource_id=proposal_sha256,
        )
        if grant.operation_id != proposal_id or grant.actor != authorization.actor:
            raise CwError("Authorization changed before durable application", ErrorCode.AUTHORIZATION_REQUIRED)
        if current_context != expected_context or sha256_file(root / ".cw/state.json") != previous_state_sha256:
            raise CwError("Content reference context changed before durable application", ErrorCode.OPERATION_CONFLICT)
        applied_at = utc_now()
        authorization_evidence = grant.as_evidence()
        if not _authorization_evidence_matches(authorization_evidence, proposal, applied_at=applied_at):
            raise CwError("Authorization expired before the content reference transaction was prepared", ErrorCode.AUTHORIZATION_REQUIRED)
        transaction: dict[str, Any] = {
            "schema": "cw.content-reference-transaction.v1",
            "proposal_id": proposal_id,
            "proposal_sha256": proposal_sha256,
            "reference_id": reference_id,
            "authorization": authorization_evidence,
            "backup": backup_relative,
            "backup_state_sha256": backup_state_sha256,
            "previous_state_sha256": previous_state_sha256,
            "applied_at": applied_at,
        }
        transaction["transaction_sha256"] = _digest(transaction)
        atomic_json_new(transaction_path, transaction)
        record = _record_from_proposal(
            proposal, authorization_evidence, backup_relative, backup_state_sha256,
            previous_state_sha256, applied_at,
        )
        directory = safe_directory(root / REFERENCES, REFERENCES, create=True)
        target = directory / f"{reference_id}.json"
        atomic_json_new(target, record)
        _read_record(root, reference_id)
        transaction_path.unlink()
        return {
            "status": "AUTHORIZED_REFERENCE",
            "idempotent_replay": False,
            "reference_id": reference_id,
            "reference_sha256": proposal["reference_sha256"],
            "receipt": target.relative_to(root).as_posix(),
            "receipt_sha256": record["receipt"]["receipt_sha256"],
            "backup": backup_relative,
            "authority_effect": "none",
            "next_action": "Use this reference only with its exact current workflow context; it does not authorize adoption or create readiness or a gate.",
        }


def recover_content_reference_transaction(root: Path) -> dict[str, Any] | None:
    """Finish an already authorized single-reference transaction idempotently."""
    transaction_path = root / _REFERENCE_TRANSACTION
    if not transaction_path.exists() and not transaction_path.is_symlink():
        return None
    with operation_lock(root, "content-reference-recover"):
        if not transaction_path.exists() and not transaction_path.is_symlink():
            return None
        transaction = _secure_json(root, _REFERENCE_TRANSACTION, maximum_bytes=64 * 1024)
        required = {
            "schema", "proposal_id", "proposal_sha256", "reference_id", "authorization", "backup",
            "backup_state_sha256", "previous_state_sha256", "applied_at", "transaction_sha256",
        }
        if (
            not isinstance(transaction, dict) or set(transaction) != required
            or transaction.get("schema") != "cw.content-reference-transaction.v1"
            or transaction.get("transaction_sha256") != _digest({key: value for key, value in transaction.items() if key != "transaction_sha256"})
            or not isinstance(transaction.get("proposal_id"), str)
            or not isinstance(transaction.get("proposal_sha256"), str)
        ):
            raise CwError("Content reference transaction integrity failed", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
        proposal = _read_proposal(root, transaction["proposal_id"])
        if (
            proposal["proposal_sha256"] != transaction["proposal_sha256"]
            or transaction["reference_id"] != "gcr-" + transaction["proposal_sha256"].removeprefix("sha256:")
            or not _authorization_evidence_matches(transaction.get("authorization"), proposal)
            or not isinstance(transaction.get("applied_at"), str)
            or not isinstance(transaction.get("backup"), str)
            or not isinstance(transaction.get("previous_state_sha256"), str)
        ):
            raise CwError("Content reference transaction is not bound to its exact authorized proposal", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
        try:
            backup_state_sha256 = _backup_state_sha256(root, transaction["backup"])
        except (CwError, TypeError) as exc:
            raise CwError("Content reference transaction backup is unavailable", ErrorCode.TRANSACTION_RECOVERY_REQUIRED) from exc
        if backup_state_sha256 != transaction["backup_state_sha256"]:
            raise CwError("Content reference transaction backup changed", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
        if (
            transaction["previous_state_sha256"] != backup_state_sha256
            or _SHA256.fullmatch(str(transaction["previous_state_sha256"])) is None
            or not _authorization_evidence_matches(
                transaction["authorization"], proposal, applied_at=transaction["applied_at"],
            )
        ):
            raise CwError("Content reference transaction evidence is inconsistent", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
        current_context, _, _, _ = _context(
            root, str(proposal["phase_id"]), proposal["reference_document"], proposal["expected_entries"],
            allow_pending_transaction=True,
        )
        expected_context = {
            "project_id": proposal["project_id"],
            "workflow_sha256": proposal["expected_workflow_sha256"],
            "phase_id": proposal["phase_id"],
            "plan_revision_id": proposal["plan_revision_id"],
            "plan_revision_sha256": proposal["plan_revision_sha256"],
            "completion_contract_sha256": proposal["completion_contract_sha256"],
            "scope": proposal["scope"],
            "scope_sha256": proposal["scope_sha256"],
            "reference_paths": proposal["reference_paths"],
            "policy_id": proposal["policy_id"],
            "policy_sha256": proposal["policy_sha256"],
        }
        if (
            current_context != expected_context
            or sha256_file(root / ".cw/state.json") != transaction["previous_state_sha256"]
        ):
            raise CwError("Content reference transaction context changed; recovery is blocked", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
        reference_id = transaction["reference_id"]
        target = root / REFERENCES / f"{reference_id}.json"
        if target.exists() or target.is_symlink():
            record = _read_record(root, reference_id)
            if record.get("proposal_sha256") != transaction["proposal_sha256"]:
                raise CwError("Content reference recovery found a conflicting record", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
        else:
            record = _record_from_proposal(
                proposal, transaction["authorization"], transaction["backup"],
                transaction["backup_state_sha256"], transaction["previous_state_sha256"],
                transaction["applied_at"],
            )
            safe_directory(target.parent, REFERENCES, create=True)
            atomic_json_new(target, record)
            _read_record(root, reference_id)
        transaction_path.unlink()
        return {
            "status": "RECOVERED",
            "reference_id": reference_id,
            "proposal_id": proposal["proposal_id"],
            "receipt_sha256": record["receipt"]["receipt_sha256"],
            "authority_effect": "none",
        }


def show_governed_content_reference(root: Path, reference_id: str) -> dict[str, Any]:
    record = _read_record(root, reference_id)
    context = record["context"]
    status = "CURRENT"
    stale_reason = None
    try:
        current, _, _, _ = _context(
            root, str(record["phase_id"]), record["reference_document"], record["expected_entries"],
        )
        expected = {
            "project_id": context["project_id"],
            "workflow_sha256": context["workflow_sha256"],
            "phase_id": context["phase_id"],
            "plan_revision_id": context["plan_revision_id"],
            "plan_revision_sha256": context["plan_revision_sha256"],
            "completion_contract_sha256": context["completion_contract_sha256"],
            "scope": context["scope"],
            "scope_sha256": context["scope_sha256"],
            "reference_paths": context["reference_paths"],
            "policy_id": context["policy_id"],
            "policy_sha256": context["policy_sha256"],
        }
        if current != expected:
            status, stale_reason = "STALE", "workflow, plan revision, phase scope, policy, or Completion Contract changed"
    except CwError:
        status, stale_reason = "STALE", "current workflow context cannot be verified"
    return {
        "schema": record["schema"],
        "reference_id": reference_id,
        "reference_kind": record["reference_kind"],
        "reference_sha256": record["reference_sha256"],
        "reference_document": record["reference_document"],
        "expected_entries": record["expected_entries"],
        "source": record["source"],
        "context": record["context"],
        "authorization": record["authorization"],
        "receipt": record["receipt"],
        "status": status,
        "stale_reason": stale_reason,
        "authority_effect": "none",
        "next_action": "A reference authorizes only this comparison baseline; candidate adoption and phase review remain separate operations.",
    }


def audit_content_reference_storage(root: Path) -> None:
    """Validate persisted reference proposals and records without granting authority."""
    for relative, directory_name, identifier_pattern, reader in (
        (REFERENCE_PROPOSALS, "proposal", _PROPOSAL_ID, _read_proposal),
        (REFERENCES, "reference", _REFERENCE_ID, _read_record),
    ):
        path = root / relative
        if not path.exists() and not path.is_symlink():
            continue
        directory = safe_directory(path, relative)
        for entry in directory.iterdir():
            if (
                entry.is_symlink() or not entry.is_file() or entry.suffix != ".json"
                or identifier_pattern.fullmatch(entry.stem) is None
            ):
                raise CwError(
                    f"Unexpected governed content {directory_name} entry: {entry.name}",
                    ErrorCode.INTEGRITY_ERROR,
                )
            reader(root, entry.stem)


def load_current_governed_content_reference(
    root: Path, reference_id: str, *, project_id: str, phase_id: str,
    workflow_sha256: str, plan_revision_id: str, plan_revision_sha256: str,
    completion_contract_sha256: str | None, scope: dict[str, Any], policy_sha256: str = _POLICY_SHA256,
) -> dict[str, Any]:
    """Load a receipt-valid reference only when all governing identities match."""
    record = _read_record(root, reference_id)
    context = record["context"]
    expected = {
        "project_id": project_id,
        "workflow_sha256": workflow_sha256,
        "phase_id": phase_id,
        "plan_revision_id": plan_revision_id,
        "plan_revision_sha256": plan_revision_sha256,
        "completion_contract_sha256": completion_contract_sha256,
        "scope": scope,
        "scope_sha256": _digest(scope),
        "policy_id": _POLICY_BODY["policy_id"],
        "policy_sha256": policy_sha256,
    }
    if {key: context.get(key) for key in expected} != expected:
        raise CwError("Governed content reference is stale or incompatible with the active context", ErrorCode.OPERATION_CONFLICT)
    if record.get("reference_kind") != "cargo-vendor":
        raise CwError("Governed content reference kind is unsupported", ErrorCode.SCHEMA_VALIDATION_ERROR)
    return record
