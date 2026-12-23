from __future__ import annotations

import copy
import fnmatch
import hashlib
import json
import os
import re
import stat
import unicodedata
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .audit import audit_history
from .authorization import OperationContext, validate_authorization
from .completion import contract_hash, contract_payload
from .errors import CwError, ErrorCode
from .initialize import backup_metadata
from .layout import safe_directory
from .models import CompletionContract, Workflow, WorkflowState
from .platform import fsync_directory
from .state import load_state, save_state, validate_state
from .utils import (
    atomic_json,
    atomic_write_bytes,
    load_json,
    safe_project_path,
    sha256_bytes,
    sha256_file,
    utc_now,
)
from .workflow import (
    _read_document,
    load_workflow,
    workflow_from_document,
    workflow_hash,
    write_workflow,
)

TRANSACTION = ".cw/runtime/plan-amend-transaction.json"
_SHA256 = re.compile(r"(?:sha256:)?([0-9a-fA-F]{64})")
FailureInjector = Callable[[str], None]
MAX_PLAN_AMENDMENT_BYTES = 1024 * 1024
MAX_ACTIVE_EVIDENCE_BYTES = 16 * 1024 * 1024
ACTIVE_AMENDMENT_PROPOSALS = ".cw/plan-amendment-proposals"
ACTIVE_AMENDMENT_AUTHORIZATION = "plan.active_amendment.apply"


def ensure_no_pending_plan_amendment(root: Path) -> None:
    protected_transaction = root / ".cw/runtime/protected-metadata-reconciliation-transaction.json"
    if protected_transaction.exists() or protected_transaction.is_symlink():
        raise CwError(
            "An interrupted protected metadata reconciliation requires recovery",
            ErrorCode.TRANSACTION_RECOVERY_REQUIRED,
            "Run: cw repair --reconcile-protected-metadata --recover",
            details=protected_transaction.relative_to(root).as_posix(),
        )
    if (root / TRANSACTION).exists():
        raise CwError(
            "An interrupted plan amendment requires recovery",
            ErrorCode.TRANSACTION_RECOVERY_REQUIRED,
            "Repeat the same cw plan amend command to restore the recorded backup before retrying.",
            exit_code=3,
        )


def _normalized_sha256(value: str) -> str:
    match = _SHA256.fullmatch(value)
    if match is None:
        raise CwError(
            "Expected workflow SHA-256 is invalid",
            ErrorCode.USAGE_ERROR,
            "Supply the exact value reported by cw plan show --json.",
            exit_code=2,
        )
    return "sha256:" + match.group(1).lower()


def _canonical_contract(workflow: Workflow) -> tuple[dict[str, Any] | None, str | None]:
    contract = workflow.completion_target
    return (
        contract_payload(contract) if contract is not None else None,
        contract_hash(contract) if contract is not None else None,
    )


def _file_identity(metadata: os.stat_result) -> tuple[int, int, int, int, int]:
    return (
        metadata.st_dev,
        metadata.st_ino,
        metadata.st_size,
        metadata.st_mtime_ns,
        metadata.st_ctime_ns,
    )


def _windows_file_object_identity(metadata: os.stat_result) -> tuple[int, int]:
    """Return the stable Windows volume and file index used across path and handle stats."""
    if metadata.st_ino == 0:
        raise CwError("File identity is unavailable", ErrorCode.SUPERSESSION_INVALID)
    return metadata.st_dev, metadata.st_ino


def _path_snapshot_matches(
    metadata: os.stat_result,
    expected: tuple[int, int, int, int, int],
) -> bool:
    """Compare a path stat with an opened-file snapshot using portable Windows fields."""
    if os.name == "nt":
        return (
            _windows_file_object_identity(metadata) == expected[:2]
            and metadata.st_size == expected[2]
            and metadata.st_mtime_ns == expected[3]
        )
    return _file_identity(metadata) == expected


def _ensure_safe_input(
    root: Path, value: str
) -> tuple[Path, tuple[int, int, int, int, int]]:
    try:
        path = safe_project_path(root, value, must_exist=True)
    except CwError as exc:
        raise CwError(
            "Plan amendment file is invalid or missing",
            ErrorCode.USAGE_ERROR,
            details=exc.message,
            exit_code=2,
        ) from exc
    try:
        metadata = path.stat(follow_symlinks=False)
    except OSError as exc:
        raise CwError(
            "Plan amendment file is invalid or missing",
            ErrorCode.USAGE_ERROR,
            details=str(exc),
            exit_code=2,
        ) from exc
    if path.is_symlink() or not stat.S_ISREG(metadata.st_mode):
        raise CwError(
            "Plan amendment file is unsafe", ErrorCode.USAGE_ERROR, exit_code=2
        )
    if metadata.st_size > MAX_PLAN_AMENDMENT_BYTES:
        raise CwError(
            "Plan amendment file is too large", ErrorCode.USAGE_ERROR, exit_code=2,
        )
    relative = path.relative_to(root).as_posix()
    if relative == ".git" or relative.startswith((".git/", ".cw/", ".codex/")):
        raise CwError(
            "Plan amendment file must be outside governed metadata",
            ErrorCode.USAGE_ERROR,
            exit_code=2,
        )
    return path, _file_identity(metadata)


def _active_artifacts(root: Path) -> list[str]:
    paths = (
        ".cw/runtime/implementer-session.json",
        ".cw/runtime/READY_FOR_REVIEW.json",
        ".cw/runtime/active-run.json",
        ".cw/runtime/batch.json",
    )
    active = [value for value in paths if (root / value).exists()]
    for directory in (".cw/gates", ".cw/reviews"):
        parent = root / directory
        if parent.is_dir() and any(path.is_file() for path in parent.iterdir()):
            active.append(directory)
    completion = root / ".cw/completion"
    if (completion / "completion.satisfied.json").exists():
        active.append(".cw/completion/completion.satisfied.json")
    for directory in ("reviews", "proposals", "authorizations"):
        parent = completion / directory
        if parent.is_dir() and any(path.is_file() for path in parent.iterdir()):
            active.append(f".cw/completion/{directory}")
    return active


def _serialize_workflow(document: dict[str, Any]) -> bytes:
    return (json.dumps(document, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def _strict_amendment_document(text: str) -> dict[str, Any]:
    def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"duplicate key: {key}")
            result[key] = value
        return result

    try:
        value = json.loads(text, object_pairs_hook=unique_object)
    except ValueError as json_error:
        if not isinstance(json_error, json.JSONDecodeError):
            raise CwError(
                "Plan amendment JSON is ambiguous",
                ErrorCode.SCHEMA_VALIDATION_ERROR,
                details=str(json_error),
                exit_code=2,
            ) from json_error
        try:
            import yaml  # type: ignore[import-untyped]
            from yaml.tokens import (  # type: ignore[import-untyped]
                AliasToken,
                AnchorToken,
            )

            if any(isinstance(token, (AliasToken, AnchorToken)) for token in yaml.scan(text)):
                raise CwError(
                    "Plan amendment YAML aliases are not allowed",
                    ErrorCode.SCHEMA_VALIDATION_ERROR,
                    exit_code=2,
                )

            class UniqueSafeLoader(yaml.SafeLoader):
                pass

            def construct_mapping(loader: Any, node: Any, deep: bool = False) -> dict[str, Any]:
                mapping: dict[str, Any] = {}
                for key_node, value_node in node.value:
                    key = loader.construct_object(key_node, deep=deep)
                    if key in mapping:
                        raise CwError(
                            f"Plan amendment YAML contains duplicate key: {key}",
                            ErrorCode.SCHEMA_VALIDATION_ERROR,
                            exit_code=2,
                        )
                    mapping[key] = loader.construct_object(value_node, deep=deep)
                return mapping

            UniqueSafeLoader.add_constructor(
                yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, construct_mapping,
            )
            value = yaml.load(text, Loader=UniqueSafeLoader)
        except CwError:
            raise
        except Exception as exc:
            raise CwError(
                "Plan amendment document is invalid",
                ErrorCode.SCHEMA_VALIDATION_ERROR,
                details=str(exc),
                exit_code=2,
            ) from exc
    if not isinstance(value, dict):
        raise CwError(
            "Plan amendment must contain an object",
            ErrorCode.SCHEMA_VALIDATION_ERROR,
            exit_code=2,
        )
    return value


def _read_input_bytes(
    path: Path, expected_identity: tuple[int, int, int, int, int]
) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise CwError(
            "Plan amendment file cannot be read safely",
            ErrorCode.USAGE_ERROR,
            details=str(exc),
            exit_code=2,
        ) from exc
    try:
        opened_metadata = os.fstat(descriptor)
        if (
            not stat.S_ISREG(opened_metadata.st_mode)
            or not _path_snapshot_matches(opened_metadata, expected_identity)
        ):
            raise CwError(
                "Plan amendment file changed before it could be read safely",
                ErrorCode.USAGE_ERROR,
                exit_code=2,
            )
        opened_identity = _file_identity(opened_metadata)
        with os.fdopen(descriptor, "rb") as stream:
            descriptor = -1
            content = stream.read()
            final_metadata = os.fstat(stream.fileno())
            if _file_identity(final_metadata) != opened_identity:
                raise CwError(
                    "Plan amendment file changed while it was being read",
                    ErrorCode.USAGE_ERROR,
                    exit_code=2,
                )
            return content
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _restore(root: Path, transaction: dict[str, Any]) -> None:
    backup_value = transaction.get("backup")
    if not isinstance(backup_value, str) or not backup_value.startswith(".cw/backups/"):
        raise CwError(
            "Plan amendment backup reference is invalid",
            ErrorCode.PLAN_AMEND_ROLLBACK_FAILED,
        )
    backup = safe_project_path(root, backup_value, must_exist=True)
    old_workflow = backup / "phases.yaml"
    old_state = backup / "state.json"
    if not old_workflow.is_file() or not old_state.is_file():
        raise CwError(
            "Plan amendment backup is incomplete", ErrorCode.PLAN_AMEND_ROLLBACK_FAILED
        )
    if sha256_file(old_workflow) != transaction.get(
        "previous_workflow_sha256"
    ) or sha256_file(old_state) != transaction.get("previous_state_sha256"):
        raise CwError(
            "Plan amendment backup integrity failed",
            ErrorCode.PLAN_AMEND_ROLLBACK_FAILED,
        )
    evidence_hashes: dict[str, str] = {}
    if transaction.get("kind") == "plan_artifact_amend":
        manifest_path = backup / "plan-amend-restore-manifest.json"
        if manifest_path.is_symlink() or not manifest_path.is_file():
            raise CwError(
                "Plan amendment restore manifest is missing",
                ErrorCode.PLAN_AMEND_ROLLBACK_FAILED,
            )
        manifest = load_json(manifest_path)
        manifest_evidence = manifest.get("evidence") if isinstance(manifest, dict) else None
        manifest_keys = frozenset(manifest) if isinstance(manifest, dict) else frozenset()
        legacy_manifest_keys = {
            "schema_version", "kind", "workflow", "state", "evidence", "proposal_id",
        }
        directory_inventory = manifest.get("directories", []) if isinstance(manifest, dict) else None
        if (
            not isinstance(manifest, dict)
            or manifest_keys not in {frozenset(legacy_manifest_keys), frozenset(legacy_manifest_keys | {"directories"})}
            or manifest.get("schema_version") != 1
            or manifest.get("kind") != "plan_artifact_amend_restore_manifest"
            or manifest.get("proposal_id") != transaction.get("proposal_id")
            or manifest.get("workflow") != {
                "path": ".codex/workflow/phases.yaml",
                "sha256": transaction.get("previous_workflow_sha256"),
            }
            or manifest.get("state") != {
                "path": ".cw/state.json", "sha256": transaction.get("previous_state_sha256"),
            }
            or not isinstance(manifest_evidence, list)
            or [item.get("path") for item in manifest_evidence if isinstance(item, dict)]
            != transaction.get("superseded_evidence")
            or not isinstance(directory_inventory, list)
        ):
            raise CwError(
                "Plan amendment restore manifest is invalid",
                ErrorCode.PLAN_AMEND_ROLLBACK_FAILED,
            )
        evidence_hashes = {
            str(item["path"]): str(item["sha256"])
            for item in manifest_evidence
            if isinstance(item, dict) and set(item) == {"kind", "path", "sha256"}
        }
        if set(evidence_hashes) != set(transaction.get("superseded_evidence", [])):
            raise CwError(
                "Plan amendment restore inventory is invalid",
                ErrorCode.PLAN_AMEND_ROLLBACK_FAILED,
            )
        expected_directory_inventory = [
            {
                "path": ".cw/supersessions",
                "existed": ".cw/supersessions" not in transaction.get("created_directories", []),
            },
            {
                "path": ".cw/plan-revisions",
                "existed": ".cw/plan-revisions" not in transaction.get("created_directories", []),
            },
        ]
        if (
            ("directories" in manifest_keys and directory_inventory != expected_directory_inventory)
            or (
                "directories" not in manifest_keys
                and bool(transaction.get("created_directories", []))
            )
        ):
            raise CwError(
                "Plan amendment directory restore inventory is invalid",
                ErrorCode.PLAN_AMEND_ROLLBACK_FAILED,
            )
    atomic_write_bytes(root / ".codex/workflow/phases.yaml", old_workflow.read_bytes())
    atomic_write_bytes(root / ".cw/state.json", old_state.read_bytes())
    for reference in transaction.get("superseded_evidence", []):
        if not isinstance(reference, str) or not reference.startswith(".cw/"):
            raise CwError(
                "Plan amendment evidence restore target is invalid",
                ErrorCode.PLAN_AMEND_ROLLBACK_FAILED,
            )
        source = backup / reference.removeprefix(".cw/")
        target = safe_project_path(root, reference)
        if source.is_symlink() or not source.is_file():
            raise CwError(
                "Plan amendment evidence backup is incomplete",
                ErrorCode.PLAN_AMEND_ROLLBACK_FAILED,
            )
        if evidence_hashes.get(reference) != sha256_file(source):
            raise CwError(
                "Plan amendment evidence backup integrity failed",
                ErrorCode.PLAN_AMEND_ROLLBACK_FAILED,
            )
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(target, source.read_bytes())
    for reference in transaction.get("created_files", []):
        if not isinstance(reference, str) or not reference.startswith(".cw/"):
            raise CwError(
                "Plan amendment rollback target is invalid",
                ErrorCode.PLAN_AMEND_ROLLBACK_FAILED,
            )
        target = safe_project_path(root, reference)
        if target.is_file() and not target.is_symlink():
            target.unlink()
    for reference in reversed(transaction.get("created_directories", [])):
        if reference not in {".cw/supersessions", ".cw/plan-revisions"}:
            raise CwError(
                "Plan amendment rollback directory is invalid",
                ErrorCode.PLAN_AMEND_ROLLBACK_FAILED,
            )
        target = root / reference
        try:
            metadata = target.lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise CwError(
                "Plan amendment rollback directory cannot be inspected",
                ErrorCode.PLAN_AMEND_ROLLBACK_FAILED,
                details=str(exc),
            ) from exc
        if not stat.S_ISDIR(metadata.st_mode):
            raise CwError(
                "Plan amendment rollback directory is unsafe",
                ErrorCode.PLAN_AMEND_ROLLBACK_FAILED,
            )
        try:
            target.rmdir()
            fsync_directory(target.parent)
        except OSError as exc:
            raise CwError(
                "Plan amendment rollback directory is not empty",
                ErrorCode.PLAN_AMEND_ROLLBACK_FAILED,
                details=str(exc),
            ) from exc
    if (
        workflow_hash(root / ".codex/workflow/phases.yaml")
        != transaction["previous_workflow_sha256"]
        or sha256_file(root / ".cw/state.json") != transaction["previous_state_sha256"]
    ):
        raise CwError(
            "Plan amendment rollback verification failed",
            ErrorCode.PLAN_AMEND_ROLLBACK_FAILED,
        )


def _remove_transaction(path: Path) -> None:
    path.unlink(missing_ok=True)
    fsync_directory(path.parent)


def _validate_active_transaction(transaction: dict[str, Any]) -> None:
    required = {
        "kind", "created_at", "backup", "previous_workflow_sha256",
        "workflow_sha256", "previous_state_sha256", "superseded_evidence",
        "created_files", "proposal_id", "transaction_sha256",
    }
    superseded = transaction.get("superseded_evidence")
    created = transaction.get("created_files")
    allowed_evidence = re.compile(
        r"\.cw/(?:runtime/(?:READY_FOR_REVIEW|implementer-session)\.json|"
        r"reviews/[A-Za-z0-9._-]+\.json|validation/[A-Za-z0-9._-]+\.json)"
    )
    allowed_created = re.compile(
        r"\.cw/(?:plan-revisions/pr-[0-9a-f]{64}|"
        r"evidence-supersessions/es-[0-9a-f]{64}|"
        r"plan-amendments/pa-[0-9a-f]{64})\.json"
    )
    transaction_keys = frozenset(transaction)
    if (
        transaction_keys not in {frozenset(required), frozenset(required | {"created_directories"})}
        or not isinstance(transaction.get("created_at"), str)
        or re.fullmatch(r"\.cw/backups/[A-Za-z0-9._-]+", str(transaction.get("backup"))) is None
        or any(_SHA256.fullmatch(str(transaction.get(key))) is None for key in (
            "previous_workflow_sha256", "workflow_sha256", "previous_state_sha256",
        ))
        or re.fullmatch(r"pa-[0-9a-f]{64}", str(transaction.get("proposal_id"))) is None
        or not isinstance(superseded, list)
        or len(superseded) != len(set(superseded))
        or any(not isinstance(item, str) or allowed_evidence.fullmatch(item) is None for item in superseded)
        or not isinstance(created, list)
        or len(created) != len(set(created))
        or any(not isinstance(item, str) or allowed_created.fullmatch(item) is None for item in created)
        or not isinstance(transaction.get("created_directories", []), list)
        or len(transaction.get("created_directories", [])) != len(set(transaction.get("created_directories", [])))
        or any(item not in {".cw/supersessions", ".cw/plan-revisions"} for item in transaction.get("created_directories", []))
    ):
        raise CwError(
            "Plan amendment transaction schema is invalid",
            ErrorCode.TRANSACTION_RECOVERY_REQUIRED,
        )


def _validate_file_amend_transaction(transaction: dict[str, Any]) -> None:
    base = {
        "kind", "created_at", "backup", "previous_workflow_sha256",
        "workflow_sha256", "previous_state_sha256", "input_sha256",
    }
    keys = frozenset(transaction)
    allowed = {
        frozenset(base | additions)
        for additions in (set(), {"created_files"}, {"transaction_sha256"}, {"created_files", "transaction_sha256"})
    }
    created_files = transaction.get("created_files", [])
    if (
        keys not in allowed
        or transaction.get("kind") != "plan_amend"
        or not isinstance(transaction.get("created_at"), str)
        or not transaction["created_at"]
        or re.fullmatch(r"\.cw/backups/[A-Za-z0-9._-]+", str(transaction.get("backup"))) is None
        or any(_SHA256.fullmatch(str(transaction.get(key))) is None for key in (
            "previous_workflow_sha256", "workflow_sha256", "previous_state_sha256", "input_sha256",
        ))
        or not isinstance(created_files, list)
        or any(
            not isinstance(item, str)
            or re.fullmatch(r"\.cw/plan-revisions/pr-[0-9a-f]{64}\.json", item) is None
            for item in created_files
        )
        or len(created_files) != len(set(created_files))
    ):
        raise CwError("Plan amendment transaction schema is invalid", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)
    stored = transaction.get("transaction_sha256")
    if stored is not None:
        body = {key: value for key, value in transaction.items() if key != "transaction_sha256"}
        expected = sha256_bytes(json.dumps(
            body, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        ).encode("utf-8"))
        if stored != expected:
            raise CwError("Plan amendment transaction integrity failed", ErrorCode.TRANSACTION_RECOVERY_REQUIRED)


def recover_plan_amendment(root: Path) -> bool:
    path = root / TRANSACTION
    if not path.exists():
        return False
    if path.is_symlink() or not path.is_file():
        raise CwError(
            "Plan amendment transaction is unsafe", ErrorCode.PLAN_AMEND_ROLLBACK_FAILED
        )
    transaction = load_json(path)
    if not isinstance(transaction, dict) or transaction.get("kind") not in {
        "plan_amend", "plan_artifact_amend",
    }:
        raise CwError(
            "Plan amendment transaction is invalid",
            ErrorCode.PLAN_AMEND_ROLLBACK_FAILED,
        )
    if transaction.get("kind") == "plan_artifact_amend":
        _validate_active_transaction(transaction)
        stored = transaction.get("transaction_sha256")
        body = {key: value for key, value in transaction.items() if key != "transaction_sha256"}
        expected = sha256_bytes(json.dumps(
            body, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        ).encode("utf-8"))
        if stored != expected:
            raise CwError(
                "Plan amendment transaction integrity failed",
                ErrorCode.TRANSACTION_RECOVERY_REQUIRED,
            )
    else:
        _validate_file_amend_transaction(transaction)
    _restore(root, transaction)
    _remove_transaction(path)
    return True


def _preflight(
    root: Path,
    input_path: Path,
    input_identity: tuple[int, int, int, int, int],
    expected_workflow_sha256: str,
) -> tuple[dict[str, Any], dict[str, Any], Workflow, str, bytes, str | None, str]:
    state = load_state(root)
    workflow = load_workflow(root)
    if (
        WorkflowState(str(state.get("status"))) is not WorkflowState.PLAN_PROPOSED
        or workflow.status != "PROPOSED"
    ):
        raise CwError(
            "Plan amendment is allowed only for an unapproved proposed plan",
            ErrorCode.INVALID_STATE,
            exit_code=3,
        )
    validate_state(root, state, workflow)
    audit_history(root, workflow, state)
    active = _active_artifacts(root)
    if active:
        raise CwError(
            "Plan amendment is blocked by active or incompatible workflow evidence",
            ErrorCode.INVALID_STATE,
            details="\n".join(active),
            exit_code=3,
        )
    current_sha = workflow_hash(root / ".codex/workflow/phases.yaml")
    if _normalized_sha256(expected_workflow_sha256) != current_sha:
        raise CwError(
            "Workflow changed since the amendment was prepared",
            ErrorCode.STALE_WORKFLOW_SHA,
            "Reload the proposal and prepare a new amendment against its current SHA-256.",
            exit_code=4,
        )
    input_bytes = _read_input_bytes(input_path, input_identity)
    try:
        proposed_document = _strict_amendment_document(input_bytes.decode("utf-8"))
    except UnicodeDecodeError as exc:
        raise CwError(
            "Plan amendment file is not UTF-8",
            ErrorCode.SCHEMA_VALIDATION_ERROR,
            details=str(exc),
            exit_code=2,
        ) from exc
    except CwError as exc:
        if exc.code is ErrorCode.SCHEMA_VALIDATION_ERROR:
            raise CwError(
                exc.message, exc.code, exc.hint, exc.details, exit_code=2
            ) from exc
        raise
    if not isinstance(proposed_document.get("workflow"), dict) or not isinstance(
        proposed_document.get("phases"), list
    ):
        raise CwError(
            "Invalid workflow structure", ErrorCode.SCHEMA_VALIDATION_ERROR, exit_code=2
        )
    current_contract, current_contract_sha = _canonical_contract(workflow)
    raw_contract = proposed_document.get("completion_target")
    try:
        proposed_contract = (
            contract_payload(CompletionContract.from_dict(raw_contract))
            if isinstance(raw_contract, dict)
            else None
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise CwError(
            "Completion Contract changes require a plan rebuild",
            ErrorCode.COMPLETION_CONTRACT_CHANGE_REQUIRES_REBUILD,
            details=str(exc),
            exit_code=3,
        ) from exc
    if proposed_contract != current_contract:
        raise CwError(
            "Completion Contract changes require a plan rebuild",
            ErrorCode.COMPLETION_CONTRACT_CHANGE_REQUIRES_REBUILD,
            'Run: cw plan rebuild --goal "..."',
            exit_code=3,
        )
    try:
        proposed_workflow = workflow_from_document(root, proposed_document)
    except CwError as exc:
        if exc.code is ErrorCode.SCHEMA_VALIDATION_ERROR:
            raise CwError(
                exc.message, exc.code, exc.hint, exc.details, exit_code=2
            ) from exc
        raise
    if proposed_workflow.status != "PROPOSED":
        raise CwError(
            "Amended workflow must remain PROPOSED",
            ErrorCode.SCHEMA_VALIDATION_ERROR,
            exit_code=2,
        )
    if (
        proposed_workflow.id != workflow.id
        or proposed_workflow.repository != workflow.repository
    ):
        raise CwError(
            "Amended plan belongs to another project",
            ErrorCode.WORKFLOW_PROJECT_MISMATCH,
            exit_code=2,
        )
    serialized = _serialize_workflow(proposed_document)
    new_sha = sha256_bytes(serialized)
    if new_sha == current_sha:
        raise CwError(
            "Amended workflow is unchanged", ErrorCode.USAGE_ERROR, exit_code=2
        )
    return (
        state,
        proposed_document,
        proposed_workflow,
        current_sha,
        serialized,
        current_contract_sha,
        sha256_bytes(input_bytes),
    )


def amend_plan(
    root: Path,
    file: str,
    expected_workflow_sha256: str,
    *,
    failure_injector: FailureInjector | None = None,
) -> dict[str, Any]:
    transaction_path = root / TRANSACTION
    recover_plan_amendment(root)
    input_path, input_identity = _ensure_safe_input(root, file)
    (
        state,
        document,
        proposed,
        previous_sha,
        serialized,
        contract_sha,
        input_sha,
    ) = _preflight(
        root,
        input_path,
        input_identity,
        expected_workflow_sha256,
    )
    previous_state_sha = sha256_file(root / ".cw/state.json")
    new_sha = sha256_bytes(serialized)
    new_revision: dict[str, Any] | None = None
    old_revision_id: str | None = None
    old_revision_sha256: str | None = None
    created_revision_file: str | None = None
    if state.get("active_plan_revision") is not None:
        from .revisions import (
            active_revision,
            revision_path,
            revision_payload,
        )

        old_revision_id, old_revision_sha256 = active_revision(root, state, load_workflow(root))
        new_revision = revision_payload(
            root, document, parent_revision_id=old_revision_id,
            actor_id="local-operator", actor_origin="human_cli",
        )
        new_revision_path = revision_path(root, new_revision["plan_revision_id"])
        if not new_revision_path.exists():
            created_revision_file = new_revision_path.relative_to(root).as_posix()
    backup = backup_metadata(root)
    backup_relative = backup.relative_to(root).as_posix()
    amended_at = utc_now()
    transaction = {
        "kind": "plan_amend",
        "created_at": amended_at,
        "backup": backup_relative,
        "previous_workflow_sha256": previous_sha,
        "workflow_sha256": new_sha,
        "previous_state_sha256": previous_state_sha,
        "input_sha256": input_sha,
        "created_files": [created_revision_file] if created_revision_file else [],
    }
    transaction["transaction_sha256"] = sha256_bytes(json.dumps(
        transaction, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    ).encode("utf-8"))
    if (
        workflow_hash(root / ".codex/workflow/phases.yaml") != previous_sha
        or sha256_file(root / ".cw/state.json") != previous_state_sha
    ):
        raise CwError("Workflow or state changed during plan amendment", ErrorCode.OPERATION_CONFLICT, exit_code=4)
    atomic_json(transaction_path, transaction)
    try:
        if failure_injector:
            failure_injector("before_workflow_write")
        if new_revision is not None:
            from .revisions import persist_revision

            persist_revision(root, new_revision)
            if failure_injector:
                failure_injector("after_revision_write")
        write_workflow(root / ".codex/workflow/phases.yaml", document)
        if failure_injector:
            failure_injector("after_workflow_write")
        amended_state = copy.deepcopy(state)
        amended_state.update(
            {
                "workflow_id": proposed.id,
                "workflow_version": proposed.version,
                "workflow_sha256": new_sha,
                "current_phase": proposed.phases[0].id if proposed.phases else None,
                "status": WorkflowState.PLAN_PROPOSED.value,
                "attempt": 0,
                "last_review": None,
                "last_gate": None,
                "last_error": None,
                "infrastructure_error": None,
                "pending_goal": None,
            }
        )
        amendment_event = {
            "timestamp": amended_at,
            "phase": None,
            "action": "plan_amended",
            "previous_workflow_sha256": previous_sha,
            "workflow_sha256": new_sha,
            "completion_contract_sha256": contract_sha or "none",
            "input_sha256": input_sha,
            "backup": backup_relative,
        }
        if new_revision is not None and old_revision_id is not None and old_revision_sha256 is not None:
            amended_state.update({
                "active_plan_revision": new_revision["plan_revision_id"],
                "active_plan_revision_sha256": new_revision["canonical_workflow_sha256"],
                "superseded_plan_revisions": [
                    *[item for item in amended_state.get("superseded_plan_revisions", []) if isinstance(item, str)],
                    old_revision_id,
                ],
            })
            amendment_event.update({
                "previous_state_sha256": previous_state_sha,
                "old_plan_revision_id": old_revision_id,
                "old_plan_revision_sha256": old_revision_sha256,
                "new_plan_revision_id": new_revision["plan_revision_id"],
                "new_plan_revision_sha256": new_revision["canonical_workflow_sha256"],
            })
            amended_state.setdefault("history", []).append(amendment_event)
            amended_state["history"].append({
                "timestamp": amended_at,
                "phase": proposed.phases[0].id if proposed.phases else None,
                "action": "plan_revision_activated",
                "plan_revision_id": new_revision["plan_revision_id"],
                "parent_plan_revision_id": old_revision_id,
            })
        else:
            amended_state.setdefault("history", []).append(amendment_event)
        save_state(root, amended_state)
        if failure_injector:
            failure_injector("after_state_write")
        reloaded_workflow = load_workflow(root)
        reloaded_state = load_state(root)
        validate_state(root, reloaded_state, reloaded_workflow)
        audit_history(root, reloaded_workflow, reloaded_state)
        if (
            reloaded_state.get("status") != WorkflowState.PLAN_PROPOSED.value
            or reloaded_workflow.status != "PROPOSED"
            or reloaded_state.get("workflow_sha256") != new_sha
            or _canonical_contract(reloaded_workflow)[1] != contract_sha
            or _active_artifacts(root)
        ):
            raise CwError(
                "Amended plan failed integrity verification",
                ErrorCode.PLAN_AMEND_INTEGRITY_ERROR,
            )
    except BaseException as exc:
        try:
            _restore(root, transaction)
            _remove_transaction(transaction_path)
        except Exception as rollback_exc:
            raise CwError(
                "Plan amendment rollback failed",
                ErrorCode.PLAN_AMEND_ROLLBACK_FAILED,
                "Restore the recorded backup before any workflow operation.",
                details=str(rollback_exc),
            ) from rollback_exc
        if isinstance(exc, CwError):
            raise
        raise CwError(
            "Plan amendment failed and was rolled back",
            ErrorCode.PLAN_AMEND_INTEGRITY_ERROR,
            details=f"{type(exc).__name__}: {exc}",
        ) from exc
    _remove_transaction(transaction_path)
    result = {
        "amended": True,
        "status": WorkflowState.PLAN_PROPOSED.value,
        "backup": backup_relative,
        "previous_workflow_sha256": previous_sha,
        "workflow_sha256": new_sha,
        "phase_count": len(proposed.phases),
        "completion_contract_preserved": True,
        "approval_required": True,
    }
    if new_revision is not None and old_revision_id is not None:
        result.update({
            "previous_plan_revision": old_revision_id,
            "new_plan_revision": new_revision["plan_revision_id"],
            "new_plan_revision_sha256": new_revision["canonical_workflow_sha256"],
        })
    return result


ACTIVE_AMENDMENT_STATES = {
    WorkflowState.IN_PROGRESS,
    WorkflowState.READY_FOR_REVIEW,
    WorkflowState.REVISION_REQUIRED,
}
EVIDENCE_SUPERSESSION_DIRECTORY = ".cw/evidence-supersessions"
_WINDOWS_DRIVE = re.compile(r"^[A-Za-z]:")


def _state_hash(root: Path) -> str:
    return sha256_file(root / ".cw/state.json")


def _read_windows_active_phase_evidence(root: Path, path: Path, parts: tuple[str, ...]) -> bytes:
    """Use Windows file identities and before/after reparse checks for a safe open."""
    canonical_root = root.resolve(strict=True)
    if os.path.normcase(os.fspath(canonical_root)) != os.path.normcase(os.fspath(root)):
        raise CwError("Phase evidence project root is not canonical", ErrorCode.SUPERSESSION_INVALID)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)

    def metadata_for(candidate: Path, *, directory: bool) -> os.stat_result:
        try:
            metadata = candidate.lstat()
        except OSError as exc:
            raise CwError("Phase evidence path changed during inspection", ErrorCode.OPERATION_CONFLICT) from exc
        attributes = getattr(metadata, "st_file_attributes", 0)
        if (
            stat.S_ISLNK(metadata.st_mode)
            or bool(attributes & reparse_flag)
            or (directory and not stat.S_ISDIR(metadata.st_mode))
            or (not directory and not stat.S_ISREG(metadata.st_mode))
            or (not directory and metadata.st_nlink != 1)
        ):
            raise CwError("Phase evidence path is unsafe", ErrorCode.SUPERSESSION_INVALID)
        return metadata

    directories: list[tuple[Path, tuple[int, int, int, int, int]]] = []
    cursor = root
    metadata = metadata_for(cursor, directory=True)
    directories.append((cursor, _file_identity(metadata)))
    for component in parts[:-1]:
        cursor = cursor / component
        metadata = metadata_for(cursor, directory=True)
        directories.append((cursor, _file_identity(metadata)))
    candidate = root.joinpath(*parts)
    before_path = metadata_for(candidate, directory=False)
    if before_path.st_size > MAX_ACTIVE_EVIDENCE_BYTES:
        raise CwError("Phase evidence exceeds its size limit", ErrorCode.SUPERSESSION_INVALID)

    descriptor = -1
    try:
        descriptor = os.open(candidate, os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0))
        before = os.fstat(descriptor)
        identity = _file_identity(before)
        if (
            not _path_snapshot_matches(before_path, identity)
            or not stat.S_ISREG(before.st_mode)
            or before.st_nlink != 1
            or before.st_size > MAX_ACTIVE_EVIDENCE_BYTES
        ):
            raise CwError("Phase evidence changed before it could be read safely", ErrorCode.OPERATION_CONFLICT)
        chunks: list[bytes] = []
        total = 0
        while True:
            block = os.read(descriptor, min(65_536, MAX_ACTIVE_EVIDENCE_BYTES - total + 1))
            if not block:
                break
            total += len(block)
            if total > MAX_ACTIVE_EVIDENCE_BYTES:
                raise CwError("Phase evidence exceeds its size limit", ErrorCode.SUPERSESSION_INVALID)
            chunks.append(block)
        after = os.fstat(descriptor)
        if _file_identity(after) != identity or total != after.st_size:
            raise CwError("Phase evidence changed while it was read", ErrorCode.OPERATION_CONFLICT)
        after_path = metadata_for(candidate, directory=False)
        if not _path_snapshot_matches(after_path, identity):
            raise CwError("Phase evidence path changed while it was read", ErrorCode.OPERATION_CONFLICT)
        for directory, expected in directories:
            current = metadata_for(directory, directory=True)
            if _file_identity(current) != expected:
                raise CwError("Phase evidence parent changed while it was read", ErrorCode.OPERATION_CONFLICT)
        return b"".join(chunks)
    except CwError:
        raise
    except OSError as exc:
        raise CwError("Phase evidence cannot be opened safely", ErrorCode.SUPERSESSION_INVALID) from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _read_active_phase_evidence(root: Path, path: Path) -> tuple[dict[str, Any], str]:
    """Read and hash one evidence file from one stable, non-followed file identity."""
    try:
        parts = path.relative_to(root).parts
    except ValueError as exc:
        raise CwError("Phase evidence is outside the project", ErrorCode.SUPERSESSION_INVALID) from exc
    if not parts or any(part in {"", ".", ".."} for part in parts):
        raise CwError("Phase evidence cannot be opened safely", ErrorCode.SUPERSESSION_INVALID)

    if os.open in os.supports_dir_fd and hasattr(os, "O_NOFOLLOW") and hasattr(os, "O_DIRECTORY"):
        directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        file_flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | os.O_NOFOLLOW
        descriptors: list[int] = []
        try:
            current = os.open(root, directory_flags)
            descriptors.append(current)
            for component in parts[:-1]:
                current = os.open(component, directory_flags, dir_fd=current)
                descriptors.append(current)
            descriptor = os.open(parts[-1], file_flags, dir_fd=current)
            descriptors.append(descriptor)
            before = os.fstat(descriptor)
            if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > MAX_ACTIVE_EVIDENCE_BYTES:
                raise CwError("Phase evidence is unsafe or exceeds its size limit", ErrorCode.SUPERSESSION_INVALID)
            chunks: list[bytes] = []
            total = 0
            while True:
                block = os.read(descriptor, min(65_536, MAX_ACTIVE_EVIDENCE_BYTES - total + 1))
                if not block:
                    break
                total += len(block)
                if total > MAX_ACTIVE_EVIDENCE_BYTES:
                    raise CwError("Phase evidence exceeds its size limit", ErrorCode.SUPERSESSION_INVALID)
                chunks.append(block)
            after = os.fstat(descriptor)
            identity = (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns)
            final_identity = (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)
            try:
                path_metadata = os.stat(parts[-1], dir_fd=current, follow_symlinks=False)
            except OSError as exc:
                raise CwError("Phase evidence path changed while it was read", ErrorCode.OPERATION_CONFLICT) from exc
            if (
                identity != final_identity or total != after.st_size
                or not stat.S_ISREG(path_metadata.st_mode) or path_metadata.st_nlink != 1
                or (path_metadata.st_dev, path_metadata.st_ino) != (before.st_dev, before.st_ino)
            ):
                raise CwError("Phase evidence changed while it was read", ErrorCode.OPERATION_CONFLICT)
            raw = b"".join(chunks)
        except CwError:
            raise
        except OSError as exc:
            raise CwError("Phase evidence cannot be opened safely", ErrorCode.SUPERSESSION_INVALID) from exc
        finally:
            for descriptor in reversed(descriptors):
                try:
                    os.close(descriptor)
                except OSError:
                    pass
    elif os.name == "nt":
        raw = _read_windows_active_phase_evidence(root, path, parts)
    else:
        raise CwError("Phase evidence cannot be opened safely", ErrorCode.SUPERSESSION_INVALID)

    def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"duplicate JSON key: {key}")
            result[key] = value
        return result

    try:
        payload = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise CwError("Phase evidence JSON is invalid", ErrorCode.SUPERSESSION_INVALID) from exc
    if not isinstance(payload, dict):
        raise CwError("Phase evidence is invalid", ErrorCode.SUPERSESSION_INVALID)
    return payload, sha256_bytes(raw)


def _artifact_path(root: Path, value: str) -> tuple[str, tuple[int, int, int, int, int]]:
    if (
        not isinstance(value, str)
        or not value
        or len(value.encode("utf-8")) > 1024
        or value != value.strip()
        or unicodedata.normalize("NFC", value) != value
        or "\\" in value
        or value.startswith("/")
        or _WINDOWS_DRIVE.match(value)
        or any(ord(char) < 32 for char in value)
        or any(part in {"", ".", ".."} for part in value.split("/"))
    ):
        raise CwError(
            f"Artifact path is not canonical: {value!r}",
            ErrorCode.INVALID_ARTIFACT,
            "Use an existing repository-relative POSIX path.",
            exit_code=2,
        )
    if value.split("/", 1)[0] in {".git", ".cw", ".codex"}:
        raise CwError(
            "Artifact targets protected workflow metadata",
            ErrorCode.INVALID_ARTIFACT,
            exit_code=2,
        )
    try:
        path = safe_project_path(root, value, must_exist=True)
        metadata = path.stat(follow_symlinks=False)
    except (CwError, OSError) as exc:
        raise CwError(
            f"Artifact is missing or unsafe: {value}",
            ErrorCode.INVALID_ARTIFACT,
            details=getattr(exc, "message", str(exc)),
            exit_code=2,
        ) from exc
    _ensure_no_symlink_ancestors(root, value)
    if path.is_symlink() or not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
        raise CwError(
            f"Artifact must be a regular non-linked file: {value}",
            ErrorCode.INVALID_ARTIFACT,
            exit_code=2,
        )
    return value, _file_identity(metadata)


def _ensure_no_symlink_ancestors(root: Path, value: str) -> None:
    cursor = root
    components = value.split("/")
    for index, component in enumerate(components):
        cursor = cursor / component
        try:
            mode = cursor.lstat().st_mode
        except OSError as exc:
            raise CwError(
                f"Amended path cannot be safely inspected: {value}",
                ErrorCode.INVALID_ARTIFACT,
                details=str(exc),
                exit_code=2,
            ) from exc
        if stat.S_ISLNK(mode):
            raise CwError(
                f"Amended path contains a symbolic link: {value}",
                ErrorCode.INVALID_ARTIFACT,
                exit_code=2,
            )
        if index < len(components) - 1 and not stat.S_ISDIR(mode):
            raise CwError(
                f"Amended path parent is not a directory: {value}",
                ErrorCode.INVALID_ARTIFACT,
                exit_code=2,
            )


def _scope_file_path(root: Path, value: str) -> tuple[str, tuple[int, int, int, int, int]]:
    """Validate one exact repository file used to widen the active review scope."""
    if (
        not isinstance(value, str)
        or not value
        or len(value.encode("utf-8")) > 1024
        or value != value.strip()
        or unicodedata.normalize("NFC", value) != value
        or "\\" in value
        or value.startswith("/")
        or _WINDOWS_DRIVE.match(value)
        or any(ord(char) < 32 for char in value)
        or any(part in {"", ".", ".."} for part in value.split("/"))
        or any(char in value for char in "*?[]")
    ):
        raise CwError(
            f"Review path must be a canonical exact repository file: {value!r}",
            ErrorCode.INVALID_ARTIFACT,
            "Use an existing repository-relative POSIX file path without wildcards.",
            exit_code=2,
        )
    if value.split("/", 1)[0] in {".git", ".cw", ".codex"}:
        raise CwError("Review path targets protected workflow metadata", ErrorCode.INVALID_ARTIFACT, exit_code=2)
    try:
        path = safe_project_path(root, value, must_exist=True)
        metadata = path.stat(follow_symlinks=False)
    except (CwError, OSError) as exc:
        raise CwError(
            f"Review path is missing or unsafe: {value}",
            ErrorCode.INVALID_ARTIFACT,
            details=getattr(exc, "message", str(exc)),
            exit_code=2,
        ) from exc
    _ensure_no_symlink_ancestors(root, value)
    if path.is_symlink() or not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
        raise CwError(
            f"Review path must be a regular non-linked file: {value}",
            ErrorCode.INVALID_ARTIFACT,
            exit_code=2,
        )
    return value, _file_identity(metadata)


def _declared_artifact_review_path_state(root: Path, value: str) -> str | None:
    """Fingerprint an exact declared artifact path, allowing a future output to be absent."""
    if (
        not isinstance(value, str)
        or not value
        or len(value.encode("utf-8")) > 1024
        or value != value.strip()
        or unicodedata.normalize("NFC", value) != value
        or "\\" in value
        or value.startswith("/")
        or _WINDOWS_DRIVE.match(value)
        or any(ord(char) < 32 for char in value)
        or any(part in {"", ".", ".."} for part in value.split("/"))
        or any(char in value for char in "*?[]")
        or value.split("/", 1)[0] in {".git", ".cw", ".codex"}
    ):
        raise CwError(
            f"Declared artifact review path is not a canonical exact project path: {value!r}",
            ErrorCode.INVALID_ARTIFACT,
            exit_code=2,
        )
    try:
        safe_project_path(root, value)
    except CwError as exc:
        raise CwError(
            f"Declared artifact review path is unsafe: {value}",
            ErrorCode.INVALID_ARTIFACT,
            details=exc.message,
            exit_code=2,
        ) from exc

    cursor = root
    components = value.split("/")
    for index, component in enumerate(components):
        cursor = cursor / component
        try:
            metadata = cursor.lstat()
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise CwError(
                f"Declared artifact review path cannot be inspected: {value}",
                ErrorCode.INVALID_ARTIFACT,
                details=str(exc),
                exit_code=2,
            ) from exc
        if stat.S_ISLNK(metadata.st_mode):
            raise CwError(
                f"Declared artifact review path contains a symbolic link: {value}",
                ErrorCode.INVALID_ARTIFACT,
                exit_code=2,
            )
        if index < len(components) - 1:
            if not stat.S_ISDIR(metadata.st_mode):
                raise CwError(
                    f"Declared artifact review path parent is not a directory: {value}",
                    ErrorCode.INVALID_ARTIFACT,
                    exit_code=2,
                )
            continue
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
            raise CwError(
                f"Declared artifact review path is not a regular non-linked file: {value}",
                ErrorCode.INVALID_ARTIFACT,
                exit_code=2,
            )
        return _hash_scope_file(root, value, _file_identity(metadata))
    return None


def _hash_scope_file(
    root: Path,
    value: str,
    expected_identity: tuple[int, int, int, int, int] | None = None,
) -> str:
    """Hash a scoped file through a no-follow descriptor where supported."""
    if not _safe_scope_reference(value):
        raise CwError("Review path is not a safe project-relative file", ErrorCode.INVALID_ARTIFACT)
    _ensure_no_symlink_ancestors(root, value)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    directory_flags = flags | getattr(os, "O_DIRECTORY", 0)
    descriptors: list[int] = []
    expected_path_identity: tuple[int, int, int, int, int] | None = None
    try:
        project_root = root.resolve(strict=True)
        if os.open in os.supports_dir_fd and hasattr(os, "O_DIRECTORY"):
            parent_fd = os.open(project_root, directory_flags)
            descriptors.append(parent_fd)
            if not stat.S_ISDIR(os.fstat(parent_fd).st_mode):
                raise OSError("project root is not a directory")
            components = value.split("/")
            for component in components[:-1]:
                parent_fd = os.open(component, directory_flags, dir_fd=parent_fd)
                descriptors.append(parent_fd)
            descriptor = os.open(components[-1], flags, dir_fd=parent_fd)
        else:
            safe_path = safe_project_path(root, value, must_exist=True)
            path_metadata = safe_path.stat(follow_symlinks=False)
            expected_path_identity = _file_identity(path_metadata)
            if not stat.S_ISREG(path_metadata.st_mode) or path_metadata.st_nlink != 1:
                raise CwError("Review path is not a regular non-linked file", ErrorCode.INVALID_ARTIFACT)
            descriptor = os.open(safe_path, flags)
        descriptors.append(descriptor)
        before = os.fstat(descriptor)
        observed_identity = _file_identity(before)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_nlink != 1
            or (expected_path_identity is not None and not _path_snapshot_matches(before, expected_path_identity))
            or (expected_identity is not None and not _path_snapshot_matches(before, expected_identity))
        ):
            raise CwError("Review path changed or is not a regular file", ErrorCode.OPERATION_CONFLICT, exit_code=4)
        digest = hashlib.sha256()
        with os.fdopen(os.dup(descriptor), "rb") as stream:
            while chunk := stream.read(1024 * 1024):
                digest.update(chunk)
        after = os.fstat(descriptor)
        if _file_identity(after) != observed_identity:
            raise CwError("Review path changed while it was being read", ErrorCode.OPERATION_CONFLICT, exit_code=4)
        _ensure_no_symlink_ancestors(root, value)
        return f"sha256:{digest.hexdigest()}"
    except CwError:
        raise
    except OSError as exc:
        raise CwError(
            "Review path cannot be opened and hashed safely",
            ErrorCode.INVALID_ARTIFACT,
            details=str(exc),
            exit_code=2,
        ) from exc
    finally:
        for descriptor in reversed(descriptors):
            try:
                os.close(descriptor)
            except OSError:
                pass


def _safe_scope_reference(value: Any) -> bool:
    return bool(
        isinstance(value, str)
        and value
        and len(value.encode("utf-8")) <= 1024
        and value == value.strip()
        and unicodedata.normalize("NFC", value) == value
        and "\\" not in value
        and not value.startswith("/")
        and not _WINDOWS_DRIVE.match(value)
        and not any(ord(char) < 32 for char in value)
        and not any(part in {"", ".", ".."} for part in value.split("/"))
        and value.split("/", 1)[0] not in {".git", ".cw", ".codex"}
        and not any(char in value for char in "*?[]")
    )


def _covered_by_review_paths(value: str, patterns: tuple[str, ...]) -> bool:
    for pattern in patterns:
        normalized = pattern.replace("\\", "/").removeprefix("./")
        if value == normalized or fnmatch.fnmatchcase(value, normalized):
            return True
        if "/**/" in normalized:
            prefix = normalized.split("/**/", 1)[0].rstrip("/")
            if value.startswith(prefix + "/"):
                return True
    return False


def _phase_depends_transitively_on(workflow: Workflow, phase_id: str, dependency_id: str) -> bool:
    """Return whether a phase declares a direct or transitive dependency."""
    phases = {phase.id: phase for phase in workflow.phases}
    pending = list(phases[phase_id].depends_on) if phase_id in phases else []
    visited: set[str] = set()
    while pending:
        current = pending.pop()
        if current == dependency_id:
            return True
        if current in visited:
            continue
        visited.add(current)
        dependency = phases.get(current)
        if dependency is not None:
            pending.extend(dependency.depends_on)
    return False


def _declared_review_producer(workflow: Workflow, target_phase_id: str, path: str) -> str:
    """Resolve one exact artifact owner and enforce the target's dependency boundary."""
    phase_positions = {phase.id: index for index, phase in enumerate(workflow.phases)}
    target_position = phase_positions.get(target_phase_id)
    if target_position is None:
        raise CwError("Review target phase does not exist", ErrorCode.INVALID_STATE, exit_code=3)
    matching = [
        (phase, artifact)
        for phase in workflow.phases
        for artifact in phase.artifacts
        if artifact.casefold() == path.casefold()
    ]
    if not matching:
        raise CwError(
            "Review additions may cover only an already-declared artifact",
            ErrorCode.FORBIDDEN_PLAN_CHANGE,
            details=f"{target_phase_id}:{path}",
            exit_code=3,
        )
    if len(matching) != 1 or matching[0][1] != path:
        raise CwError(
            "Reviewed artifact must have one exact, unambiguous producer",
            ErrorCode.INVALID_ARTIFACT,
            details=f"{target_phase_id}:{path}",
            exit_code=2,
        )
    producer = matching[0][0]
    producer_position = phase_positions[producer.id]
    if producer.id != target_phase_id and (
        producer_position >= target_position
        or not _phase_depends_transitively_on(workflow, target_phase_id, producer.id)
    ):
        raise CwError(
            "Cross-phase review requires a declared transitive dependency on the artifact producer",
            ErrorCode.FORBIDDEN_PLAN_CHANGE,
            details=f"{producer.id}->{target_phase_id}:{path}",
            exit_code=3,
        )
    return producer.id


def _live_processes(root: Path, workflow: Workflow, phase_id: str) -> None:
    from cw.core.session import load_session, session_path
    from cw.execution.processes import ProcessInspector
    from cw.execution.runs import load_active_run
    from cw.execution.session import active_batch

    inspector = ProcessInspector()
    session = load_session(root, workflow, workflow.phase(phase_id))
    if session is not None and inspector.inspect(session.get("owner_pid")).alive:
        raise CwError("An implementer process is active", ErrorCode.LOCKED, exit_code=3)
    run = load_active_run(root)
    if run is not None:
        if (
            inspector.inspect(run.get("supervisor_pid")).alive
            or inspector.inspect(run.get("process_pid")).alive
        ):
            raise CwError("A managed CW run is active", ErrorCode.LOCKED, exit_code=3)
        raise CwError(
            "An interrupted active run must be recovered before amendment",
            ErrorCode.TRANSACTION_RECOVERY_REQUIRED,
            exit_code=3,
        )
    if active_batch(root) is not None:
        raise CwError("A CW batch is active", ErrorCode.LOCKED, exit_code=3)
    # A stale, structurally valid session is evidence to supersede, not proof
    # that an implementer remains alive. Malformed sessions fail in load_session.
    if session_path(root).exists() and session is None:
        raise CwError("Implementer session is ambiguous", ErrorCode.INVALID_STATE, exit_code=3)


def _evidence_for_phase(
    root: Path,
    workflow: Workflow,
    state: dict[str, Any],
    phase_id: str,
    *,
    allow_unrelated_runtime_evidence: bool = False,
) -> list[dict[str, str]]:
    evidence: list[dict[str, str]] = []
    candidates = (
        (root / ".cw/runtime/READY_FOR_REVIEW.json", "readiness"),
        (root / ".cw/runtime/implementer-session.json", "session"),
    )
    for path, kind in candidates:
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise CwError("Active phase evidence cannot be inspected", ErrorCode.SUPERSESSION_INVALID) from exc
        payload, evidence_sha256 = _read_active_phase_evidence(root, path)
        if payload.get("phase") != phase_id:
            if allow_unrelated_runtime_evidence:
                continue
            raise CwError("Active phase evidence is ambiguous", ErrorCode.SUPERSESSION_INVALID)
        if kind == "readiness":
            allowed = {
                "schema_version", "session_id", "phase", "status",
                "artifacts", "checks_executed", "verification_receipt",
                "candidate_context",
            }
            old_phase = workflow.phase(phase_id)
            artifact_values = payload.get("artifacts")
            checks = payload.get("checks_executed")
            approved_commands = {item.command for item in old_phase.required_commands}
            if payload.get("schema_version") == 2:
                try:
                    from cw.core.artifact_adoption import (
                        validate_candidate_context_provenance,
                    )

                    validate_candidate_context_provenance(
                        root, workflow, state, old_phase,
                        payload.get("candidate_context"),
                        session_id=payload.get("session_id"),
                    )
                except CwError as exc:
                    raise CwError(
                        "Readiness adoption provenance is invalid or incompatible with its plan",
                        ErrorCode.SUPERSESSION_INVALID,
                        details=exc.message,
                    ) from exc
            if (
                set(payload) - allowed
                or isinstance(payload.get("schema_version"), bool)
                or payload.get("schema_version") not in {1, 2}
                or payload.get("status") != "READY_FOR_REVIEW"
                or payload.get("schema_version") == 1
                and re.fullmatch(r"[0-9a-f]{32}", str(payload.get("session_id"))) is None
                or payload.get("schema_version") == 2
                and not isinstance(payload.get("candidate_context"), dict)
                or not isinstance(artifact_values, list)
                or not all(isinstance(value, str) for value in artifact_values)
                # This receipt is about to be superseded. Preserve its identity
                # and hash even when its artifact list is incompatible with the
                # current scope; never treat it as acceptance for the proposal.
                or not isinstance(checks, list)
                or any(
                    not isinstance(check, dict)
                    or set(check) - {"command", "exit_code"}
                    or check.get("command") not in approved_commands
                    or isinstance(check.get("exit_code"), bool)
                    or not isinstance(check.get("exit_code"), int)
                    for check in checks
                )
            ):
                raise CwError("Readiness evidence is invalid", ErrorCode.SUPERSESSION_INVALID)
        evidence.append({
            "kind": kind,
            "path": path.relative_to(root).as_posix(),
            "sha256": evidence_sha256,
        })
    for directory, kind in (("reviews", "review"), ("validation", "validation")):
        parent = root / ".cw" / directory
        for path in sorted(parent.glob("*.json")):
            payload, evidence_sha256 = _read_active_phase_evidence(root, path)
            if payload.get("phase") == phase_id:
                workflow_id = payload.get("workflow", payload.get("workflow_id"))
                if workflow_id != workflow.id:
                    raise CwError("Phase evidence belongs to another workflow", ErrorCode.SUPERSESSION_INVALID)
                evidence.append({
                    "kind": kind,
                    "path": path.relative_to(root).as_posix(),
                    "sha256": evidence_sha256,
                })
    return evidence


def _proposal_identity(
    phase_id: str,
    artifacts: list[str],
    workflow_sha: str,
    state_sha: str,
    reason: str,
    operator: str,
) -> str:
    payload = {
        "operation": "ADD_PHASE_ARTIFACT",
        "phase": phase_id,
        "added_artifacts": artifacts,
        "expected_workflow_sha256": workflow_sha,
        "expected_state_sha256": state_sha,
        "reason": reason,
        "operator": operator,
    }
    return "pa-" + sha256_bytes(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).removeprefix("sha256:")


def _active_preflight(
    root: Path,
    phase_id: str,
    artifacts: list[str],
    expected_workflow_sha256: str,
    expected_state_sha256: str,
    reason: str,
    *,
    operator: str,
    review_paths: list[str] | None = None,
    justifications: dict[str, str] | None = None,
    future_artifact_review_paths: list[tuple[str, str, str]] | None = None,
    allow_retryable_error: bool = False,
) -> dict[str, Any]:
    ensure_no_pending_plan_amendment(root)
    if not isinstance(artifacts, list) or not all(isinstance(item, str) for item in artifacts):
        raise CwError("Artifact additions must be a list of path strings", ErrorCode.USAGE_ERROR, exit_code=2)
    if review_paths is not None and (
        not isinstance(review_paths, list)
        or not all(isinstance(item, str) for item in review_paths)
    ):
        raise CwError("Review path additions must be a list of path strings", ErrorCode.USAGE_ERROR, exit_code=2)
    if justifications is not None and (
        not isinstance(justifications, dict)
        or not all(isinstance(key, str) and isinstance(value, str) for key, value in justifications.items())
    ):
        raise CwError("Path justifications must map strings to strings", ErrorCode.USAGE_ERROR, exit_code=2)
    if future_artifact_review_paths is not None and (
        not isinstance(future_artifact_review_paths, list)
        or not all(
            isinstance(item, tuple)
            and len(item) == 3
            and all(isinstance(value, str) for value in item)
            for item in future_artifact_review_paths
        )
    ):
        raise CwError(
            "Future declared-artifact review additions must contain phase, path, and justification strings",
            ErrorCode.USAGE_ERROR,
            exit_code=2,
        )
    if not isinstance(reason, str) or not isinstance(operator, str):
        raise CwError("Plan amendment reason and operator must be strings", ErrorCode.USAGE_ERROR, exit_code=2)
    if not isinstance(expected_workflow_sha256, str) or not isinstance(expected_state_sha256, str):
        raise CwError("Plan amendment requires workflow and state SHA-256 values", ErrorCode.USAGE_ERROR, exit_code=2)
    review_paths = list(review_paths or [])
    justifications = dict(justifications or {})
    future_artifact_review_paths = list(future_artifact_review_paths or [])
    if not reason.strip() or len(reason.encode("utf-8")) > 4096:
        raise CwError("Plan amendment requires a reason", ErrorCode.USAGE_ERROR, exit_code=2)
    if not artifacts and not review_paths and not future_artifact_review_paths:
        raise CwError("At least one artifact or review path addition is required", ErrorCode.USAGE_ERROR, exit_code=2)
    all_requested_paths = set(artifacts) | set(review_paths) | {
        path for _, path, _ in future_artifact_review_paths
    }
    if (
        len(artifacts) > 100
        or len(review_paths) > 100
        or len(future_artifact_review_paths) > 100
        or len(all_requested_paths) > 100
    ):
        raise CwError("Active plan amendment exceeds the 100-path limit", ErrorCode.USAGE_ERROR, exit_code=2)
    workflow_sha = workflow_hash(root / ".codex/workflow/phases.yaml")
    state_sha = _state_hash(root)
    if _normalized_sha256(expected_workflow_sha256) != workflow_sha:
        raise CwError(
            "Workflow changed since the amendment was prepared",
            ErrorCode.STALE_WORKFLOW_SHA,
            "Run cw plan show --json and prepare the amendment again.",
            exit_code=4,
        )
    if _normalized_sha256(expected_state_sha256) != state_sha:
        raise CwError(
            "Workflow state changed since the amendment was prepared",
            ErrorCode.STALE_STATE_SHA,
            "Run cw plan show --json and prepare the amendment again.",
            exit_code=4,
        )
    state = load_state(root)
    workflow = load_workflow(root)
    status = WorkflowState(str(state.get("status")))
    error_context: dict[str, Any] | None = None
    error_state_allowed = False
    if allow_retryable_error and status is WorkflowState.ERROR:
        from .recovery import RETRYABLE_OPERATIONS, retryable_infrastructure_error

        metadata = retryable_infrastructure_error(state)
        history = state.get("history")
        last_event = history[-1] if isinstance(history, list) and history else None
        try:
            code = ErrorCode(str(metadata.get("error_code"))) if isinstance(metadata, dict) else None
        except ValueError:
            code = None
        error_state_allowed = bool(
            isinstance(metadata, dict)
            and metadata.get("retryable") is True
            and metadata.get("phase") == phase_id
            and metadata.get("operation") in {"implementation", "review", "verification"}
            and code in RETRYABLE_OPERATIONS
            and RETRYABLE_OPERATIONS.get(code) == metadata.get("operation")
            and isinstance(last_event, dict)
            and last_event.get("action") in {"infrastructure_error", "retry_failed"}
            and last_event.get("phase") == phase_id
            and last_event.get("error_code") == metadata.get("error_code")
            and last_event.get("operation") == metadata.get("operation")
            and (
                last_event.get("action") != "retry_failed"
                or last_event.get("retry_id") == metadata.get("retry_id")
            )
            and isinstance(state.get("last_error"), str)
            and state["last_error"].startswith(f"{metadata.get('error_code')}:")
        )
        if error_state_allowed:
            error_context = {
                "error_code": metadata["error_code"],
                "operation": metadata["operation"],
                "phase": metadata["phase"],
                "occurred_at": metadata["occurred_at"],
                "retry_id": metadata.get("retry_id"),
            }
    if (
        status not in ACTIVE_AMENDMENT_STATES
        and not error_state_allowed
    ) or workflow.status != "APPROVED":
        raise CwError(
            "Active artifact amendment is not allowed in the current state",
            ErrorCode.INVALID_STATE,
            exit_code=3,
        )
    if state.get("current_phase") != phase_id:
        raise CwError(
            "Only the current active phase can be amended",
            ErrorCode.INVALID_STATE,
            exit_code=3,
        )
    try:
        phase = workflow.phase(phase_id)
    except KeyError as exc:
        raise CwError("Amendment phase does not exist", ErrorCode.INVALID_STATE, exit_code=3) from exc
    from .gates import gate_path
    from .revisions import active_revision, audit_validations

    if gate_path(root, phase_id).exists():
        raise CwError("A completed or gated phase cannot be amended", ErrorCode.INVALID_GATE, exit_code=3)
    validate_state(root, state, workflow)
    audit_history(root, workflow, state)
    audit_validations(root, workflow, state)
    _live_processes(root, workflow, phase_id)
    normalized: list[str] = []
    normalized_review_paths: list[str] = []
    identities: dict[str, tuple[int, int, int, int, int]] = {}
    declared = {value.casefold(): value for item in workflow.phases for value in item.artifacts}
    for raw in artifacts:
        value, identity = _artifact_path(root, raw)
        folded = value.casefold()
        if folded in declared or folded in {item.casefold() for item in normalized}:
            raise CwError(
                f"Artifact is already declared or collides by case: {value}",
                ErrorCode.INVALID_ARTIFACT,
                exit_code=2,
            )
        if not _covered_by_review_paths(value, (*phase.review_paths, *review_paths)):
            raise CwError(
                f"Artifact is outside the phase review_paths and proposed additions: {value}",
                ErrorCode.INVALID_ARTIFACT,
                exit_code=2,
            )
        normalized.append(value)
        identities[value] = identity
    declared_review_paths = {
        value.casefold(): value
        for item in workflow.phases
        for value in item.review_paths
    }
    seen_review_paths: set[str] = set()
    for raw in review_paths:
        value, identity = _scope_file_path(root, raw)
        folded = value.casefold()
        if folded in declared_review_paths and not _covered_by_review_paths(value, phase.review_paths):
            producer = _declared_review_producer(workflow, phase_id, value)
            if producer != phase_id:
                raise CwError(
                    "Existing cross-phase references require declared-artifact review syntax",
                    ErrorCode.INVALID_ARTIFACT,
                    exit_code=2,
                )
            for other_phase in workflow.phases:
                for existing in other_phase.review_paths:
                    if existing.casefold() == folded:
                        if existing != value:
                            raise CwError("Review reference collides by case", ErrorCode.INVALID_ARTIFACT, exit_code=2)
                        _declared_review_producer(workflow, other_phase.id, value)
        if (
            folded in seen_review_paths
            or _covered_by_review_paths(value, phase.review_paths)
        ):
            raise CwError(
                f"Review path is already declared, covered, or collides by case: {value}",
                ErrorCode.INVALID_ARTIFACT,
                exit_code=2,
            )
        normalized_review_paths.append(value)
        identities[value] = identity
        seen_review_paths.add(folded)
    requested_paths = set(normalized) | set(normalized_review_paths)
    if allow_retryable_error or justifications:
        if set(justifications) != requested_paths or any(
            not isinstance(value, str) or not value.strip() or len(value.encode("utf-8")) > 4096
            for value in justifications.values()
        ):
            raise CwError(
                "Each added path requires exactly one non-empty justification",
                ErrorCode.USAGE_ERROR,
                exit_code=2,
            )
    elif normalized_review_paths:
        raise CwError(
            "Review-scope additions require a justification for every path",
            ErrorCode.USAGE_ERROR,
            exit_code=2,
        )
    phase_positions = {item.id: index for index, item in enumerate(workflow.phases)}
    current_position = phase_positions.get(phase_id)
    if current_position is None:
        raise CwError("Current phase is missing from the workflow", ErrorCode.INVALID_STATE, exit_code=3)
    normalized_future_review_paths: list[dict[str, Any]] = []
    future_file_state: dict[tuple[str, str], str | None] = {}
    seen_future_review_paths: set[tuple[str, str]] = set()
    from .gates import gate_path

    for target_phase_id, raw_path, justification in future_artifact_review_paths:
        target_position = phase_positions.get(target_phase_id)
        if target_position is None or target_position < current_position:
            raise CwError(
                "Declared-artifact review additions may target only the active or a later workflow phase",
                ErrorCode.INVALID_STATE,
                details=target_phase_id,
                exit_code=3,
            )
        if not justification.strip() or len(justification.encode("utf-8")) > 4096:
            raise CwError(
                "Each later-phase declared artifact requires a non-empty justification",
                ErrorCode.USAGE_ERROR,
                details=f"{target_phase_id}:{raw_path}",
                exit_code=2,
            )
        target_phase = workflow.phases[target_position]
        producer_phase_id = _declared_review_producer(workflow, target_phase_id, raw_path)
        producer_position = phase_positions[producer_phase_id]
        if target_position == current_position and producer_position >= current_position:
            raise CwError(
                "An active-phase review reference must be produced by an earlier dependency",
                ErrorCode.FORBIDDEN_PLAN_CHANGE,
                details=f"{producer_phase_id}->{target_phase_id}:{raw_path}",
                exit_code=3,
            )
        pair = (target_phase_id, raw_path)
        if (
            pair in seen_future_review_paths
            or (
                target_phase_id == phase_id
                and raw_path.casefold() in {value.casefold() for value in normalized_review_paths}
            )
            or _covered_by_review_paths(raw_path, target_phase.review_paths)
        ):
            raise CwError(
                "Declared artifact is already covered or repeated in its target phase",
                ErrorCode.INVALID_ARTIFACT,
                details=f"{target_phase_id}:{raw_path}",
                exit_code=2,
            )
        if target_position > current_position and (
            gate_path(root, target_phase_id).exists() or _evidence_for_phase(
                root, workflow, state, target_phase_id, allow_unrelated_runtime_evidence=True,
            )
        ):
            raise CwError(
                "A later phase with existing review, validation, readiness, or gate evidence cannot be amended",
                ErrorCode.INVALID_STATE,
                details=target_phase_id,
                exit_code=3,
            )
        observed_sha256 = _declared_artifact_review_path_state(root, raw_path)
        normalized_future_review_paths.append({
            "phase_id": target_phase_id,
            "producer_phase_id": producer_phase_id,
            "path": raw_path,
            "justification": justification.strip(),
            "observed_sha256": observed_sha256,
        })
        future_file_state[pair] = observed_sha256
        seen_future_review_paths.add(pair)
    normalized_future_review_paths.sort(
        key=lambda item: (phase_positions[item["phase_id"]], item["path"]),
    )
    document = _read_document(root / ".codex/workflow/phases.yaml")
    proposed = copy.deepcopy(document)
    matching = [item for item in proposed.get("phases", []) if item.get("id") == phase_id]
    if len(matching) != 1:
        raise CwError("Amendment phase is ambiguous", ErrorCode.FORBIDDEN_PLAN_CHANGE)
    matching[0].setdefault("artifacts", []).extend(normalized)
    matching[0].setdefault("review_paths", []).extend(normalized_review_paths)
    for item in normalized_future_review_paths:
        target = next(
            phase_document for phase_document in proposed.get("phases", [])
            if phase_document.get("id") == item["phase_id"]
        )
        target.setdefault("review_paths", []).append(item["path"])
    proposed.setdefault("workflow", {})["status"] = "PROPOSED"
    proposed_workflow = workflow_from_document(root, proposed)
    verification = copy.deepcopy(proposed)
    verification["workflow"]["status"] = document["workflow"]["status"]
    verification_phase = next(item for item in verification["phases"] if item["id"] == phase_id)
    verification_phase["artifacts"] = list(next(item for item in document["phases"] if item["id"] == phase_id).get("artifacts", []))
    verification_phase["review_paths"] = list(next(item for item in document["phases"] if item["id"] == phase_id).get("review_paths", []))
    for item in normalized_future_review_paths:
        target = next(
            phase_document for phase_document in verification["phases"]
            if phase_document.get("id") == item["phase_id"]
        )
        original_target = next(
            phase_document for phase_document in document["phases"]
            if phase_document.get("id") == item["phase_id"]
        )
        target["review_paths"] = list(original_target.get("review_paths", []))
    if verification != document:
        raise CwError(
            "Plan amendment contains a forbidden semantic change",
            ErrorCode.FORBIDDEN_PLAN_CHANGE,
            exit_code=3,
        )
    before_contract, before_contract_sha = _canonical_contract(workflow)
    after_contract, after_contract_sha = _canonical_contract(proposed_workflow)
    if before_contract != after_contract or before_contract_sha != after_contract_sha:
        raise CwError(
            "Completion Contract changes are forbidden",
            ErrorCode.COMPLETION_CONTRACT_CHANGE_REQUIRES_REBUILD,
            exit_code=3,
        )
    old_revision_id, old_revision_sha = active_revision(root, state, workflow)
    evidence = _evidence_for_phase(root, workflow, state, phase_id)
    proposal = _proposal_identity(
        phase_id, normalized, workflow_sha, state_sha, reason.strip(), operator,
    )
    return {
        "operation": "ADD_PHASE_REVIEW_SCOPE" if allow_retryable_error else "ADD_PHASE_ARTIFACT",
        "proposal_id": proposal,
        "phase": phase_id,
        "added_artifacts": normalized,
        "added_review_paths": normalized_review_paths,
        "future_artifact_review_paths": normalized_future_review_paths,
        "future_artifact_review_path_states": future_file_state,
        "justifications": {path: justifications[path].strip() for path in sorted(requested_paths) if path in justifications},
        "added_file_sha256": {
            path: (
                _hash_scope_file(root, path, identities[path])
                if allow_retryable_error else sha256_file(root / path)
            )
            for path in sorted(requested_paths)
        },
        "error_context": error_context,
        "removed_artifacts": [],
        "other_changes": [],
        "expected_workflow_sha256": workflow_sha,
        "expected_state_sha256": state_sha,
        "workflow_sha256": sha256_bytes(_serialize_workflow(proposed)),
        "completion_contract_sha256_before": before_contract_sha or "none",
        "completion_contract_sha256_after": after_contract_sha or "none",
        "completion_contract_preserved": True,
        "old_plan_revision_id": old_revision_id,
        "old_plan_revision_sha256": old_revision_sha,
        "evidence": evidence,
        "artifact_identities": identities,
        "document": proposed,
        "state": state,
        "workflow": workflow,
        "proposed_workflow": proposed_workflow,
        "reason": reason.strip(),
        "operator": operator,
        "dry_run": True,
        "approval_required": True,
        "status": WorkflowState.PLAN_PROPOSED.value,
    }


def prepare_active_artifact_amendment(
    root: Path,
    phase_id: str,
    artifacts: list[str],
    expected_workflow_sha256: str,
    expected_state_sha256: str,
    reason: str,
    *,
    operator: str = "local-operator",
) -> dict[str, Any]:
    """Validate and describe an active artifact amendment without writing."""

    prepared = _active_preflight(
        root, phase_id, artifacts, expected_workflow_sha256,
        expected_state_sha256, reason, operator=operator,
    )
    return {
        key: value for key, value in prepared.items()
        if key not in {"artifact_identities", "document", "state", "workflow", "proposed_workflow", "evidence"}
    } | {"superseded_evidence": [item["path"] for item in prepared["evidence"]]}


def _canonical_payload_bytes(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _active_scope_proposal_digest(payload: dict[str, Any]) -> str:
    body = {key: value for key, value in payload.items() if key not in {"proposal_id", "proposal_sha256"}}
    return sha256_bytes(_canonical_payload_bytes(body))


def _active_scope_proposal_path(root: Path, proposal_id: str) -> Path:
    if re.fullmatch(r"pa-[0-9a-f]{64}", proposal_id) is None:
        raise CwError("Active amendment proposal identity is invalid", ErrorCode.PLAN_AMEND_INTEGRITY_ERROR)
    directory = safe_directory(root / ACTIVE_AMENDMENT_PROPOSALS, ACTIVE_AMENDMENT_PROPOSALS)
    path = directory / f"{proposal_id}.json"
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise CwError("Active amendment proposal is unsafe", ErrorCode.PLAN_AMEND_INTEGRITY_ERROR)
    return path


def _make_active_scope_proposal(prepared: dict[str, Any], *, created_at: str | None = None) -> dict[str, Any]:
    workflow: Workflow = prepared["workflow"]
    state: dict[str, Any] = prepared["state"]
    body: dict[str, Any] = {
        "schema_version": 3 if prepared.get("future_artifact_review_paths") else 1,
        "kind": "active_plan_amendment_proposal",
        "project": workflow.id,
        "workflow_id": workflow.id,
        "phase": prepared["phase"],
        "expected_workflow_sha256": prepared["expected_workflow_sha256"],
        "expected_state_sha256": prepared["expected_state_sha256"],
        "expected_state": state["status"],
        "active_plan_revision_id": prepared["old_plan_revision_id"],
        "active_plan_revision_sha256": prepared["old_plan_revision_sha256"],
        "added_artifacts": prepared["added_artifacts"],
        "added_review_paths": prepared["added_review_paths"],
        **(
            {"future_artifact_review_paths": prepared["future_artifact_review_paths"]}
            if prepared.get("future_artifact_review_paths") else {}
        ),
        "justifications": prepared["justifications"],
        "added_file_sha256": prepared["added_file_sha256"],
        "semantic_diff": {
            "artifacts": {"add": prepared["added_artifacts"], "remove": []},
            "review_paths": {"add": prepared["added_review_paths"], "remove": []},
            **(
                {"future_phase_review_paths": [
                    {
                        "phase_id": item["phase_id"],
                        "path": item["path"],
                        "producer_phase_id": item["producer_phase_id"],
                    }
                    for item in prepared["future_artifact_review_paths"]
                ]}
                if prepared.get("future_artifact_review_paths") else {}
            ),
            "workflow_sha256_after": prepared["workflow_sha256"],
            "completion_contract_sha256": prepared["completion_contract_sha256_before"],
        },
        "affected_evidence": prepared["evidence"],
        "impact": {
            "readiness": "superseded" if any(item["kind"] == "readiness" for item in prepared["evidence"]) else "none",
            "reviews": "superseded" if any(item["kind"] == "review" for item in prepared["evidence"]) else "none",
            "validations": "superseded" if any(item["kind"] == "validation" for item in prepared["evidence"]) else "none",
            "current_phase_gate": "not created; a gated phase is ineligible",
            "earlier_phase_gates": "preserved",
            "plan_approval_required": True,
        },
        "completion_contract_sha256": prepared["completion_contract_sha256_before"],
        "completion_contract_preserved": True,
        "error_context": prepared["error_context"],
        "reason": prepared["reason"],
        "operator": prepared["operator"],
        "created_at": created_at or utc_now(),
    }
    digest = _active_scope_proposal_digest(body)
    body["proposal_id"] = "pa-" + digest.removeprefix("sha256:")
    body["proposal_sha256"] = digest
    return body


def _validate_active_scope_proposal(root: Path, proposal_id: str) -> dict[str, Any]:
    path = _active_scope_proposal_path(root, proposal_id)
    if not path.is_file():
        raise CwError("Active amendment proposal does not exist", ErrorCode.PLAN_AMEND_INTEGRITY_ERROR)
    payload = load_json(path)
    if not isinstance(payload, dict):
        raise CwError("Active amendment proposal integrity check failed", ErrorCode.PLAN_AMEND_INTEGRITY_ERROR)
    base_required = {
        "schema_version", "kind", "project", "workflow_id", "phase", "expected_workflow_sha256",
        "expected_state_sha256", "expected_state", "active_plan_revision_id",
        "active_plan_revision_sha256", "added_artifacts", "added_review_paths",
        "justifications", "added_file_sha256", "semantic_diff", "affected_evidence", "impact",
        "completion_contract_sha256", "completion_contract_preserved", "error_context",
        "reason", "operator", "created_at", "proposal_id", "proposal_sha256",
    }
    version = payload.get("schema_version")
    future = payload.get("future_artifact_review_paths", [])
    required = base_required | ({"future_artifact_review_paths"} if version in {2, 3} else set())
    paths: list[Any] = []
    for field in ("added_artifacts", "added_review_paths"):
        values = payload.get(field)
        if isinstance(values, list):
            paths.extend(values)
    future_pairs: list[tuple[str, str]] = []
    if isinstance(future, list):
        for item in future:
            if isinstance(item, dict):
                path_value = item.get("path")
                phase_value = item.get("phase_id")
                if isinstance(phase_value, str) and isinstance(path_value, str):
                    future_pairs.append((phase_value, path_value))
    digest_values = payload.get("added_file_sha256")
    semantic = payload.get("semantic_diff")
    expected_semantic = {
        "artifacts": {"add": payload.get("added_artifacts"), "remove": []},
        "review_paths": {"add": payload.get("added_review_paths"), "remove": []},
        "workflow_sha256_after": semantic.get("workflow_sha256_after") if isinstance(semantic, dict) else None,
        "completion_contract_sha256": payload.get("completion_contract_sha256"),
    }
    if version == 2:
        expected_semantic["future_phase_review_paths"] = [
            {"phase_id": phase_id, "path": path_value}
            for phase_id, path_value in future_pairs
        ]
    elif version == 3:
        expected_semantic["future_phase_review_paths"] = [
            {
                "phase_id": item.get("phase_id"),
                "path": item.get("path"),
                "producer_phase_id": item.get("producer_phase_id"),
            }
            for item in (future if isinstance(future, list) else [])
            if isinstance(item, dict)
        ]
    affected = payload.get("affected_evidence") if isinstance(payload, dict) else None
    expected_impact = {
        "readiness": "superseded" if isinstance(affected, list) and any(item.get("kind") == "readiness" for item in affected if isinstance(item, dict)) else "none",
        "reviews": "superseded" if isinstance(affected, list) and any(item.get("kind") == "review" for item in affected if isinstance(item, dict)) else "none",
        "validations": "superseded" if isinstance(affected, list) and any(item.get("kind") == "validation" for item in affected if isinstance(item, dict)) else "none",
        "current_phase_gate": "not created; a gated phase is ineligible",
        "earlier_phase_gates": "preserved",
        "plan_approval_required": True,
    }
    sha_pattern = re.compile(r"sha256:[0-9a-f]{64}")
    if (
        not isinstance(payload, dict)
        or set(payload) != required
        or type(version) is not int
        or version not in {1, 2, 3}
        or (version == 1 and "future_artifact_review_paths" in payload)
        or (version in {2, 3} and (not isinstance(future, list) or not future))
        or payload.get("kind") != "active_plan_amendment_proposal"
        or not isinstance(payload.get("project"), str)
        or not payload.get("project")
        or payload.get("workflow_id") != payload.get("project")
        or payload.get("proposal_id") != proposal_id
        or payload.get("proposal_sha256") != _active_scope_proposal_digest(payload)
        or payload.get("proposal_id") != "pa-" + str(payload.get("proposal_sha256", "")).removeprefix("sha256:")
        or payload.get("completion_contract_preserved") is not True
        or not isinstance(payload.get("added_artifacts"), list)
        or not isinstance(payload.get("added_review_paths"), list)
        or not (payload["added_artifacts"] or payload["added_review_paths"] or future)
        or not isinstance(payload.get("justifications"), dict)
        or not isinstance(payload.get("added_file_sha256"), dict)
        or not all(isinstance(value, str) for value in payload.get("added_artifacts", []))
        or not all(isinstance(value, str) for value in payload.get("added_review_paths", []))
        or not all(_safe_scope_reference(value) for value in paths)
        or len(set(payload.get("added_artifacts", []))) != len(payload.get("added_artifacts", []))
        or len(set(payload.get("added_review_paths", []))) != len(payload.get("added_review_paths", []))
        or set(payload.get("justifications", {})) != set(paths)
        or not isinstance(digest_values, dict)
        or set(digest_values) != set(paths)
        or any(not isinstance(value, str) or sha_pattern.fullmatch(value) is None for value in (digest_values or {}).values())
        or any(
            not isinstance(value, str) or not value.strip() or len(value.encode("utf-8")) > 4096
            for value in payload.get("justifications", {}).values()
        )
        or any(
            not isinstance(item, dict)
            or set(item) != (
                {"phase_id", "path", "justification", "observed_sha256"}
                | ({"producer_phase_id"} if version == 3 else set())
            )
            or not isinstance(item.get("phase_id"), str)
            or not item["phase_id"]
            or (
                version == 3
                and (
                    not isinstance(item.get("producer_phase_id"), str)
                    or not item["producer_phase_id"]
                )
            )
            or not _safe_scope_reference(item.get("path"))
            or not isinstance(item.get("justification"), str)
            or not item["justification"].strip()
            or len(item["justification"].encode("utf-8")) > 4096
            or (
                item.get("observed_sha256") is not None
                and (
                    not isinstance(item.get("observed_sha256"), str)
                    or sha_pattern.fullmatch(item["observed_sha256"]) is None
                )
            )
            for item in (future if isinstance(future, list) else [])
        )
        or len(future_pairs) != len(set(future_pairs))
        or (version in {2, 3} and not future_pairs)
        or not isinstance(payload.get("affected_evidence"), list)
        or not isinstance(payload.get("impact"), dict)
        or payload.get("impact") != expected_impact
        or not isinstance(payload.get("semantic_diff"), dict)
        or payload.get("semantic_diff") != expected_semantic
        or payload.get("expected_state") not in {
            WorkflowState.IN_PROGRESS.value, WorkflowState.READY_FOR_REVIEW.value,
            WorkflowState.REVISION_REQUIRED.value, WorkflowState.ERROR.value,
        }
        or not isinstance(payload.get("active_plan_revision_id"), str)
        or re.fullmatch(r"pr-[0-9a-f]{64}", str(payload.get("active_plan_revision_id"))) is None
        or not isinstance(payload.get("active_plan_revision_sha256"), str)
        or sha_pattern.fullmatch(str(payload.get("active_plan_revision_sha256"))) is None
        or not isinstance(payload.get("completion_contract_sha256"), str)
        or not isinstance(payload.get("expected_workflow_sha256"), str)
        or sha_pattern.fullmatch(str(payload.get("expected_workflow_sha256"))) is None
        or not isinstance(payload.get("expected_state_sha256"), str)
        or sha_pattern.fullmatch(str(payload.get("expected_state_sha256"))) is None
        or not isinstance(payload.get("reason"), str)
        or not payload["reason"].strip()
        or not isinstance(payload.get("operator"), str)
        or not isinstance(payload.get("created_at"), str)
        or not payload["created_at"].strip()
        or (payload.get("error_context") is not None and not isinstance(payload.get("error_context"), dict))
    ):
        raise CwError("Active amendment proposal integrity check failed", ErrorCode.PLAN_AMEND_INTEGRITY_ERROR)
    return payload


def _public_active_scope_proposal(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        **payload,
        "status": "PENDING",
        "approval_required": True,
        "automatic_approval": False,
        "next_action": "Inspect this exact proposal, then explicitly authorize its proposal SHA-256 to apply.",
    }


def prepare_active_review_scope_amendment(
    root: Path,
    phase_id: str,
    artifacts: list[str],
    review_paths: list[str],
    justifications: dict[str, str],
    expected_workflow_sha256: str,
    expected_state_sha256: str,
    reason: str,
    *,
    operator: str = "local-operator",
    created_at: str | None = None,
    future_artifact_review_paths: list[tuple[str, str, str]] | None = None,
) -> dict[str, Any]:
    """Produce a deterministic, read-only preview for an active review-scope amendment."""
    prepared = _active_preflight(
        root, phase_id, artifacts, expected_workflow_sha256, expected_state_sha256, reason,
        operator=operator, review_paths=review_paths, justifications=justifications,
        future_artifact_review_paths=future_artifact_review_paths,
        allow_retryable_error=True,
    )
    payload = _make_active_scope_proposal(prepared, created_at=created_at)
    return _public_active_scope_proposal(payload)


def create_active_review_scope_proposal(
    root: Path,
    phase_id: str,
    artifacts: list[str],
    review_paths: list[str],
    justifications: dict[str, str],
    expected_workflow_sha256: str,
    expected_state_sha256: str,
    reason: str,
    *,
    operator: str = "local-operator",
    future_artifact_review_paths: list[tuple[str, str, str]] | None = None,
) -> dict[str, Any]:
    """Persist an immutable proposal without changing the active plan or state."""
    from .locking import operation_lock

    with operation_lock(root, "plan-amend-propose"):
        prepared = _active_preflight(
            root, phase_id, artifacts, expected_workflow_sha256, expected_state_sha256, reason,
            operator=operator, review_paths=review_paths, justifications=justifications,
            future_artifact_review_paths=future_artifact_review_paths,
            allow_retryable_error=True,
        )
        payload = _make_active_scope_proposal(prepared)
        directory = safe_directory(root / ACTIVE_AMENDMENT_PROPOSALS, ACTIVE_AMENDMENT_PROPOSALS, create=True)
        path = directory / f"{payload['proposal_id']}.json"
        if path.exists() or path.is_symlink():
            existing = _validate_active_scope_proposal(root, payload["proposal_id"])
            if existing != payload:
                raise CwError("Active amendment proposal identity collision", ErrorCode.PLAN_AMEND_INTEGRITY_ERROR)
        else:
            from .utils import atomic_json_new

            atomic_json_new(path, payload)
        return _public_active_scope_proposal(payload) | {
            "status": "PENDING",
            "proposal_reference": path.relative_to(root).as_posix(),
            "persisted": True,
        }


def show_active_review_scope_proposal(root: Path, proposal_id: str) -> dict[str, Any]:
    """Inspect an immutable proposal and report whether its CAS remains current."""
    payload = _validate_active_scope_proposal(root, proposal_id)
    current_workflow_sha = workflow_hash(root / ".codex/workflow/phases.yaml")
    current_state_sha = _state_hash(root)
    stale_reasons: list[str] = []
    if current_workflow_sha != payload["expected_workflow_sha256"]:
        stale_reasons.append("workflow changed")
    if current_state_sha != payload["expected_state_sha256"]:
        stale_reasons.append("state changed")
    try:
        from .revisions import active_revision

        current_state = load_state(root)
        current_workflow = load_workflow(root)
        if payload["project"] != current_workflow.id:
            stale_reasons.append("proposal targets another project")
        current_revision = active_revision(root, current_state, current_workflow)
        if current_revision != (
            payload["active_plan_revision_id"], payload["active_plan_revision_sha256"],
        ):
            stale_reasons.append("active plan revision changed")
        for value, digest in payload["added_file_sha256"].items():
            _, identity = _scope_file_path(root, value)
            if _hash_scope_file(root, value, identity) != digest:
                stale_reasons.append(f"amended file changed: {value}")
        phase_positions = {phase.id: index for index, phase in enumerate(current_workflow.phases)}
        current_position = phase_positions.get(str(payload["phase"]))
        for item in payload.get("future_artifact_review_paths", []):
            target_position = phase_positions.get(item["phase_id"])
            target_declares_artifact = (
                target_position is not None
                and item["path"] in current_workflow.phases[target_position].artifacts
            )
            if payload["schema_version"] == 3:
                try:
                    producer_phase_id = _declared_review_producer(
                        current_workflow, item["phase_id"], item["path"],
                    )
                except CwError:
                    producer_phase_id = None
                producer_matches = producer_phase_id == item["producer_phase_id"]
            else:
                producer_matches = target_declares_artifact
            producer_position = (
                phase_positions.get(str(item.get("producer_phase_id")))
                if payload["schema_version"] == 3 else None
            )
            active_predecessor_reference = (
                payload["schema_version"] == 3
                and current_position is not None
                and target_position == current_position
                and producer_position is not None
                and producer_position < current_position
            )
            if (
                current_position is None
                or target_position is None
                or target_position < current_position
                or (target_position == current_position and not active_predecessor_reference)
                or not producer_matches
            ):
                stale_reasons.append(f"declared artifact changed: {item['phase_id']}:{item['path']}")
                continue
            if _declared_artifact_review_path_state(root, item["path"]) != item["observed_sha256"]:
                stale_reasons.append(f"declared artifact changed: {item['path']}")
    except (CwError, OSError):
        stale_reasons.append("current project state cannot be verified")
    result = _public_active_scope_proposal(payload)
    result.update({
        "status": "STALE" if stale_reasons else "PENDING",
        "stale_reasons": stale_reasons,
        "current_workflow_sha256": current_workflow_sha,
        "current_state_sha256": current_state_sha,
        "next_action": (
            "Prepare a new proposal against current hashes." if stale_reasons
            else f"After human inspection, apply with proposal SHA-256 {payload['proposal_sha256']}."
        ),
    })
    return result


def _existing_active_amendment(root: Path, proposal_id: str) -> dict[str, Any] | None:
    directory = root / ".cw/plan-amendments"
    if not directory.is_dir() or directory.is_symlink():
        return None
    path = directory / f"{proposal_id}.json"
    if not path.is_file() or path.is_symlink():
        return None
    payload = load_json(path)
    result = payload.get("result") if isinstance(payload, dict) else None
    if (
        not isinstance(payload, dict)
        or payload.get("kind") != "plan_artifact_amendment"
        or payload.get("proposal_id") != proposal_id
        or not isinstance(result, dict)
    ):
        raise CwError("Amendment replay evidence is inconsistent", ErrorCode.OPERATION_CONFLICT)
    return {**result, "idempotent_replay": True}


def _apply_active_artifact_amendment_locked(
    root: Path,
    phase_id: str,
    artifacts: list[str],
    expected_workflow_sha256: str,
    expected_state_sha256: str,
    reason: str,
    *,
    operator: str = "local-operator",
    failure_injector: FailureInjector | None = None,
    review_paths: list[str] | None = None,
    justifications: dict[str, str] | None = None,
    future_artifact_review_paths: list[tuple[str, str, str]] | None = None,
    proposal_id_override: str | None = None,
    proposal_sha256: str | None = None,
    authorization: OperationContext | None = None,
) -> dict[str, Any]:
    """Apply a CAS-protected, artifact-addition-only active plan amendment."""

    recover_plan_amendment(root)
    scope_mode = proposal_id_override is not None
    proposal_id = proposal_id_override or _proposal_identity(
        phase_id, artifacts, _normalized_sha256(expected_workflow_sha256),
        _normalized_sha256(expected_state_sha256), reason.strip(), operator,
    )
    stored_proposal: dict[str, Any] | None = None
    authorization_evidence: dict[str, str] | None = None
    authorization_sha256: str | None = None
    if scope_mode:
        stored_proposal = _validate_active_scope_proposal(root, proposal_id)
        expected_digest = _active_scope_proposal_digest(stored_proposal)
        if proposal_sha256 != expected_digest or stored_proposal.get("proposal_sha256") != expected_digest:
            raise CwError("Proposal SHA-256 does not match the reviewed proposal", ErrorCode.AUTHORIZATION_REQUIRED)
        if authorization is None:
            raise CwError("Explicit human authorization is required", ErrorCode.AUTHORIZATION_REQUIRED)
        grant = validate_authorization(
            authorization.authorization,
            action=ACTIVE_AMENDMENT_AUTHORIZATION,
            resource_id=expected_digest,
        )
        if (
            authorization.requested_capability != ACTIVE_AMENDMENT_AUTHORIZATION
            or authorization.operation_id != proposal_id
            or grant.operation_id != proposal_id
            or authorization.actor != grant.actor
        ):
            raise CwError("Authorization is not bound to this proposal operation", ErrorCode.AUTHORIZATION_REQUIRED)
        authorization_evidence = grant.as_evidence()
        authorization_sha256 = sha256_bytes(json.dumps(
            authorization_evidence, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        ).encode("utf-8"))
    replay = _existing_active_amendment(root, proposal_id)
    if replay is not None:
        return replay
    proposal_operator = (
        str(stored_proposal["operator"])
        if stored_proposal is not None else operator
    )
    prepared = _active_preflight(
        root, phase_id, artifacts, expected_workflow_sha256,
        expected_state_sha256, reason, operator=proposal_operator,
        review_paths=review_paths, justifications=justifications,
        future_artifact_review_paths=future_artifact_review_paths,
        allow_retryable_error=scope_mode,
    )
    if stored_proposal is not None:
        current_proposal = _make_active_scope_proposal(prepared, created_at=stored_proposal["created_at"])
        if current_proposal != stored_proposal:
            raise CwError(
                "Active amendment proposal no longer matches the current workflow, evidence, or files",
                ErrorCode.OPERATION_CONFLICT,
                "Inspect the current status and create a fresh proposal.",
                exit_code=4,
            )
        prepared["proposal_id"] = proposal_id
    backup = backup_metadata(root)
    backup_relative = backup.relative_to(root).as_posix()
    evidence = prepared["evidence"]
    from .revisions import (
        plan_revision_directory,
        supersession_directory,
        supersession_index,
    )

    review_supersessions_existed = supersession_directory(root) is not None
    plan_revisions_existed = plan_revision_directory(root) is not None
    inventory = {
        "schema_version": 1,
        "kind": "plan_artifact_amend_restore_manifest",
        "workflow": {
            "path": ".codex/workflow/phases.yaml",
            "sha256": prepared["expected_workflow_sha256"],
        },
        "state": {"path": ".cw/state.json", "sha256": prepared["expected_state_sha256"]},
        "evidence": evidence,
        "proposal_id": prepared["proposal_id"],
        "directories": [
            {
                "path": ".cw/supersessions",
                "existed": review_supersessions_existed,
            },
            {
                "path": ".cw/plan-revisions",
                "existed": plan_revisions_existed,
            },
        ],
    }
    atomic_json(backup / "plan-amend-restore-manifest.json", inventory)
    # Second CAS and file-identity check occur after backup and immediately
    # before the journal becomes authoritative.
    if (
        workflow_hash(root / ".codex/workflow/phases.yaml") != prepared["expected_workflow_sha256"]
        or _state_hash(root) != prepared["expected_state_sha256"]
    ):
        raise CwError("Workflow or state changed during amendment", ErrorCode.OPERATION_CONFLICT, exit_code=4)
    for value, identity in prepared["artifact_identities"].items():
        if scope_mode:
            observed_hash = _hash_scope_file(root, value, identity)
            if observed_hash != prepared["added_file_sha256"].get(value):
                raise CwError("Amended file changed during amendment", ErrorCode.OPERATION_CONFLICT, exit_code=4)
        else:
            _, observed_identity = _artifact_path(root, value)
            if observed_identity != identity:
                raise CwError("Artifact changed during amendment", ErrorCode.OPERATION_CONFLICT, exit_code=4)
    for pair, expected_state in prepared["future_artifact_review_path_states"].items():
        if _declared_artifact_review_path_state(root, pair[1]) != expected_state:
            raise CwError(
                "A later-phase declared artifact changed during amendment",
                ErrorCode.OPERATION_CONFLICT,
                details=f"{pair[0]}:{pair[1]}",
                exit_code=4,
            )
    supersession_index(root)
    if (supersession_directory(root) is not None) != review_supersessions_existed:
        raise CwError(
            "Review supersession directory changed during the operation",
            ErrorCode.OPERATION_CONFLICT,
            exit_code=4,
        )
    if (plan_revision_directory(root) is not None) != plan_revisions_existed:
        raise CwError(
            "Plan revision directory changed during the operation",
            ErrorCode.OPERATION_CONFLICT,
            exit_code=4,
        )

    from .revisions import (
        create_plan_revision_directory,
        create_supersession_directory,
        load_revision,
        persist_revision,
        plan_revision_directory,
        revision_path,
        revision_payload,
    )

    old_id = prepared["old_plan_revision_id"]
    old_revision = (
        load_revision(root, old_id)
        if revision_path(root, old_id).exists()
        else revision_payload(
            root, _read_document(root / ".codex/workflow/phases.yaml"),
            parent_revision_id=None, actor_id="legacy-migration",
            actor_origin="internal_supervisor",
        )
    )
    new_revision = revision_payload(
        root, prepared["document"], parent_revision_id=old_id,
        actor_id=operator,
        actor_origin=(
            authorization.actor.origin.value
            if scope_mode and authorization is not None
            else "human_cli"
        ),
        authorization_reference=(
            f".cw/plan-amendments/{proposal_id}.json" if scope_mode else None
        ),
    )
    created_at = utc_now()
    result = {
        "amended": True,
        "operation": "ADD_PHASE_REVIEW_SCOPE" if scope_mode else "ADD_PHASE_ARTIFACT",
        "proposal_id": prepared["proposal_id"],
        "phase": phase_id,
        "added_artifacts": prepared["added_artifacts"],
        "added_review_paths": prepared["added_review_paths"],
        **(
            {"future_artifact_review_paths": prepared["future_artifact_review_paths"]}
            if prepared.get("future_artifact_review_paths") else {}
        ),
        "proposal_sha256": proposal_sha256 if scope_mode else None,
        "previous_error_context": prepared["error_context"],
        "removed_artifacts": [],
        "other_changes": [],
        "previous_workflow_sha256": prepared["expected_workflow_sha256"],
        "previous_state_sha256": prepared["expected_state_sha256"],
        "workflow_sha256": prepared["workflow_sha256"],
        "completion_contract_sha256_before": prepared["completion_contract_sha256_before"],
        "completion_contract_sha256_after": prepared["completion_contract_sha256_after"],
        "completion_contract_preserved": True,
        "previous_plan_revision": old_id,
        "new_plan_revision": new_revision["plan_revision_id"],
        "backup": backup_relative,
        "status": WorkflowState.PLAN_PROPOSED.value,
        "approval_required": True,
        "automatic_approval": False,
        "dry_run": False,
        "superseded_evidence": [item["path"] for item in evidence],
    }
    if scope_mode:
        result["authorization_sha256"] = authorization_sha256
    operation_record = {
        "schema_version": 1,
        "kind": "plan_artifact_amendment",
        "proposal_id": prepared["proposal_id"],
        "project": prepared["workflow"].id,
        "phase": phase_id,
        "reason": prepared["reason"],
        "operator": operator,
        "created_at": created_at,
        "result": result,
    }
    if authorization_evidence is not None:
        operation_record["authorization"] = authorization_evidence
    operation_directory = safe_directory(
        root / ".cw/plan-amendments", ".cw/plan-amendments", create=True,
    )
    operation_path = operation_directory / f"{prepared['proposal_id']}.json"
    supersession_payloads: list[tuple[Path, dict[str, Any]]] = []
    directory = safe_directory(
        root / EVIDENCE_SUPERSESSION_DIRECTORY,
        EVIDENCE_SUPERSESSION_DIRECTORY,
        create=True,
    )
    for item in evidence:
        body = {
            "schema_version": 1,
            "kind": "phase_evidence_supersession",
            "project": prepared["workflow"].id,
            "phase": phase_id,
            "previous_plan_revision": old_id,
            "new_plan_revision": new_revision["plan_revision_id"],
            "original_path": item["path"],
            "original_sha256": item["sha256"],
            "backup_path": f"{backup_relative}/{item['path'].removeprefix('.cw/')}",
            "evidence_kind": item["kind"],
            "reason": prepared["reason"],
            "operator": operator,
            "created_at": created_at,
            "proposal_id": prepared["proposal_id"],
            "result": result,
        }
        identifier = "es-" + sha256_bytes(
            json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        ).removeprefix("sha256:")
        body["supersession_id"] = identifier
        path = directory / f"{identifier}.json"
        supersession_payloads.append((path, body))
    created_files = [operation_path.relative_to(root).as_posix()] + [
        path.relative_to(root).as_posix()
        for path in (revision_path(root, old_id), revision_path(root, new_revision["plan_revision_id"]))
        if not path.exists()
    ] + [path.relative_to(root).as_posix() for path, _ in supersession_payloads]
    transaction = {
        "kind": "plan_artifact_amend",
        "created_at": created_at,
        "backup": backup_relative,
        "previous_workflow_sha256": prepared["expected_workflow_sha256"],
        "workflow_sha256": prepared["workflow_sha256"],
        "previous_state_sha256": prepared["expected_state_sha256"],
        "superseded_evidence": [item["path"] for item in evidence],
        "created_files": created_files,
        "created_directories": [
            reference
            for reference, existed in (
                (".cw/supersessions", review_supersessions_existed),
                (".cw/plan-revisions", plan_revisions_existed),
            )
            if not existed
        ],
        "proposal_id": prepared["proposal_id"],
    }
    transaction["transaction_sha256"] = sha256_bytes(json.dumps(
        transaction, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    ).encode("utf-8"))
    transaction_path = root / TRANSACTION
    atomic_json(transaction_path, transaction)

    def step(name: str) -> None:
        if failure_injector is not None:
            failure_injector(name)

    try:
        if not review_supersessions_existed:
            if supersession_directory(root) is not None:
                raise CwError(
                    "Review supersession directory changed during the operation",
                    ErrorCode.OPERATION_CONFLICT,
                )
            create_supersession_directory(root)
            step("supersession_directory_created")
        if not plan_revisions_existed:
            if plan_revision_directory(root) is not None:
                raise CwError(
                    "Plan revision directory changed during the operation",
                    ErrorCode.OPERATION_CONFLICT,
                )
            create_plan_revision_directory(root)
            step("plan_revision_directory_created")
        persist_revision(root, old_revision)
        step("old_revision_persisted")
        persist_revision(root, new_revision)
        step("new_revision_persisted")
        from .utils import atomic_json_new

        atomic_json_new(operation_path, operation_record)
        step("operation_record_persisted")
        for target, payload in supersession_payloads:
            atomic_json_new(target, payload)
        step("supersessions_persisted")
        for item in evidence:
            safe_project_path(root, item["path"], must_exist=True).unlink()
        step("active_evidence_removed")
        write_workflow(root / ".codex/workflow/phases.yaml", prepared["document"])
        step("workflow_activated")
        state = copy.deepcopy(prepared["state"])
        state.update({
            "workflow_version": prepared["proposed_workflow"].version,
            "workflow_sha256": prepared["workflow_sha256"],
            "active_plan_revision": new_revision["plan_revision_id"],
            "active_plan_revision_sha256": new_revision["canonical_workflow_sha256"],
            "superseded_plan_revisions": [
                *[item for item in state.get("superseded_plan_revisions", []) if isinstance(item, str)],
                old_id,
            ],
            "status": WorkflowState.PLAN_PROPOSED.value,
            "attempt": 0,
            "revision_attempt": 0,
            "last_review": None,
            "last_error": None,
            "infrastructure_error": None,
            "pending_rebaseline": None,
        })
        amendment_event = {
            "timestamp": created_at,
            "phase": phase_id,
            "action": "phase_artifacts_amended",
            "proposal_id": prepared["proposal_id"],
            "previous_workflow_sha256": prepared["expected_workflow_sha256"],
            "workflow_sha256": prepared["workflow_sha256"],
            "previous_state_sha256": prepared["expected_state_sha256"],
            "completion_contract_sha256": prepared["completion_contract_sha256_before"],
            "previous_plan_revision": old_id,
            "new_plan_revision": new_revision["plan_revision_id"],
            "added_artifacts": prepared["added_artifacts"],
            "added_review_paths": prepared["added_review_paths"],
            **(
                {"future_artifact_review_paths": prepared["future_artifact_review_paths"]}
                if prepared.get("future_artifact_review_paths") else {}
            ),
            "superseded_evidence": [item["path"] for item in evidence],
            "proposal_sha256": proposal_sha256 if scope_mode else None,
            "authorization_reference": f".cw/plan-amendments/{proposal_id}.json" if scope_mode else None,
            "backup": backup_relative,
            "reason": prepared["reason"],
            "operator": operator,
        }
        if scope_mode:
            amendment_event["authorization_sha256"] = authorization_sha256
        state.setdefault("history", []).append(amendment_event)
        save_state(root, state)
        step("state_activated")
        reloaded_workflow = load_workflow(root)
        reloaded_state = load_state(root)
        validate_state(root, reloaded_state, reloaded_workflow)
        audit_history(root, reloaded_workflow, reloaded_state)
        audit_evidence_supersessions(root, reloaded_workflow, reloaded_state)
        step("audit_completed")
    except BaseException as exc:
        try:
            _restore(root, transaction)
            _remove_transaction(transaction_path)
        except Exception as rollback_exc:
            raise CwError(
                "Plan amendment rollback failed", ErrorCode.PLAN_AMEND_ROLLBACK_FAILED,
                details=str(rollback_exc),
            ) from rollback_exc
        if isinstance(exc, CwError):
            raise
        raise CwError(
            "Plan amendment failed and was rolled back",
            ErrorCode.PLAN_AMEND_INTEGRITY_ERROR,
            details=f"{type(exc).__name__}: {exc}",
        ) from exc
    _remove_transaction(transaction_path)
    return result


def apply_active_artifact_amendment(
    root: Path,
    phase_id: str,
    artifacts: list[str],
    expected_workflow_sha256: str,
    expected_state_sha256: str,
    reason: str,
    *,
    operator: str = "local-operator",
    failure_injector: FailureInjector | None = None,
) -> dict[str, Any]:
    """Acquire the exclusive project lock and apply an active amendment."""

    from .locking import operation_lock

    with operation_lock(root, "plan-amend"):
        return _apply_active_artifact_amendment_locked(
            root, phase_id, artifacts, expected_workflow_sha256,
            expected_state_sha256, reason, operator=operator,
            failure_injector=failure_injector,
        )


def apply_active_review_scope_amendment(
    root: Path,
    proposal_id: str,
    expected_proposal_sha256: str,
    authorization: OperationContext | None,
    *,
    failure_injector: FailureInjector | None = None,
) -> dict[str, Any]:
    """Apply one immutable active-scope proposal after exact human authorization."""
    from .locking import operation_lock

    payload = _validate_active_scope_proposal(root, proposal_id)
    if authorization is None:
        raise CwError("Explicit human authorization is required", ErrorCode.AUTHORIZATION_REQUIRED)
    expected_proposal_sha = _normalized_sha256(expected_proposal_sha256)
    if expected_proposal_sha != payload["proposal_sha256"]:
        raise CwError("Proposal SHA-256 does not match the reviewed proposal", ErrorCode.AUTHORIZATION_REQUIRED)
    actor = authorization.actor
    with operation_lock(root, "plan-amend-apply"):
        recover_plan_amendment(root)
        return _apply_active_artifact_amendment_locked(
            root,
            str(payload["phase"]),
            list(payload["added_artifacts"]),
            str(payload["expected_workflow_sha256"]),
            str(payload["expected_state_sha256"]),
            str(payload["reason"]),
            operator=actor.actor_id,
            failure_injector=failure_injector,
            review_paths=list(payload["added_review_paths"]),
            justifications=dict(payload["justifications"]),
            future_artifact_review_paths=[
                (str(item["phase_id"]), str(item["path"]), str(item["justification"]))
                for item in payload.get("future_artifact_review_paths", [])
            ],
            proposal_id_override=proposal_id,
            proposal_sha256=expected_proposal_sha,
            authorization=authorization,
        )


def verified_evidence_supersession_index(
    root: Path, workflow: Workflow, state: dict[str, Any]
) -> dict[str, dict[str, Any]]:
    """Validate append-only evidence supersessions and index them by source path."""

    operations = root / ".cw/plan-amendments"
    operation_records: dict[str, dict[str, Any]] = {}
    amendment_events: dict[str, list[dict[str, Any]]] = {}
    history = state.get("history", [])
    if not isinstance(history, list):
        raise CwError("Workflow history is invalid for evidence supersession audit", ErrorCode.SUPERSESSION_INVALID)
    for event in history:
        if (
            isinstance(event, dict)
            and event.get("action") == "phase_artifacts_amended"
            and isinstance(event.get("proposal_id"), str)
        ):
            amendment_events.setdefault(event["proposal_id"], []).append(event)
    if operations.exists():
        if operations.is_symlink() or not operations.is_dir():
            raise CwError("Plan amendment history is unsafe", ErrorCode.SUPERSESSION_INVALID)
        for path in sorted(operations.iterdir()):
            if path.is_symlink() or not path.is_file() or not re.fullmatch(r"pa-[0-9a-f]{64}\.json", path.name):
                raise CwError("Unexpected plan amendment history artifact", ErrorCode.SUPERSESSION_INVALID)
            payload = load_json(path)
            if (
                not isinstance(payload, dict)
                or set(payload) not in ({
                    "schema_version", "kind", "proposal_id", "project", "phase",
                    "reason", "operator", "created_at", "result",
                }, {
                    "schema_version", "kind", "proposal_id", "project", "phase",
                    "reason", "operator", "created_at", "result", "authorization",
                })
                or payload.get("schema_version") != 1
                or payload.get("kind") != "plan_artifact_amendment"
                or payload.get("proposal_id") != path.stem
                or payload.get("project") != workflow.id
                or payload.get("phase") not in {phase.id for phase in workflow.phases}
                or not isinstance(payload.get("reason"), str)
                or not payload["reason"].strip()
                or not isinstance(payload.get("operator"), str)
                or not isinstance(payload.get("result"), dict)
                or payload["result"].get("proposal_id") != path.stem
            ):
                raise CwError("Plan amendment history is invalid", ErrorCode.SUPERSESSION_INVALID)
            operation_records[path.stem] = payload
            result = payload["result"]
            if result.get("operation") == "ADD_PHASE_REVIEW_SCOPE":
                proposal = _validate_active_scope_proposal(root, path.stem)
                grant = payload.get("authorization")
                grant_sha256 = (
                    sha256_bytes(json.dumps(
                        grant, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                    ).encode("utf-8"))
                    if isinstance(grant, dict) else None
                )
                if (
                    proposal.get("project") != workflow.id
                    or proposal.get("phase") != payload.get("phase")
                    or proposal.get("reason") != payload.get("reason")
                    or proposal.get("proposal_sha256") != result.get("proposal_sha256")
                    or proposal.get("added_artifacts") != result.get("added_artifacts")
                    or proposal.get("added_review_paths") != result.get("added_review_paths")
                    or proposal.get("future_artifact_review_paths", []) != result.get("future_artifact_review_paths", [])
                    or not isinstance(grant, dict)
                    or grant.get("action") != "plan.active_amendment.apply"
                    or grant.get("resource_id") != result.get("proposal_sha256")
                    or grant.get("operation_id") != path.stem
                    or grant.get("actor_origin") not in {"human_cli", "chatgpt_app", "codex_plugin"}
                    or grant.get("actor_id") != payload.get("operator")
                    or result.get("authorization_sha256") != grant_sha256
                    or not isinstance(grant.get("issued_at"), str)
                    or not isinstance(grant.get("expires_at"), str)
                    or not isinstance(grant.get("authorization_nonce"), str)
                    or re.fullmatch(r"[0-9a-f]{32}", str(grant.get("authorization_nonce"))) is None
                ):
                    raise CwError("Plan amendment authorization receipt is invalid", ErrorCode.SUPERSESSION_INVALID)
            else:
                expected_proposal = _proposal_identity(
                    str(payload["phase"]), list(result.get("added_artifacts", [])),
                    str(result.get("previous_workflow_sha256")),
                    str(result.get("previous_state_sha256")), str(payload["reason"]),
                    str(payload["operator"]),
                )
                if expected_proposal != path.stem:
                    raise CwError("Plan amendment history hash is invalid", ErrorCode.SUPERSESSION_INVALID)
    expected_by_operation: dict[str, set[str]] = {}
    for proposal_id, operation in operation_records.items():
        superseded = operation["result"].get("superseded_evidence")
        if (
            not isinstance(superseded, list)
            or any(not isinstance(reference, str) for reference in superseded)
            or len(superseded) != len(set(superseded))
        ):
            raise CwError("Plan amendment supersession list is invalid", ErrorCode.SUPERSESSION_INVALID)
        expected_by_operation[proposal_id] = set(superseded)
    proposal_directory = root / ACTIVE_AMENDMENT_PROPOSALS
    if proposal_directory.exists():
        if proposal_directory.is_symlink() or not proposal_directory.is_dir():
            raise CwError("Active amendment proposal directory is unsafe", ErrorCode.SUPERSESSION_INVALID)
        for path in sorted(proposal_directory.iterdir()):
            if path.is_symlink() or not path.is_file() or not re.fullmatch(r"pa-[0-9a-f]{64}\.json", path.name):
                raise CwError("Unexpected active amendment proposal artifact", ErrorCode.SUPERSESSION_INVALID)
            proposal = _validate_active_scope_proposal(root, path.stem)
            if proposal.get("project") != workflow.id or proposal.get("phase") not in {phase.id for phase in workflow.phases}:
                raise CwError("Active amendment proposal targets another workflow scope", ErrorCode.SUPERSESSION_INVALID)
    directory = root / EVIDENCE_SUPERSESSION_DIRECTORY
    if not directory.exists():
        if any(expected_by_operation.values()):
            raise CwError("Plan amendment evidence supersession records are missing", ErrorCode.SUPERSESSION_INVALID)
        return {}
    if directory.is_symlink() or not directory.is_dir():
        raise CwError("Evidence supersession directory is unsafe", ErrorCode.SUPERSESSION_INVALID)
    seen: set[str] = set()
    observed_by_operation: dict[str, set[str]] = {}
    historical = set(state.get("superseded_plan_revisions", []))
    verified: dict[str, dict[str, Any]] = {}
    for path in sorted(directory.iterdir()):
        if path.is_symlink() or not path.is_file() or not re.fullmatch(r"es-[0-9a-f]{64}\.json", path.name):
            raise CwError("Unexpected evidence supersession artifact", ErrorCode.SUPERSESSION_INVALID)
        payload = load_json(path)
        required = {
            "schema_version", "kind", "project", "phase", "previous_plan_revision",
            "new_plan_revision", "original_path", "original_sha256", "backup_path",
            "evidence_kind", "reason", "operator", "created_at", "proposal_id",
            "result", "supersession_id",
        }
        original = payload.get("original_path") if isinstance(payload, dict) else None
        if (
            not isinstance(payload, dict)
            or set(payload) != required
            or payload.get("schema_version") != 1
            or payload.get("kind") != "phase_evidence_supersession"
            or payload.get("project") != workflow.id
            or payload.get("phase") not in {phase.id for phase in workflow.phases}
            or payload.get("previous_plan_revision") not in historical
            or payload.get("new_plan_revision") not in historical | {state.get("active_plan_revision")}
            or not isinstance(original, str)
            or original in seen
            or not original.startswith(".cw/")
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", str(payload.get("original_sha256")))
            or not isinstance(payload.get("reason"), str)
            or not payload["reason"].strip()
            or not isinstance(payload.get("operator"), str)
            or not payload["operator"]
            or payload.get("supersession_id") != path.stem
        ):
            raise CwError("Evidence supersession is invalid", ErrorCode.SUPERSESSION_INVALID)
        operation = operation_records.get(str(payload.get("proposal_id")))
        operation_result = operation.get("result") if isinstance(operation, dict) else None
        matching_events = amendment_events.get(str(payload.get("proposal_id")), [])
        amendment_event = matching_events[0] if len(matching_events) == 1 else None
        if (
            not isinstance(operation, dict)
            or operation.get("proposal_id") != payload.get("proposal_id")
            or operation.get("project") != payload.get("project")
            or operation.get("phase") != payload.get("phase")
            or operation.get("reason") != payload.get("reason")
            or operation.get("operator") != payload.get("operator")
            or not isinstance(operation_result, dict)
            or operation_result != payload.get("result")
            or original not in operation_result.get("superseded_evidence", [])
            or operation_result.get("previous_plan_revision") != payload.get("previous_plan_revision")
            or operation_result.get("new_plan_revision") != payload.get("new_plan_revision")
            or not isinstance(amendment_event, dict)
            or amendment_event.get("phase") != operation.get("phase")
            or amendment_event.get("reason") != operation.get("reason")
            or amendment_event.get("operator") != operation.get("operator")
            or amendment_event.get("timestamp") != operation.get("created_at")
            or amendment_event.get("previous_workflow_sha256") != operation_result.get("previous_workflow_sha256")
            or amendment_event.get("workflow_sha256") != operation_result.get("workflow_sha256")
            or amendment_event.get("previous_state_sha256") != operation_result.get("previous_state_sha256")
            or amendment_event.get("previous_plan_revision") != operation_result.get("previous_plan_revision")
            or amendment_event.get("new_plan_revision") != operation_result.get("new_plan_revision")
            or amendment_event.get("added_artifacts") != operation_result.get("added_artifacts")
            or amendment_event.get("added_review_paths") != operation_result.get("added_review_paths")
            or amendment_event.get("future_artifact_review_paths", []) != operation_result.get("future_artifact_review_paths", [])
            or amendment_event.get("superseded_evidence") != operation_result.get("superseded_evidence")
            or amendment_event.get("backup") != operation_result.get("backup")
            or amendment_event.get("proposal_sha256") != operation_result.get("proposal_sha256")
            or amendment_event.get("authorization_sha256") != operation_result.get("authorization_sha256")
            or amendment_event.get("completion_contract_sha256")
            != operation_result.get("completion_contract_sha256_before")
        ):
            raise CwError(
                "Evidence supersession is not bound to its amendment operation",
                ErrorCode.SUPERSESSION_INVALID,
            )
        body = {key: value for key, value in payload.items() if key != "supersession_id"}
        expected_identifier = "es-" + sha256_bytes(
            json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        ).removeprefix("sha256:")
        if expected_identifier != path.stem:
            raise CwError("Evidence supersession hash is invalid", ErrorCode.SUPERSESSION_INVALID)
        if not str(payload.get("backup_path", "")).startswith(".cw/backups/"):
            raise CwError("Evidence supersession backup is invalid", ErrorCode.SUPERSESSION_INVALID)
        backup_path = safe_project_path(root, str(payload.get("backup_path")), must_exist=True)
        if backup_path.is_symlink() or not backup_path.is_file() or sha256_file(backup_path) != payload["original_sha256"]:
            raise CwError("Superseded evidence backup hash is invalid", ErrorCode.SUPERSESSION_INVALID)
        if safe_project_path(root, original).exists():
            raise CwError("Superseded evidence remains active", ErrorCode.SUPERSESSION_INVALID)
        seen.add(original)
        observed_by_operation.setdefault(str(payload.get("proposal_id")), set()).add(original)
        verified[original] = payload
    if any(
        observed_by_operation.get(proposal_id, set()) != expected
        for proposal_id, expected in expected_by_operation.items()
    ):
        raise CwError("Plan amendment evidence supersession records are incomplete", ErrorCode.SUPERSESSION_INVALID)
    return verified


def audit_evidence_supersessions(
    root: Path, workflow: Workflow, state: dict[str, Any]
) -> int:
    """Validate append-only evidence moved out of the active namespace."""
    return len(verified_evidence_supersession_index(root, workflow, state))
