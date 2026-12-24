from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from stat import S_IMODE, S_ISDIR

from cw import __version__
from cw.core.build import controller_command_prefix, controller_hook_command

from .errors import CwError, ErrorCode
from .layout import (
    MUTABLE_DIRECTORIES,
    safe_file,
    validate_project_layout,
    validate_tree,
)
from .project import (
    Project,
    create_identity,
    load_project,
    project_id,
    repository_fingerprint,
    stamp_project_metadata,
)
from .schema import SCHEMA_VERSION, migrate_legacy_document, schema_version
from .severity import normalize_legacy_workflow_severities
from .state import initial_state
from .utils import (
    atomic_json,
    atomic_write,
    atomic_write_bytes,
    load_json,
    sha256_bytes,
    sha256_file,
    utc_now,
)
from .workflow import write_workflow

MUTABLE_DIRS = MUTABLE_DIRECTORIES
BEGIN = "<!-- CW:BEGIN -->"
END = "<!-- CW:END -->"
DEFAULT_CONFIG = """# Project settings override ~/.config/cw/config.toml when uncommented.
# max_review_attempts = 3
# command_timeout = 1200
# review_timeout = 1200
# allow_network = false
# protected_paths = ["docs/security-policy.md"] # Adds to CW's mandatory metadata protections.
# human_gate_categories = ["payments", "cryptography", "destructive-migration", "production"]
"""


def template_root() -> Path:
    return Path(__file__).resolve().parents[1] / "templates"


def managed_codex_assets() -> dict[str, bytes]:
    """Return the exact static and controller-rendered assets owned by this Core build."""
    template = template_root()
    assets = {
        ".codex/prompts/reviewer.md": (template / ".codex/prompts/reviewer.md").read_bytes(),
        ".codex/schemas/phase-review.schema.json": (template / ".codex/schemas/phase-review.schema.json").read_bytes(),
        ".codex/schemas/ready-for-review.schema.json": (template / ".codex/schemas/ready-for-review.schema.json").read_bytes(),
    }
    hooks = load_json(template / ".codex/hooks.json")
    configured = False
    stop_groups = hooks.get("hooks", {}).get("Stop", []) if isinstance(hooks, dict) else []
    if isinstance(stop_groups, list):
        for group in stop_groups:
            if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                continue
            for hook in group["hooks"]:
                if (
                    isinstance(hook, dict)
                    and hook.get("type") == "command"
                    and hook.get("command") == "cw review --hook"
                ):
                    hook["command"] = controller_hook_command()
                    configured = True
    if not configured:
        raise CwError("CW Stop hook template is invalid", ErrorCode.INTEGRITY_ERROR)
    assets[".codex/hooks.json"] = (json.dumps(hooks, indent=2, ensure_ascii=False, sort_keys=False) + "\n").encode("utf-8")
    hook_source_path = template / ".codex/hooks/phase_gate.py"
    script_source = hook_source_path.read_text(encoding="utf-8")
    controller_marker = "CONTROLLER_COMMAND: list[str] = []"
    if script_source.count(controller_marker) != 1:
        raise CwError("CW phase hook template is invalid", ErrorCode.INTEGRITY_ERROR)
    script_source = script_source.replace(
        controller_marker,
        f"CONTROLLER_COMMAND: list[str] = {json.dumps(controller_command_prefix(), ensure_ascii=False)}",
    )
    assets[".codex/hooks/phase_gate.py"] = script_source.encode("utf-8")
    return assets


def _copy_static(root: Path) -> None:
    template = template_root()
    codex = root / ".codex"
    assets = managed_codex_assets()
    for relative, content in assets.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        safe_file(target, relative)
        atomic_write_bytes(target, content)
        source_relative = relative.removeprefix(".codex/")
        source = template / ".codex" / source_relative
        os.chmod(target, S_IMODE(source.stat().st_mode))
    (codex / "workflow").mkdir(parents=True, exist_ok=True)


def _agents(root: Path) -> None:
    path = root / "AGENTS.md"
    safe_file(path, "AGENTS.md")
    section = (template_root() / "AGENTS_SECTION.md").read_text(encoding="utf-8").strip()
    content = path.read_text(encoding="utf-8") if path.exists() else "# Repository Instructions\n"
    if BEGIN in content and END in content:
        before, rest = content.split(BEGIN, 1)
        _, after = rest.split(END, 1)
        content = f"{before.rstrip()}\n\n{BEGIN}\n{section}\n{END}{after}"
    else:
        content = f"{content.rstrip()}\n\n{BEGIN}\n{section}\n{END}\n"
    atomic_write(path, content)


def _empty_plan(project: Project) -> dict:
    return {
        "schema_version": SCHEMA_VERSION,
        "workflow": {"id": project.project_id, "repository": project.project_id, "version": 1, "status": "NOT_CREATED", "goal": None},
        "settings": {"max_review_attempts": 3, "command_timeout_seconds": 1200},
        "reviewer": {"command": "codex", "timeout_seconds": 1200, "sandbox": "read-only"},
        "phases": [],
    }


def _migrate_legacy(root: Path) -> None:
    codex = root / ".codex"
    cw = root / ".cw"
    legacy_state = codex / "workflow" / "state.json"
    if legacy_state.is_file() and not (cw / "state.json").exists():
        data = load_json(legacy_state)
        if isinstance(data, dict):
            data, _ = migrate_legacy_document(data, "Legacy workflow state")
            data.setdefault("created_with_cw_version", data.get("cw_version", __version__))
            data.update({"cw_version": __version__, "history": data.get("history", [])})
            for key in ("last_review", "last_gate"):
                if isinstance(data.get(key), str):
                    data[key] = data[key].replace(".codex/reviews/", ".cw/reviews/").replace(".codex/gates/", ".cw/gates/")
            atomic_json(cw / "state.json", data)
    for name in ("runtime", "reviews", "gates"):
        source = codex / name
        target = cw / name
        if source.is_symlink():
            raise CwError(f"Legacy .codex/{name} cannot be a symlink", ErrorCode.SCHEMA_VALIDATION_ERROR)
        if source.is_dir():
            validate_tree(source, f"Legacy .codex/{name}")
            target.mkdir(parents=True, exist_ok=True)
            for item in source.iterdir():
                destination = target / item.name
                if item.is_file() and not destination.exists():
                    shutil.copy2(item, destination)


def _preflight_identity(root: Path) -> None:
    """Reject foreign metadata before migration or static integration writes."""
    from .workflow import _read_document

    current = project_id(root)
    candidates = (
        (root / ".cw" / "project.json", "project_id", False),
        (root / ".cw" / "state.json", "workflow_id", False),
        (root / ".codex" / "workflow" / "state.json", "workflow_id", False),
    )
    identity_data: dict | None = None
    for path, key, is_workflow in candidates:
        if not path.exists():
            continue
        if path.is_symlink() or not path.is_file():
            raise CwError("Project workflow metadata path is unsafe", ErrorCode.SCHEMA_VALIDATION_ERROR)
        try:
            data = _read_document(path) if is_workflow else load_json(path)
        except CwError:
            continue
        configured = data.get(key) if isinstance(data, dict) else None
        if path.name == "project.json" and isinstance(data, dict):
            identity_data = data
        if configured and configured != current:
            raise CwError(
                "Project workflow mismatch", ErrorCode.WORKFLOW_PROJECT_MISMATCH,
                "Run: cw repair", details=f"Workflow: {configured}\nRepository: {current}",
            )
    saved_fingerprint = identity_data.get("repository_root_fingerprint") if identity_data else None
    if isinstance(saved_fingerprint, str) and saved_fingerprint:
        current_fingerprint = repository_fingerprint(root)
        if saved_fingerprint != current_fingerprint:
            raise CwError(
                "Repository identity changed", ErrorCode.WORKFLOW_PROJECT_MISMATCH,
                "Run: cw repair", details="The workflow fingerprint belongs to another Git repository.",
            )
    plan_path = root / ".codex" / "workflow" / "phases.yaml"
    if plan_path.exists():
        if plan_path.is_symlink() or not plan_path.is_file():
            raise CwError("Workflow plan path is unsafe", ErrorCode.SCHEMA_VALIDATION_ERROR)
        try:
            plan = _read_document(plan_path)
        except CwError:
            return
        metadata = plan.get("workflow")
        if isinstance(metadata, dict):
            configured = metadata.get("repository") or metadata.get("id")
            if configured and configured != current:
                raise CwError(
                    "Project workflow mismatch", ErrorCode.WORKFLOW_PROJECT_MISMATCH,
                    "Run: cw repair", details=f"Workflow: {configured}\nRepository: {current}",
                )


def _schema_documents(root: Path) -> list[tuple[Path, str, bool]]:
    documents = [
        (root / ".cw" / "project.json", "Project identity", False),
        (root / ".cw" / "state.json", "Workflow state", False),
        (root / ".codex" / "workflow" / "phases.yaml", "Workflow plan", True),
    ]
    for directory, kind in (("reviews", "Review"), ("gates", "Approval gate"), ("runtime", "Runtime manifest")):
        parent = root / ".cw" / directory
        if parent.is_dir() and not parent.is_symlink():
            documents.extend((path, kind, False) for path in sorted(parent.glob("*.json")))
    return documents


def _migrate_metadata_schemas(root: Path, *, create_backup: bool) -> Path | None:
    """Normalize recognized prototype documents before strict current loading."""
    from .workflow import _read_document, workflow_from_document

    staged: list[tuple[Path, dict, bool]] = []
    workflow_documents: list[dict] = []
    for path, kind, is_workflow in _schema_documents(root):
        if not path.exists():
            continue
        if path.is_symlink() or not path.is_file():
            raise CwError(f"{kind} path is unsafe", ErrorCode.SCHEMA_VALIDATION_ERROR)
        try:
            data = _read_document(path) if is_workflow else load_json(path)
        except CwError:
            # Repair has dedicated recovery for corrupt core documents. Historical
            # records remain untouched so doctor can report their corruption.
            continue
        migrated, changed = migrate_legacy_document(data, kind)
        if is_workflow:
            migrated, severity_changed = normalize_legacy_workflow_severities(migrated)
            changed = changed or severity_changed
            workflow_documents.append(migrated)
        if changed:
            staged.append((path, migrated, is_workflow))
    backup = backup_metadata(root) if create_backup and staged else None
    # Validate the complete canonical workflow only after backup creation and
    # before any staged document is persisted.
    for document in workflow_documents:
        workflow_from_document(root, document)
    for path, data, is_workflow in staged:
        if is_workflow:
            write_workflow(path, data)
        else:
            atomic_json(path, data)
    return backup


def _metadata_matches_repository(root: Path, current_id: str, current_fingerprint: str) -> bool:
    """Distinguish a same-Git-repository rename from copied foreign metadata."""
    from .workflow import _read_document

    identity_path = root / ".cw" / "project.json"
    identity: dict = {}
    if identity_path.is_file():
        try:
            loaded = load_json(identity_path)
            identity = loaded if isinstance(loaded, dict) else {}
        except CwError:
            identity = {}
    saved_fingerprint = identity.get("repository_root_fingerprint")
    if isinstance(saved_fingerprint, str) and saved_fingerprint:
        return saved_fingerprint == current_fingerprint

    configured: list[str] = []
    if isinstance(identity.get("project_id"), str):
        configured.append(identity["project_id"])
    state_path = root / ".cw" / "state.json"
    if state_path.is_file():
        try:
            state = load_json(state_path)
            if isinstance(state, dict) and isinstance(state.get("workflow_id"), str):
                configured.append(state["workflow_id"])
        except CwError:
            pass
    plan_path = root / ".codex" / "workflow" / "phases.yaml"
    if plan_path.is_file():
        try:
            plan = _read_document(plan_path)
            workflow = plan.get("workflow")
            if isinstance(workflow, dict):
                configured.extend(
                    value for value in (workflow.get("id"), workflow.get("repository"))
                    if isinstance(value, str) and value
                )
        except CwError:
            pass
    return all(value == current_id for value in configured)


def _clear_directory(path: Path, label: str) -> None:
    validate_tree(path, label)
    for entry in path.iterdir():
        if entry.is_dir():
            shutil.rmtree(entry)
        else:
            entry.unlink()


def _reset_foreign_metadata(root: Path, project: Project) -> None:
    for name in ("runtime", "reviews", "gates", "logs"):
        _clear_directory(root / ".cw" / name, f".cw/{name}")
    for name in ("runtime", "reviews", "gates"):
        legacy = root / ".codex" / name
        if legacy.exists():
            validate_tree(legacy, f"Legacy .codex/{name}")
            shutil.rmtree(legacy)
    legacy_state = root / ".codex" / "workflow" / "state.json"
    if legacy_state.exists():
        safe_file(legacy_state, ".codex/workflow/state.json")
        legacy_state.unlink()
    write_workflow(root / ".codex" / "workflow" / "phases.yaml", _empty_plan(project))
    atomic_json(root / ".cw" / "state.json", initial_state(project.project_id))
    atomic_write(root / ".cw" / "config.toml", DEFAULT_CONFIG)


def _rebind_same_repository_metadata(root: Path, project_id_value: str) -> None:
    paths = [
        *sorted((root / ".cw/reviews").glob("*.json")),
        *sorted((root / ".cw/gates").glob("*.json")),
        *sorted((root / ".cw/completion").glob("**/*.json")),
        root / ".cw/runtime/implementer-session.json",
    ]
    for path in paths:
        if not path.exists():
            continue
        safe_file(path, path.relative_to(root).as_posix())
        data = load_json(path)
        if not isinstance(data, dict):
            raise CwError(f"Cannot rebind invalid metadata: {path.name}", ErrorCode.SCHEMA_VALIDATION_ERROR)
        workflow_key = "workflow" if "workflow" in data else "workflow_id" if "workflow_id" in data else None
        if workflow_key is not None:
            if not isinstance(data[workflow_key], str) or not data[workflow_key]:
                raise CwError(f"Cannot rebind invalid metadata: {path.name}", ErrorCode.SCHEMA_VALIDATION_ERROR)
            if data[workflow_key] != project_id_value:
                data[workflow_key] = project_id_value
                atomic_json(path, data)


def initialize(root: Path) -> tuple[Project, bool]:
    validate_project_layout(root, create=True)
    cw = root / ".cw"
    cw.mkdir(parents=True, exist_ok=True)
    for name in MUTABLE_DIRS:
        (cw / name).mkdir(parents=True, exist_ok=True)
    _preflight_identity(root)
    _migrate_legacy(root)
    _migrate_metadata_schemas(root, create_backup=True)
    identity = cw / "project.json"
    if identity.exists():
        project = load_project(root)
        created = False
    else:
        # Refuse to bless obviously foreign legacy metadata.
        state_path = cw / "state.json"
        if state_path.exists():
            configured = load_json(state_path).get("workflow_id")
            if configured and configured != project_id(root):
                raise CwError("Project workflow mismatch", ErrorCode.WORKFLOW_PROJECT_MISMATCH, "Run: cw repair", details=f"Workflow: {configured}\nRepository: {project_id(root)}")
        project = create_identity(root)
        created = True
    _copy_static(root)
    _agents(root)
    plan = root / ".codex" / "workflow" / "phases.yaml"
    if not plan.exists():
        write_workflow(plan, _empty_plan(project))
    from .workflow import load_workflow, workflow_hash
    workflow = load_workflow(root)
    if workflow.id != project.project_id or workflow.repository != project.project_id:
        raise CwError("Project workflow mismatch", ErrorCode.WORKFLOW_PROJECT_MISMATCH, "Run: cw repair", details=f"Workflow: {workflow.repository or workflow.id}\nRepository: {project.project_id}")
    state = cw / "state.json"
    if not state.exists():
        atomic_json(state, initial_state(project.project_id))
    else:
        data = load_json(state)
        if not isinstance(data, dict):
            raise CwError("Workflow state is invalid", ErrorCode.INVALID_STATE, "Run: cw repair")
        schema_version(data, "Workflow state")
        data.setdefault("created_with_cw_version", data.get("cw_version", __version__))
        data["cw_version"] = __version__
        data.setdefault("attempt", 0)
        data.setdefault("last_review", None)
        data.setdefault("last_gate", None)
        data.setdefault("last_error", None)
        data.setdefault("infrastructure_error", None)
        data.setdefault("pending_goal", None)
        data.setdefault("completion_cycle", 0)
        data.setdefault("last_completion_review", None)
        data.setdefault("last_completion_gate", None)
        data.setdefault("extension_proposal", None)
        data.setdefault("history", [])
        data.setdefault("updated_at", utc_now())
        if data.get("workflow_id") != project.project_id:
            raise CwError("Project workflow mismatch", ErrorCode.WORKFLOW_PROJECT_MISMATCH, "Run: cw repair")
        if not workflow.phases and data.get("status") == "UNINITIALIZED":
            data["status"] = "INITIALIZED"
        if workflow.phases and data.get("current_phase") in {phase.id for phase in workflow.phases}:
            data["workflow_version"] = workflow.version
            data["workflow_sha256"] = workflow_hash(plan)
        atomic_json(state, data)
    config = cw / "config.toml"
    if not config.exists():
        atomic_write(config, DEFAULT_CONFIG)
    return project, created


def backup_metadata(root: Path, *, _destination_parent_fd: int | None = None) -> Path:
    validate_project_layout(root)
    relatives = (
        "project.json", "state.json", "config.toml", "runtime", "reviews", "gates",
        "completion", "validation", "plan-revisions", "plan-proposals", "plan-approvals",
        "supersessions", "evidence-supersessions", "plan-amendments", "adoption-proposals", "adoptions",
        "session-disposition-proposals", "session-dispositions", "repair-receipts",
        "protected-metadata-proposals", "protected-metadata-reconciliations",
        "rebaseline-recoveries", "retry-reconciliations", "logs", "locks",
    )
    for relative in relatives:
        source = root / ".cw" / relative
        if source.is_dir():
            validate_tree(source, f".cw/{relative}")
    legacy_paths = [root / ".codex" / "workflow" / "state.json"]
    legacy_paths.extend(root / ".codex" / name for name in ("runtime", "reviews", "gates"))
    for source in legacy_paths:
        if source.is_symlink():
            raise CwError(f"Legacy metadata cannot be a symlink: {source.name}", ErrorCode.SCHEMA_VALIDATION_ERROR)
        if source.is_dir():
            validate_tree(source, f"Legacy {source.relative_to(root).as_posix()}")
    protected_codex_files = (
        ".codex/hooks.json",
        ".codex/hooks/phase_gate.py",
        ".codex/prompts/reviewer.md",
        ".codex/schemas/phase-review.schema.json",
        ".codex/schemas/ready-for-review.schema.json",
        ".codex/workflow/phases.yaml",
    )
    for relative in protected_codex_files:
        path = root / relative
        if path.exists() or path.is_symlink():
            safe_file(path, relative)
    destination_parent = root / ".cw" / "backups"
    if _destination_parent_fd is not None:
        try:
            pinned = os.fstat(_destination_parent_fd)
        except OSError as exc:
            raise CwError("Metadata backup destination descriptor is unavailable", ErrorCode.INTEGRITY_ERROR) from exc
        if not S_ISDIR(pinned.st_mode):
            raise CwError("Metadata backup destination descriptor is not a directory", ErrorCode.INTEGRITY_ERROR)
        destination_parent = _directory_descriptor_path(_destination_parent_fd, pinned)
    stamp = utc_now().replace("-", "").replace(":", "")
    destination_descriptor: int | None = None
    destination_name: str | None = None
    if _destination_parent_fd is None:
        destination = destination_parent / stamp
        counter = 0
        while destination.exists() or destination.is_symlink():
            counter += 1
            destination = destination.with_name(f"{stamp}-{counter:02d}")
        destination.mkdir(parents=True)
    else:
        directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        counter = 0
        while True:
            destination_name = stamp if counter == 0 else f"{stamp}-{counter:02d}"
            try:
                os.mkdir(destination_name, 0o700, dir_fd=_destination_parent_fd)
                os.fsync(_destination_parent_fd)
                break
            except FileExistsError:
                counter += 1
                if counter > 9999:
                    raise CwError("Metadata backup destination could not be allocated safely", ErrorCode.OPERATION_CONFLICT)
        destination_descriptor = os.open(
            destination_name, directory_flags, dir_fd=_destination_parent_fd,
        )
        opened_destination = os.fstat(destination_descriptor)
        destination_entry = os.stat(destination_name, dir_fd=_destination_parent_fd, follow_symlinks=False)
        if (
            not S_ISDIR(opened_destination.st_mode)
            or not S_ISDIR(destination_entry.st_mode)
            or (destination_entry.st_dev, destination_entry.st_ino)
            != (opened_destination.st_dev, opened_destination.st_ino)
        ):
            os.close(destination_descriptor)
            raise CwError("Metadata backup destination changed during creation", ErrorCode.INTEGRITY_ERROR)
        destination = _directory_descriptor_path(destination_descriptor, opened_destination)
    try:
        for relative in relatives:
            source = root / ".cw" / relative
            target = destination / relative
            if source.is_dir():
                shutil.copytree(source, target)
            elif source.is_file():
                shutil.copy2(source, target)
        plan = root / ".codex" / "workflow" / "phases.yaml"
        if plan.is_file():
            shutil.copy2(plan, destination / "phases.yaml")
        legacy_destination = destination / "legacy-codex"
        for source in legacy_paths:
            if source.is_dir():
                legacy_destination.mkdir(exist_ok=True)
                shutil.copytree(source, legacy_destination / source.name)
            elif source.is_file():
                legacy_destination.mkdir(exist_ok=True)
                shutil.copy2(source, legacy_destination / "state.json")
        for relative in protected_codex_files:
            source = root / relative
            if source.is_file():
                destination_path = destination / "protected-codex" / relative.removeprefix(".codex/")
                destination_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, destination_path)
        if _destination_parent_fd is not None and destination_descriptor is not None and destination_name is not None:
            current_entry = os.stat(destination_name, dir_fd=_destination_parent_fd, follow_symlinks=False)
            opened_destination = os.fstat(destination_descriptor)
            if (
                not S_ISDIR(current_entry.st_mode)
                or (current_entry.st_dev, current_entry.st_ino)
                != (opened_destination.st_dev, opened_destination.st_ino)
            ):
                raise CwError("Metadata backup destination changed during copy", ErrorCode.OPERATION_CONFLICT)
            return destination_parent / destination_name
        return destination
    finally:
        if destination_descriptor is not None:
            os.close(destination_descriptor)


def _directory_descriptor_path(descriptor: int, expected: os.stat_result | None = None) -> Path:
    try:
        pinned = os.fstat(descriptor)
    except OSError as exc:
        raise CwError("Metadata backup directory descriptor is unavailable", ErrorCode.INTEGRITY_ERROR) from exc
    if not S_ISDIR(pinned.st_mode) or (
        expected is not None and (pinned.st_dev, pinned.st_ino) != (expected.st_dev, expected.st_ino)
    ):
        raise CwError("Metadata backup directory descriptor is not stable", ErrorCode.INTEGRITY_ERROR)
    path = next(
        (
            candidate for prefix in ("/dev/fd", "/proc/self/fd")
            if (candidate := Path(prefix) / str(descriptor)).is_dir()
            and (metadata := candidate.stat()).st_dev == pinned.st_dev
            and metadata.st_ino == pinned.st_ino
        ),
        None,
    )
    if path is None:
        raise CwError("Metadata backup directory cannot be addressed through its pinned descriptor", ErrorCode.INTEGRITY_ERROR)
    return path


LEGACY_COMPLETION_MIGRATION = "legacy-completion-evidence-v1"
CURRENT_COMPLETION_ENTRIES = {
    "reviews", "proposals", "authorizations", "completion.satisfied.json",
}
LEGACY_COMPLETION_ENTRIES = {"logs", "evidence_manifest.json"}


def _tree_digest(path: Path, label: str) -> str:
    validate_tree(path, label)
    entries: list[tuple[str, str | None]] = []
    for entry in sorted(path.rglob("*")):
        relative = entry.relative_to(path).as_posix()
        entries.append((f"{relative}/", None) if entry.is_dir() else (relative, sha256_file(entry)))
    encoded = json.dumps(entries, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return sha256_bytes(encoded)


def _migrate_legacy_completion_evidence(root: Path, backup: Path) -> list[dict[str, object]]:
    """Archive recognized non-authoritative completion artifacts in the repair backup."""
    completion = root / ".cw" / "completion"
    present = {entry.name for entry in completion.iterdir()} if completion.is_dir() else set()
    legacy = present & LEGACY_COMPLETION_ENTRIES
    if not legacy:
        return []
    unknown = present - CURRENT_COMPLETION_ENTRIES - LEGACY_COMPLETION_ENTRIES
    if unknown:
        raise CwError("Unexpected completion evidence entry", ErrorCode.SCHEMA_VALIDATION_ERROR)

    records: list[dict[str, object]] = []
    logs = completion / "logs"
    if "logs" in legacy:
        digest = _tree_digest(logs, ".cw/completion/logs")
        archived = backup / "completion" / "logs"
        if not archived.is_dir() or archived.is_symlink():
            raise CwError("Legacy completion logs backup is invalid", ErrorCode.SCHEMA_VALIDATION_ERROR)
        if _tree_digest(archived, "Legacy completion logs backup") != digest:
            raise CwError("Legacy completion logs backup hash mismatch", ErrorCode.SCHEMA_VALIDATION_ERROR)
        records.append({
            "migration": LEGACY_COMPLETION_MIGRATION,
            "source": ".cw/completion/logs",
            "classification": "archived_legacy_non_authoritative",
            "preserved_at": (archived.relative_to(root)).as_posix(),
            "sha256": digest,
        })

    manifest = completion / "evidence_manifest.json"
    if "evidence_manifest.json" in legacy:
        safe_file(manifest, ".cw/completion/evidence_manifest.json", required=True)
        payload = load_json(manifest)
        if not isinstance(payload, dict) or not payload:
            raise CwError("Legacy completion evidence manifest is invalid", ErrorCode.SCHEMA_VALIDATION_ERROR)
        digest = sha256_file(manifest)
        archived = backup / "completion" / "evidence_manifest.json"
        safe_file(archived, "Legacy completion evidence manifest backup", required=True)
        if sha256_file(archived) != digest:
            raise CwError("Legacy completion evidence manifest backup hash mismatch", ErrorCode.SCHEMA_VALIDATION_ERROR)
        records.append({
            "migration": LEGACY_COMPLETION_MIGRATION,
            "source": ".cw/completion/evidence_manifest.json",
            "classification": "archived_legacy_non_authoritative",
            "preserved_at": (archived.relative_to(root)).as_posix(),
            "sha256": digest,
        })

    if logs.exists():
        shutil.rmtree(logs)
    if manifest.exists():
        manifest.unlink()
    return records


def _assert_repair_has_no_live_execution(root: Path) -> None:
    """Keep repair from detaching an implementer or managed child process."""
    from .platform import process_is_alive
    from .session import session_path

    session_file = session_path(root)
    if session_file.is_symlink() or (session_file.exists() and not session_file.is_file()):
        raise CwError(
            "Cannot safely determine whether the implementer session is active",
            ErrorCode.INVALID_STATE,
            "Preserve the project and inspect the session metadata before repair.",
        )
    if session_file.is_file():
        session = load_json(session_file)
        owner = session.get("owner_pid") if isinstance(session, dict) else None
        if isinstance(owner, int) and not isinstance(owner, bool) and owner > 0 and process_is_alive(owner):
            raise CwError(
                "Cannot repair while an implementer session is active",
                ErrorCode.LOCKED,
                "Wait for the implementation process to finish, then run: cw status",
            )

    from cw.execution.processes import ProcessInspector
    from cw.execution.runs import load_active_run

    active_run = load_active_run(root)
    if active_run is None:
        return
    inspector = ProcessInspector()
    if any(
        inspector.inspect(active_run.get(key)).alive
        for key in ("supervisor_pid", "process_pid")
    ):
        raise CwError(
            "Cannot repair while a managed execution is active",
            ErrorCode.LOCKED,
            "Wait for the managed run to finish, then run: cw status",
        )


def repair(root: Path, *, report: dict | None = None) -> Path:
    validate_project_layout(root, create=True)
    _assert_repair_has_no_live_execution(root)
    (root / ".cw" / "backups").mkdir(parents=True, exist_ok=True)
    backup = backup_metadata(root)
    if report is not None:
        report.update({"backup": backup, "gates_verified": [], "history_reconstructed": 0})
    current_id = project_id(root)
    current_fingerprint = repository_fingerprint(root)
    same_repository = _metadata_matches_repository(root, current_id, current_fingerprint)
    # Current-format projects validate their complete gate chain before any
    # metadata rewrite. Recognized legacy plans are validated immediately after
    # the raw migration layer makes them loadable.
    if same_repository:
        try:
            from .workflow import load_workflow

            preflight_workflow = load_workflow(root)
        except CwError:
            # Repair must still be able to reach recognized schema/severity
            # migrations. The canonical post-migration validation below is
            # mandatory and is never suppressed.
            preflight_workflow = None
        if preflight_workflow is not None:
            from .progress import valid_gate_ids

            preflight_verified = valid_gate_ids(root, preflight_workflow)
            if report is not None:
                report["gates_verified"] = preflight_verified
    legacy_completion_evidence = (
        _migrate_legacy_completion_evidence(root, backup) if same_repository else []
    )
    if report is not None:
        report["legacy_completion_evidence"] = legacy_completion_evidence
    _migrate_metadata_schemas(root, create_backup=False)
    state_before = load_json(root / ".cw" / "state.json") if (root / ".cw" / "state.json").is_file() else None
    if report is not None and isinstance(state_before, dict):
        report["state_before"] = dict(state_before)
        report["stale_error_archived"] = state_before.get("last_error") is not None
    identity_path = root / ".cw" / "project.json"
    prior_initialized = utc_now()
    if same_repository and identity_path.is_file():
        try:
            data = load_json(identity_path)
            if isinstance(data, dict):
                prior_initialized = data.get("initialized_at", prior_initialized)
        except CwError:
            pass
    project = create_identity(root)
    data = load_json(identity_path)
    data["initialized_at"] = prior_initialized
    if same_repository and identity_path.is_file():
        original = load_json(backup / "project.json") if (backup / "project.json").is_file() else None
        if isinstance(original, dict):
            data["created_with_cw_version"] = original.get("created_with_cw_version") or original.get("cw_version")
    atomic_json(identity_path, stamp_project_metadata(data))
    _copy_static(root)
    _agents(root)
    for name in MUTABLE_DIRS:
        (root / ".cw" / name).mkdir(parents=True, exist_ok=True)
    if not same_repository:
        _reset_foreign_metadata(root, project)
        return backup
    _rebind_same_repository_metadata(root, current_id)
    # Repair identity in a same-repository plan/state without discarding phase history.
    plan_path = root / ".codex" / "workflow" / "phases.yaml"
    if plan_path.is_file():
        try:
            from .workflow import _read_document
            plan = _read_document(plan_path)
            plan.setdefault("workflow", {}).update({"id": current_id, "repository": current_id})
            write_workflow(plan_path, plan)
        except CwError:
            write_workflow(plan_path, _empty_plan(project))
    state_path = root / ".cw" / "state.json"
    if state_path.is_file():
        try:
            state = load_json(state_path)
            if not isinstance(state, dict):
                raise CwError("Workflow state is invalid", ErrorCode.INVALID_STATE)
            state.update({
                "schema_version": SCHEMA_VERSION, "workflow_id": current_id,
                "pending_goal": state.get("pending_goal"), "history": state.get("history", []),
            })
            state.setdefault("created_with_cw_version", state.get("cw_version", __version__))
            state["cw_version"] = __version__
            state.setdefault("infrastructure_error", None)
            state.setdefault("completion_cycle", 0)
            state.setdefault("last_completion_review", None)
            state.setdefault("last_completion_gate", None)
            state.setdefault("extension_proposal", None)
            atomic_json(state_path, state)
        except (CwError, AttributeError, TypeError):
            atomic_json(state_path, initial_state(current_id))
    else:
        atomic_json(state_path, initial_state(current_id))
    from .workflow import load_workflow, workflow_hash
    workflow = load_workflow(root)
    state = load_json(state_path)
    from .completion import recover_approved_extension

    recovered_extension = recover_approved_extension(root, workflow, state)
    if recovered_extension:
        atomic_json(state_path, state)
        workflow = load_workflow(root)
    from .progress import (
        derive_effective_workflow_state,
        normalize_legacy_progress,
        valid_gate_ids,
    )
    verified = valid_gate_ids(root, workflow)
    history_before = len(state.get("history", [])) if isinstance(state.get("history"), list) else 0
    workflow, progress_changed = normalize_legacy_progress(root, workflow, state)
    if report is not None:
        report["gates_verified"] = verified
        report["approved_count"] = len(verified)
        report["phase_count"] = len(workflow.phases)
        report["history_reconstructed"] = max(0, len(state.get("history", [])) - history_before)
        report["state_reconciled"] = progress_changed
        report["extension_recovered"] = recovered_extension
    if not workflow.phases and state.get("status") == "UNINITIALIZED":
        state["status"] = "INITIALIZED"
    phase_ids = {phase.id for phase in workflow.phases}
    all_phases_approved = bool(workflow.phases) and len(verified) == len(workflow.phases)
    if workflow.phases:
        if all_phases_approved:
            # Completion is canonical, not a missing-position fallback. A null
            # current phase is required and must never restart at phase one.
            expected_terminal = (
                "COMPLETED"
                if workflow.completion_target is None
                else derive_effective_workflow_state(root, workflow, state).status.value
            )
            if state.get("status") != expected_terminal or state.get("current_phase") is not None:
                raise CwError(
                    "Planned workflow reconciliation did not converge",
                    ErrorCode.INVALID_STATE,
                )
            state["workflow_version"] = workflow.version
            state["workflow_sha256"] = workflow_hash(plan_path)
        elif state.get("current_phase") in phase_ids:
            state["workflow_version"] = workflow.version
            state["workflow_sha256"] = workflow_hash(plan_path)
        else:
            state = initial_state(current_id)
            state.update({
                "workflow_version": workflow.version,
                "workflow_sha256": workflow_hash(plan_path),
                "current_phase": workflow.phases[0].id,
                "status": "PLAN_PROPOSED" if workflow.status == "PROPOSED" else "READY",
            })
    from .recovery import (
        migrate_legacy_reviewer_error,
        readiness_is_valid,
        recover_orphan_revision_readiness,
    )
    migrated_error = migrate_legacy_reviewer_error(root, workflow, state)
    recovered_revision = recover_orphan_revision_readiness(root, workflow, state)
    if progress_changed:
        state["updated_at"] = utc_now()
    atomic_json(state_path, state)
    from .session import load_session, process_is_alive, readiness_path, session_path
    phase_id = state.get("current_phase")
    valid_readiness = False
    stale_session_removed = False
    if phase_id in {phase.id for phase in workflow.phases}:
        valid_readiness = readiness_is_valid(root, workflow, workflow.phase(str(phase_id)))
    if session_path(root).exists() and phase_id in {phase.id for phase in workflow.phases}:
        try:
            session = load_session(root, workflow, workflow.phase(str(phase_id)))
            owner = session.get("owner_pid") if session else None
            if not readiness_path(root).exists() and (not isinstance(owner, int) or not process_is_alive(owner)):
                session_path(root).unlink(missing_ok=True)
                stale_session_removed = True
            elif readiness_path(root).exists() and not valid_readiness:
                session_path(root).unlink(missing_ok=True)
                readiness_path(root).unlink(missing_ok=True)
                stale_session_removed = True
        except CwError:
            session_path(root).unlink(missing_ok=True)
            readiness_path(root).unlink(missing_ok=True)
            stale_session_removed = True
    elif session_path(root).exists():
        session_path(root).unlink(missing_ok=True)
        readiness_path(root).unlink(missing_ok=True)
    elif readiness_path(root).exists():
        readiness_path(root).unlink(missing_ok=True)
    from cw.execution.processes import ProcessInspector
    from cw.execution.runs import archive_interrupted_run, load_active_run

    active_run = load_active_run(root)
    if active_run is not None:
        inspector = ProcessInspector()
        supervisor_alive = inspector.inspect(active_run.get("supervisor_pid")).alive
        child_alive = inspector.inspect(active_run.get("process_pid")).alive
        if not supervisor_alive and not child_alive:
            archive_interrupted_run(root, active_run)
    if migrated_error is not None and state.get("status") == "COMPLETED":
        state["last_error"] = None
        state["infrastructure_error"] = None
        atomic_json(state_path, state)
    elif migrated_error is not None:
        state["last_error"] = None
        state["status"] = "READY_FOR_REVIEW" if valid_readiness else "ERROR"
        atomic_json(state_path, state)
    elif recovered_revision:
        state["status"] = "READY_FOR_REVIEW"
        atomic_json(state_path, state)
    elif state.get("status") == "IN_PROGRESS" and stale_session_removed and not valid_readiness:
        from .diagnostics import state_error
        from .recovery import mark_infrastructure_error

        failure = CwError(
            "Implementation ended without valid readiness; existing work was preserved",
            ErrorCode.IMPLEMENTER_PROCESS_ERROR,
            "Run: cw retry",
        )
        state["last_error"] = state_error(failure)
        metadata = mark_infrastructure_error(
            state, failure, operation="implementation", phase=str(phase_id),
        )
        state.setdefault("history", []).append({
            "timestamp": metadata["occurred_at"],
            "phase": phase_id,
            "action": "infrastructure_error",
            "operation": "implementation",
            "error_code": metadata["error_code"],
        })
        state["status"] = "ERROR"
        atomic_json(state_path, state)
    if report is not None:
        from .integrity import snapshot_protected_paths

        refreshed_workflow = load_workflow(root)
        if legacy_completion_evidence:
            from .audit import audit_history

            audit_history(root, refreshed_workflow, load_json(state_path))
            report["legacy_completion_evidence_validated"] = True
        report["integrity_baseline"] = snapshot_protected_paths(
            root, refreshed_workflow.protected_paths,
        )
        report["state_after"] = load_json(state_path)
    return backup
