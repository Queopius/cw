from __future__ import annotations

import base64
import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from cw.core.completion import contract_payload
from cw.core.diagnostics import redact
from cw.core.errors import CwError, ErrorCode
from cw.core.models import Phase, Workflow
from cw.core.utils import load_json, safe_project_path, sha256_bytes, sha256_file

EVIDENCE_BUNDLE_SCHEMA = "cw.semantic-review-evidence.v1"
HIERARCHICAL_EVIDENCE_BUNDLE_SCHEMA = "cw.semantic-review-evidence.v2"
POLICY_EVIDENCE_BUNDLE_SCHEMA = "cw.semantic-review-evidence.v3"
COMPLETION_EVIDENCE_BUNDLE_SCHEMA = "cw.completion-review-evidence.v1"
MAX_ARTIFACT_BYTES = 1_048_576
MAX_BUNDLE_ARTIFACT_BYTES = 4_194_304
MAX_RUN_EVENT_BYTES = 16 * 1024 * 1024
MAX_RUN_EVENT_RECORDS = 100_000
MAX_RUN_EVENT_CHANGED_PATHS = 20_000
_READ_CHUNK_BYTES = 65_536


@dataclass(frozen=True, slots=True)
class SemanticReviewEvidenceBundle:
    """Immutable, canonical evidence passed to the semantic reviewer."""

    canonical_json: str
    sha256: str
    artifact_paths: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        payload = json.loads(self.canonical_json)
        if not isinstance(payload, dict):  # pragma: no cover - construction invariant
            raise TypeError("Semantic review evidence bundle is not an object")
        return payload


@dataclass(frozen=True, slots=True)
class CompletionReviewEvidenceBundle:
    """Immutable, bounded evidence for the workflow completion reviewer."""

    canonical_json: str
    sha256: str
    artifact_paths: tuple[str, ...]
    citation_paths: tuple[str, ...]
    artifact_hashes: dict[str, str]

    def to_dict(self) -> dict[str, Any]:
        payload = json.loads(self.canonical_json)
        if not isinstance(payload, dict):  # pragma: no cover - construction invariant
            raise TypeError("Completion review evidence bundle is not an object")
        return payload


def _unavailable(reason: str, *, artifact: str | None = None) -> CwError:
    details = f"reason={reason}"
    if artifact is not None:
        details += f"; artifact={artifact}"
    return CwError(
        "Semantic review evidence is unavailable",
        ErrorCode.REVIEW_EVIDENCE_UNAVAILABLE,
        "Correct the declared artifact evidence, then run: cw review",
        details=details,
    )


def _hierarchical_root_is_reviewed(path: str, review_paths: tuple[str, ...]) -> bool:
    """Return whether an exact recursive scope covers this aggregated root."""
    normalized_path = path.replace("\\", "/").removeprefix("./").rstrip("/")
    for pattern in review_paths:
        normalized = pattern.replace("\\", "/").removeprefix("./")
        if normalized == "**":
            return True
        if normalized.endswith("/**") and normalized[:-3].rstrip("/") == normalized_path:
            return True
        if normalized.endswith("/") and normalized[:-1] == normalized_path:
            return True
    return False


def _relative_artifact(value: str) -> Path:
    posix = PurePosixPath(value)
    windows = PureWindowsPath(value)
    if (
        not value
        or "\x00" in value
        or posix.is_absolute()
        or windows.is_absolute()
        or bool(windows.drive)
        or ".." in posix.parts
        or ".." in windows.parts
    ):
        raise _unavailable("unsafe_relative_path", artifact=value)
    path = Path(value)
    if not path.parts or path == Path("."):
        raise _unavailable("unsafe_relative_path", artifact=value)
    return path


def _read_artifact(
    root: Path,
    value: str,
    expected_sha256: str,
    *,
    max_file_bytes: int,
) -> tuple[bytes, os.stat_result]:
    relative = _relative_artifact(value)
    try:
        project_root = root.resolve(strict=True)
        candidate = root / relative
        resolved = candidate.resolve(strict=True)
        resolved.relative_to(project_root)
        metadata = candidate.lstat()
    except (OSError, ValueError) as exc:
        raise _unavailable("missing_or_outside_project", artifact=value) from exc
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
        raise _unavailable("not_a_regular_file", artifact=value)
    if metadata.st_size > max_file_bytes:
        raise _unavailable("per_file_size_limit", artifact=value)

    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(candidate, flags)
    except OSError as exc:
        raise _unavailable("safe_open_failed", artifact=value) from exc
    try:
        opened = os.fstat(descriptor)
        if (
            not stat.S_ISREG(opened.st_mode)
            or (opened.st_dev, opened.st_ino) != (metadata.st_dev, metadata.st_ino)
        ):
            raise _unavailable("file_identity_changed", artifact=value)
        chunks: list[bytes] = []
        size = 0
        while True:
            chunk = os.read(descriptor, min(_READ_CHUNK_BYTES, max_file_bytes + 1 - size))
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
            if size > max_file_bytes:
                raise _unavailable("per_file_size_limit", artifact=value)
        after = os.fstat(descriptor)
        if (after.st_dev, after.st_ino, after.st_size) != (
            opened.st_dev,
            opened.st_ino,
            size,
        ):
            raise _unavailable("file_changed_during_read", artifact=value)
    finally:
        os.close(descriptor)

    raw = b"".join(chunks)
    if sha256_bytes(raw) != expected_sha256:
        raise _unavailable("hash_mismatch", artifact=value)
    return raw, opened


def _normalize_text(raw: bytes, *, artifact: str) -> str:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _unavailable("artifact_is_not_utf8_text", artifact=artifact) from exc
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _criteria(phase: Phase) -> list[dict[str, str]]:
    return [
        {
            "id": criterion.id,
            "description": criterion.description,
            "severity": criterion.severity.value,
        }
        for criterion in phase.acceptance_criteria
    ]


def observed_change_evidence(
    root: Path,
    workflow: Workflow,
    phase: Phase,
    session: dict[str, Any] | None,
) -> list[dict[str, Any]] | None:
    """Return bounded, in-scope changes made during the active implementation.

    Legacy sessions without a managed run remain readable. New managed runs
    fail closed when their Git inventory is unavailable, or when a changed
    path is out of review scope or cannot be safely read.
    """
    if session is None or not isinstance(session.get("run_id"), str):
        return None

    from cw.core.workflow import _is_reviewed_path
    from cw.execution.changes import changed_project_paths, project_change_snapshot
    from cw.execution.runs import load_active_run, run_log_directory

    run_id = session["run_id"]
    active = load_active_run(root)
    run = active if isinstance(active, dict) and active.get("run_id") == run_id else None
    if run is None:
        summary_path = run_log_directory(root) / f"{run_id}.json"
        if summary_path.is_symlink() or not summary_path.is_file():
            raise _unavailable("implementation_run_evidence_missing")
        run = load_json(summary_path)
    if (
        not isinstance(run, dict)
        or run.get("role") != "implementation"
        or run.get("phase") != phase.id
        or run.get("session_id") != session.get("session_id")
    ):
        raise _unavailable("implementation_run_identity_mismatch")
    observation = run.get("project_change_observation")
    if not isinstance(observation, dict):
        return None
    reference = observation.get("baseline_reference")
    expected_baseline_sha256 = observation.get("baseline_sha256")
    if observation.get("status") not in {"tracking", "complete"}:
        raise _unavailable("project_change_inventory_unavailable")
    expected_reference = f".cw/logs/runs/{run_id}.changes.json"
    if (
        reference != expected_reference
        or not isinstance(expected_baseline_sha256, str)
        or not expected_baseline_sha256.startswith("sha256:")
    ):
        raise _unavailable("project_change_baseline_identity_invalid")
    baseline_path = safe_project_path(root, reference, must_exist=True)
    if (
        baseline_path.is_symlink()
        or not baseline_path.is_file()
        or sha256_file(baseline_path) != expected_baseline_sha256
    ):
        raise _unavailable("project_change_baseline_integrity_failed")
    baseline = load_json(baseline_path)
    before = baseline.get("snapshot") if isinstance(baseline, dict) else None
    if (
        not isinstance(baseline, dict)
        or set(baseline) != {"schema_version", "run_id", "snapshot"}
        or baseline.get("schema_version") != 1
        or baseline.get("run_id") != run_id
        or not isinstance(before, dict)
    ):
        raise _unavailable("project_change_baseline_invalid")
    after = project_change_snapshot(root)
    changes = changed_project_paths(before, after)
    if changes is None:
        raise _unavailable("project_change_inventory_unavailable")

    indexed: dict[str, dict[str, Any]] = {item["path"]: item for item in changes}
    event_path = run_log_directory(root) / f"{run_id}.jsonl"
    if event_path.exists() or event_path.is_symlink():
        if event_path.is_symlink() or not event_path.is_file():
            raise _unavailable("event_change_inventory_unsafe")
        try:
            with event_path.open("rb") as stream:
                event_data = stream.read(MAX_RUN_EVENT_BYTES + 1)
            if len(event_data) > MAX_RUN_EVENT_BYTES:
                raise _unavailable("event_change_inventory_too_large")
            event_lines = event_data.decode("utf-8").splitlines()
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise _unavailable("event_change_inventory_invalid") from exc
        if len(event_lines) > MAX_RUN_EVENT_RECORDS:
            raise _unavailable("event_change_inventory_too_many_records")
        changed_path_count = 0
        for line in event_lines:
            try:
                event = json.loads(line)
            except json.JSONDecodeError as exc:
                raise _unavailable("event_change_inventory_invalid") from exc
            if not isinstance(event, dict):
                raise _unavailable("event_change_record_invalid")
            if event.get("event_type") != "FILE_CHANGED":
                continue
            files = event.get("files")
            if not isinstance(files, list):
                raise _unavailable("event_change_inventory_invalid")
            changed_path_count += len(files)
            if changed_path_count > MAX_RUN_EVENT_CHANGED_PATHS:
                raise _unavailable("event_change_inventory_too_many_paths")
            for item in files:
                if (
                    not isinstance(item, dict)
                    or not isinstance(item.get("path"), str)
                    or not isinstance(item.get("kind"), str)
                ):
                    raise _unavailable("event_change_record_invalid")
                path = item["path"]
                if path == "[outside project]":
                    raise _unavailable("changed_path_outside_project")
                if path not in indexed:
                    indexed[path] = {"path": path, "kind": item["kind"]}

    additional: list[dict[str, Any]] = []
    for path, change in sorted(indexed.items()):
        try:
            relative = _relative_artifact(path)
            if relative.parts[0] in {".cw", ".codex", ".git"}:
                raise _unavailable("changed_path_is_workflow_metadata", artifact=path)
            hierarchical = change.get("hierarchical_inventory") is True
            if not _is_reviewed_path(path, phase.review_paths) and not (
                hierarchical and _hierarchical_root_is_reviewed(path, phase.review_paths)
            ):
                raise _unavailable("changed_path_outside_review_scope", artifact=path)
            if hierarchical:
                raise _unavailable(
                    "hierarchical_change_requires_governed_adoption", artifact=path,
                )
            candidate = safe_project_path(root, path, must_exist=True)
            metadata = candidate.lstat()
            if not stat.S_ISREG(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode):
                raise _unavailable("changed_path_is_not_regular_file", artifact=path)
            digest = sha256_file(candidate)
            additional.append({"path": path, "kind": str(change.get("kind") or "modified"), "sha256": digest})
        except CwError:
            raise
        except (OSError, ValueError) as exc:
            raise _unavailable("changed_path_cannot_be_verified", artifact=path) from exc
    return additional


def build_semantic_review_evidence_bundle(
    root: Path,
    workflow: Workflow,
    phase: Phase,
    readiness: dict[str, Any],
    receipt_reference: dict[str, Any],
    receipt: dict[str, Any],
    *,
    observed_changes: list[dict[str, Any]] | None = None,
    candidate_content_references: list[dict[str, Any]] | None = None,
    max_file_bytes: int = MAX_ARTIFACT_BYTES,
    max_total_bytes: int = MAX_BUNDLE_ARTIFACT_BYTES,
) -> SemanticReviewEvidenceBundle:
    """Build a bounded evidence bundle without executing project commands."""

    if max_file_bytes < 1 or max_total_bytes < 1:
        raise ValueError("Semantic review evidence limits must be positive")
    if readiness.get("verification_receipt") != receipt_reference:
        raise _unavailable("readiness_receipt_identity_mismatch")
    if readiness.get("phase") != phase.id or readiness.get("status") != "READY_FOR_REVIEW":
        raise _unavailable("readiness_identity_mismatch")
    if readiness.get("artifacts") != list(phase.artifacts):
        raise _unavailable("readiness_artifact_inventory_mismatch")
    identities = receipt.get("artifact_identities")
    if not isinstance(identities, dict) or set(identities) != set(phase.artifacts):
        raise _unavailable("receipt_artifact_inventory_mismatch")
    from cw.core.review_content_policy import (
        has_hierarchical_rules,
        hierarchical_rule_for_reference,
        review_content_policy_sha256,
        validate_review_content_policy,
    )

    try:
        validate_review_content_policy(phase.review_content_policy, phase.review_paths)
    except ValueError as exc:
        raise _unavailable("review_content_policy_invalid") from exc

    artifacts: list[dict[str, Any]] = []
    total_bytes = 0
    for value in phase.artifacts:
        expected_sha256 = identities.get(value)
        if not isinstance(expected_sha256, str):
            raise _unavailable("artifact_hash_missing", artifact=value)
        raw, _ = _read_artifact(
            root,
            value,
            expected_sha256,
            max_file_bytes=max_file_bytes,
        )
        total_bytes += len(raw)
        if total_bytes > max_total_bytes:
            raise _unavailable("global_size_limit")
        artifacts.append(
            {
                "path": value,
                "sha256": expected_sha256,
                "size_bytes": len(raw),
                "text_encoding": "utf-8",
                "text_normalization": "line-endings-to-lf",
                "content": _normalize_text(raw, artifact=value),
            }
        )

    supplemental: list[dict[str, Any] | list[Any]] = []
    binary_supplemental: list[dict[str, Any]] = []
    supplemental_paths: list[str] = []
    content_references = candidate_content_references or []
    if not isinstance(content_references, list) or len(content_references) > 1:
        raise _unavailable("candidate_content_reference_inventory_invalid")
    for reference in content_references:
        comparison = reference.get("comparison") if isinstance(reference, dict) else None
        file_count = reference.get("file_count") if isinstance(reference, dict) else None
        if (
            not isinstance(reference, dict)
            or reference.get("inventory_status") != "COMPLETE"
            or not isinstance(comparison, dict)
            or comparison.get("status") != "MATCH"
            or comparison.get("root_matches") is not True
            or any(
                type(comparison.get(key)) is not int or comparison[key] != 0
                for key in ("additional_count", "missing_count", "modified_count")
            )
            or reference.get("authorization") != "EXACT_GOVERNED_REFERENCE"
            or reference.get("authenticity") != "NOT_ASSESSED"
            or reference.get("provenance") != "NOT_ASSESSED"
            or reference.get("offline_closure") != "UNKNOWN"
            or reference.get("authority_effect") != "none"
            or not isinstance(reference.get("vendor_path"), str)
            or type(file_count) is not int
            or file_count < 1
            or type(reference.get("entry_count")) is not int
            or reference["entry_count"] < file_count
            or type(reference.get("review_file_bytes")) is not int
            or reference["review_file_bytes"] < 0
            or not re.fullmatch(r"gcr-[0-9a-f]{64}", str(reference.get("reference_id", "")))
            or any(
                not isinstance(reference.get(key), str)
                or re.fullmatch(r"sha256:[0-9a-f]{64}", reference[key]) is None
                for key in (
                    "reference_record_sha256", "reference_receipt_sha256", "reference_sha256",
                    "reference_manifest_sha256", "root_sha256",
                )
            )
        ):
            raise _unavailable("candidate_content_reference_evidence_invalid")
        vendor_path = reference["vendor_path"]
        if "\\" in vendor_path or _relative_artifact(vendor_path).as_posix() != vendor_path:
            raise _unavailable("candidate_content_reference_path_invalid", artifact=vendor_path)
    selective_references: dict[str, dict[str, Any]] = {}
    for reference in content_references:
        rule = hierarchical_rule_for_reference(
            phase.review_content_policy,
            vendor_path=reference["vendor_path"],
            reference_kind=str(reference.get("reference_kind", "cargo-vendor")),
        )
        mode = "governed-hierarchical" if rule is not None else "individual"
        if phase.review_content_policy is not None and (
            reference.get("review_representation") != mode
            or reference.get("review_content_policy_sha256")
            != review_content_policy_sha256(phase.review_content_policy)
            or mode == "governed-hierarchical"
            and reference.get("reference_kind") != "cargo-vendor"
        ):
            raise _unavailable("review_content_policy_reference_mismatch", artifact=reference["vendor_path"])
        if mode == "governed-hierarchical":
            selective_references[reference["vendor_path"]] = reference
    if has_hierarchical_rules(phase.review_content_policy):
        rules = [
            rule for rule in phase.review_content_policy["rules"]
            if rule["mode"] == "governed-hierarchical"
        ]
        if len(rules) != len(selective_references):
            raise _unavailable("approved_hierarchical_reference_missing")

    for reference in content_references:
        vendor_path = reference["vendor_path"]
        enumerated_paths = [
            change["path"] for change in (observed_changes or [])
            if isinstance(change, dict)
            and isinstance(change.get("path"), str)
            and change["path"].startswith(vendor_path + "/")
        ]
        if reference not in selective_references.values() and (
            len(enumerated_paths) != reference["file_count"]
            or len(set(enumerated_paths)) != reference["file_count"]
        ):
            raise _unavailable("hierarchical_review_enumeration_incomplete", artifact=vendor_path)
    hierarchical_roots = [reference["vendor_path"] for reference in content_references]
    for change in observed_changes or []:
        path = change.get("path") if isinstance(change, dict) else None
        kind = change.get("kind") if isinstance(change, dict) else None
        expected_sha256 = change.get("sha256") if isinstance(change, dict) else None
        if not isinstance(path, str) or not isinstance(kind, str):
            raise _unavailable("observed_change_record_invalid")
        if any(path.startswith(f"{vendor_path}/") for vendor_path in selective_references):
            raise _unavailable("hierarchical_content_must_not_be_partially_presented", artifact=path)
        if path in phase.artifacts:
            continue
        from cw.core.workflow import _is_reviewed_path
        if not _is_reviewed_path(path, phase.review_paths):
            raise _unavailable("changed_path_outside_review_scope", artifact=path)
        if kind == "removed" and expected_sha256 is None:
            relative = _relative_artifact(path)
            candidate = root / relative
            try:
                candidate.lstat()
            except FileNotFoundError:
                pass
            except OSError as exc:
                raise _unavailable("removed_path_cannot_be_verified", artifact=path) from exc
            else:
                raise _unavailable("removed_path_reappeared", artifact=path)
            supplemental.append(
                [path, "removed", None, None]
                if content_references
                else {"path": path, "kind": "removed", "present": False}
            )
            supplemental_paths.append(path)
            continue
        if not isinstance(expected_sha256, str):
            raise _unavailable("observed_change_record_invalid")
        raw, _ = _read_artifact(
            root, path, expected_sha256, max_file_bytes=max_file_bytes,
        )
        total_bytes += len(raw)
        if total_bytes > max_total_bytes:
            raise _unavailable("global_size_limit")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            # Supplemental review files may be legitimate binary assets. Keep
            # their complete raw bytes in the bounded bundle without pretending
            # they are text; the digest remains over the original bytes.
            probe = raw.decode("utf-8", errors="ignore")
            if redact(probe) != probe:
                raise _unavailable("supplemental_content_requires_redaction", artifact=path)
            binary_supplemental.append({
                "path": path,
                "kind": kind,
                "sha256": expected_sha256,
                "size_bytes": len(raw),
                "content_encoding": "base64",
                "content_base64": base64.b64encode(raw).decode("ascii"),
                "sha256_basis": "raw_file_bytes",
            })
            supplemental_paths.append(path)
            continue
        normalized = text.replace("\r\n", "\n").replace("\r", "\n")
        if redact(normalized) != normalized:
            raise _unavailable("supplemental_content_requires_redaction", artifact=path)
        if content_references:
            reference_bound = any(path.startswith(f"{vendor_path}/") for vendor_path in hierarchical_roots)
            supplemental.append([
                path,
                kind,
                None if reference_bound else expected_sha256,
                normalized,
            ])
        else:
            supplemental.append({
                "path": path,
                "kind": kind,
                "sha256": expected_sha256,
                "content": normalized,
                "size_bytes": len(raw),
                "text_encoding": "utf-8",
                "text_normalization": "line-endings-to-lf",
            })
        supplemental_paths.append(path)

    completion = (
        {
            **contract_payload(workflow.completion_target),
            "relevant_requirement_ids": list(phase.completion_requirements),
        }
        if workflow.completion_target is not None
        else None
    )
    phase_payload: dict[str, Any] = {
        "id": phase.id,
        "name": phase.name,
        "objective": phase.objective,
        "depends_on": list(phase.depends_on),
        "review_paths": list(phase.review_paths),
        "declared_artifacts": list(phase.artifacts),
        "required_integrations": list(phase.required_integrations),
        "expected_evidence": list(phase.expected_evidence),
        "acceptance_criteria": _criteria(phase),
        "blocking_criteria": list(phase.blocking_criteria),
        "completion_requirements": list(phase.completion_requirements),
        "requires_human_approval": phase.requires_human_approval,
    }
    if phase.review_content_policy is not None:
        phase_payload["review_content_policy"] = phase.review_content_policy
    represented_file_count = sum(
        int(reference["file_count"]) for reference in selective_references.values()
    )
    review_content_coverage = [
        {
            "review_path": f"{reference['vendor_path']}/**",
            "representation": "governed-hierarchical" if reference["vendor_path"] in selective_references else "individual",
            "reference_kind": "cargo-vendor",
            "reference_id": reference["reference_id"],
            "reference_sha256": reference["reference_sha256"],
            "root_sha256": reference["root_sha256"],
            "entry_count": reference["entry_count"],
            "file_count": reference["file_count"],
            "content_bytes_in_inventory": reference["review_file_bytes"],
            "individual_content_included": reference["vendor_path"] not in selective_references,
            "semantic_coverage": (
                "INDIVIDUAL_CONTENT_INCLUDED"
                if reference["vendor_path"] not in selective_references
                else "STRUCTURE_AND_INTEGRITY_ONLY"
            ),
            "reviewer_context": (
                "individual_file_contents_included"
                if reference["vendor_path"] not in selective_references
                else "individual_file_contents_omitted"
            ),
            "physical_coverage": "COMPLETE",
            "deterministic_integrity": "MATCH",
            "authenticity": "NOT_ASSESSED",
            "provenance": "NOT_ASSESSED",
            "offline_closure": "UNKNOWN",
            "authority_effect": "none",
        }
        for reference in content_references
    ]
    observed_inventory: dict[str, Any] = {
        "status": "complete" if observed_changes is not None else "not_recorded",
        **(
            {
                # In hierarchical v2/v3 evidence, per-file changes are represented
                # by either individual entries or an explicitly authorized tree.
                "change_count": len(observed_changes or []) + represented_file_count,
            }
            if content_references
            else {
                "changes": [
                    {
                        "path": item["path"],
                        "kind": item["kind"],
                        "sha256": item["sha256"],
                    }
                    for item in (observed_changes or [])
                ],
            }
        ),
    }
    if phase.review_content_policy is not None:
        observed_inventory["individually_presented_change_count"] = len(observed_changes or [])
        observed_inventory["hierarchically_represented_file_count"] = represented_file_count
    payload: dict[str, Any] = {
        "schema": (
            POLICY_EVIDENCE_BUNDLE_SCHEMA
            if phase.review_content_policy is not None
            else HIERARCHICAL_EVIDENCE_BUNDLE_SCHEMA if content_references else EVIDENCE_BUNDLE_SCHEMA
        ),
        "workflow": {
            "id": workflow.id,
            "repository": workflow.repository,
            "version": workflow.version,
            "status": workflow.status,
            "goal": workflow.goal,
        },
        "phase": phase_payload,
        "completion_contract": completion,
        "readiness": {
            "session_id": readiness.get("session_id"),
            "candidate_context": readiness.get("candidate_context"),
            "source": "adopted_candidate" if readiness.get("schema_version") == 2 else "implementer_session",
            "phase": readiness.get("phase"),
            "status": readiness.get("status"),
            "artifacts": list(readiness.get("artifacts", [])),
            "checks_executed": list(readiness.get("checks_executed", [])),
            "verification_receipt": receipt_reference,
        },
        "artifacts": artifacts,
        "observed_changes": supplemental,
        "observed_change_inventory": observed_inventory,
        "deterministic_verification": {
            "result": receipt.get("result"),
            "commands": receipt.get("commands"),
            "artifact_hashes": identities,
            "preflight": receipt.get("preflight"),
        },
        "verification_receipt": {
            "reference": receipt_reference.get("reference"),
            "file_sha256": receipt_reference.get("sha256"),
            "receipt_sha256": receipt_reference.get("digest"),
            "receipt_id": receipt_reference.get("receipt_id"),
            "correlation_id": receipt.get("correlation_id"),
            "created_at": receipt.get("created_at"),
            "workflow_sha256": receipt.get("workflow_sha256"),
            "state_sha256_before": receipt.get("state_sha256_before"),
            "plan_revision_id": receipt.get("plan_revision_id"),
            "completion_contract_sha256": receipt.get(
                "completion_contract_sha256"
            ),
        },
        "reviewer_mandate": {
            "all_authorized_evidence_is_included": True,
            "evaluate_only_presented_criteria_and_artifacts": True,
            "forbidden": [
                "execute_commands",
                "calculate_hashes",
                "explore_filesystem",
                "reconstruct_readiness",
                "request_additional_evidence",
            ],
            "output": "one structured semantic result compatible with the supplied schema",
        },
    }
    if phase.review_content_policy is not None:
        payload["review_content_policy_sha256"] = f"sha256:{review_content_policy_sha256(phase.review_content_policy)}"
        payload["review_content_coverage"] = review_content_coverage
    if content_references:
        payload["observed_change_record_fields"] = ["path", "kind", "sha256", "content"]
        payload["observed_change_content_format"] = {
            "text_encoding": "utf-8",
            "text_normalization": "line-endings-to-lf",
            "sha256_basis": "raw_file_bytes",
            "sha256_null_for": "content bound by candidate_content_references root digest",
        }
        # Candidate references keep the exact tree binding. Individual text is
        # included for ordinary review paths; an authorized hierarchical policy
        # deliberately omits dependency file contents and reports that semantic
        # coverage boundary above.
        payload["candidate_content_references"] = content_references
    if binary_supplemental:
        payload["binary_observed_changes"] = binary_supplemental
        payload["binary_observed_change_content_format"] = {
            "content_encoding": "base64",
            "content_is_lossless": True,
            "sha256_basis": "raw_file_bytes",
            "review_limit": (
                "base64 is transport for exact bytes, not readable text; do not make visual or "
                "semantic claims that are not supported by other evidence"
            ),
        }
    canonical_json = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return SemanticReviewEvidenceBundle(
        canonical_json=canonical_json,
        sha256=sha256_bytes(canonical_json.encode("utf-8")),
        artifact_paths=tuple(dict.fromkeys((*phase.artifacts, *supplemental_paths))),
    )


def _redact_json(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _redact_json(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_redact_json(item) for item in value]
    if isinstance(value, str):
        return redact(value) or ""
    return value


def build_completion_review_evidence_bundle(
    root: Path,
    workflow: Workflow,
    snapshot: dict[str, Any],
    *,
    max_file_bytes: int = MAX_ARTIFACT_BYTES,
    max_total_bytes: int = MAX_BUNDLE_ARTIFACT_BYTES,
) -> CompletionReviewEvidenceBundle:
    """Bundle approved phase evidence for completion review without filesystem access by the reviewer."""

    if max_file_bytes < 1 or max_total_bytes < 1:
        raise ValueError("Completion review evidence limits must be positive")
    if workflow.completion_target is None:
        raise _unavailable("completion_contract_missing")

    from cw.checks.verification import validate_verification_receipt
    from cw.core.gates import gate_path, validate_gate

    phase_evidence: list[dict[str, Any]] = []
    all_artifact_paths: list[str] = []
    all_citation_paths: list[str] = []
    all_artifact_hashes: dict[str, str] = {}
    total_bytes = 0

    for phase in workflow.phases:
        gate = validate_gate(root, workflow, phase.id)
        gate_file = gate_path(root, phase.id)
        reference = gate.get("review_reference")
        if not isinstance(reference, str):
            raise _unavailable("gate_review_reference_missing", artifact=phase.id)
        all_citation_paths.extend((gate_file.relative_to(root).as_posix(), reference))
        review_file = safe_project_path(root, reference, must_exist=True)
        review = load_json(review_file)
        gate_hashes = gate.get("artifact_hashes")
        if not isinstance(gate_hashes, dict) or set(gate_hashes) != set(phase.artifacts):
            raise _unavailable("gate_artifact_inventory_mismatch", artifact=phase.id)

        validation = review.get("validation_evidence") if isinstance(review, dict) else None
        receipt_reference = (
            validation.get("verification_receipt")
            if isinstance(validation, dict)
            else None
        )
        receipt: dict[str, Any] | None = None
        receipt_record: dict[str, Any] | None = None
        if receipt_reference is not None:
            if not isinstance(receipt_reference, dict):
                raise _unavailable("receipt_reference_invalid", artifact=phase.id)
            receipt_path = receipt_reference.get("reference")
            receipt_sha = receipt_reference.get("sha256")
            if not isinstance(receipt_path, str) or not isinstance(receipt_sha, str):
                raise _unavailable("receipt_reference_invalid", artifact=phase.id)
            receipt_revision = review.get("plan_revision_id") or gate.get("plan_revision_id")
            state = load_json(root / ".cw/state.json")
            active_revision = state.get("active_plan_revision") if isinstance(state, dict) else None
            receipt = validate_verification_receipt(
                root,
                workflow,
                phase,
                receipt_path,
                receipt_sha,
                historical_revision_id=(
                    receipt_revision
                    if isinstance(receipt_revision, str) and receipt_revision != active_revision
                    else None
                ),
                allow_legacy_history=(
                    review.get("plan_revision_id") is None
                    and gate.get("plan_revision_id") is None
                ),
            )
            if receipt.get("artifact_identities") != gate_hashes:
                raise _unavailable("receipt_gate_artifact_identity_mismatch", artifact=phase.id)
            receipt_record = {
                "status": receipt.get("result"),
                "reference": receipt_path,
                "file_sha256": receipt_sha,
                "receipt_sha256": receipt.get("receipt_sha256"),
                "receipt_id": receipt.get("receipt_id"),
                "created_at": receipt.get("created_at"),
                "workflow_sha256": receipt.get("workflow_sha256"),
                "plan_revision_id": receipt.get("plan_revision_id"),
                "commands": [
                    {
                        "command": redact(item.get("command")) or "",
                        "exit_code": item.get("exit_code"),
                        "duration_ms": item.get("duration_ms"),
                    }
                    for item in receipt.get("commands", [])
                    if isinstance(item, dict)
                ],
                "preflight": {
                    "status": receipt.get("preflight", {}).get("status"),
                    "checks": [
                        item.get("name")
                        for item in receipt.get("preflight", {}).get("checks", [])
                        if isinstance(item, dict) and isinstance(item.get("name"), str)
                    ],
                },
            }
            all_citation_paths.append(receipt_path)
        else:
            receipt_record = {"status": "NOT_AVAILABLE"}
        artifacts: list[dict[str, Any]] = []
        for value in phase.artifacts:
            expected_sha256 = gate_hashes.get(value)
            if not isinstance(expected_sha256, str):
                raise _unavailable("gate_artifact_hash_missing", artifact=value)
            raw, _ = _read_artifact(
                root, value, expected_sha256, max_file_bytes=max_file_bytes,
            )
            total_bytes += len(raw)
            if total_bytes > max_total_bytes:
                raise _unavailable("global_size_limit")
            content = _normalize_text(raw, artifact=value)
            redacted_content = redact(content) or ""
            artifacts.append({
                "path": value,
                "sha256": expected_sha256,
                "size_bytes": len(raw),
                "text_encoding": "utf-8",
                "text_normalization": "line-endings-to-lf",
                "redaction_applied": redacted_content != content,
                "content": redacted_content,
            })
            all_artifact_paths.append(value)
            all_citation_paths.append(value)
            all_artifact_hashes[value] = expected_sha256

        phase_evidence.append({
            "phase": {
                "id": phase.id,
                "name": phase.name,
                "objective": phase.objective,
                "depends_on": list(phase.depends_on),
                "review_paths": list(phase.review_paths),
                "artifacts": list(phase.artifacts),
                "expected_evidence": list(phase.expected_evidence),
                "acceptance_criteria": _criteria(phase),
                "blocking_criteria": list(phase.blocking_criteria),
                "required_commands": [
                    {
                        "command": redact(item.command) or "",
                        "timeout_seconds": item.timeout_seconds,
                    }
                    for item in phase.required_commands
                ],
                "completion_requirements": list(phase.completion_requirements),
                "requires_human_approval": phase.requires_human_approval,
                **(
                    {"review_content_policy": phase.review_content_policy}
                    if phase.review_content_policy is not None else {}
                ),
            },
            "gate": {
                "reference": gate_file.relative_to(root).as_posix(),
                "sha256": sha256_file(gate_file),
                "approved_at": gate.get("approved_at"),
                "approval": _redact_json(gate.get("approval")),
                "candidate_sha": gate.get("candidate_sha"),
                "plan_revision_id": gate.get("plan_revision_id"),
                "artifact_hashes": gate_hashes,
            },
            "semantic_review": {
                "reference": reference,
                "sha256": sha256_file(review_file),
                "decision": review.get("decision"),
                "criteria": _redact_json(review.get("criteria")),
                "blocking_criteria": _redact_json(review.get("blocking_criteria")),
                "blocking_issues": _redact_json(review.get("blocking_issues")),
                "summary": redact(review.get("summary")) or "",
            },
            "deterministic_verification": receipt_record,
            "artifacts": artifacts,
        })

    payload: dict[str, Any] = {
        "schema": COMPLETION_EVIDENCE_BUNDLE_SCHEMA,
        "workflow": {
            "id": workflow.id,
            "repository": workflow.repository,
            "version": workflow.version,
            "goal": redact(workflow.goal) or "",
            "snapshot": snapshot,
        },
        "completion_contract": _redact_json(contract_payload(workflow.completion_target)),
        "phases": phase_evidence,
        "allowed_citation_paths": list(dict.fromkeys(all_citation_paths)),
        "reviewer_mandate": {
            "evidence_is_bound_to_validated_gates_and_receipts": True,
            "artifact_content_is_hash_verified_and_bounded": True,
            "all_current_declared_artifact_evidence_is_included": True,
            "review_only_presented_evidence": True,
            "forbidden": [
                "invoke_tools_or_mcp",
                "execute_commands",
                "explore_filesystem",
                "read_outside_this_bundle",
                "infer_missing_evidence_as_verified",
            ],
            "missing_receipts_must_remain_not_verified": True,
        },
    }
    canonical_json = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    )
    return CompletionReviewEvidenceBundle(
        canonical_json=canonical_json,
        sha256=sha256_bytes(canonical_json.encode("utf-8")),
        artifact_paths=tuple(dict.fromkeys(all_artifact_paths)),
        citation_paths=tuple(dict.fromkeys(all_citation_paths)),
        artifact_hashes=all_artifact_hashes,
    )
