from __future__ import annotations

import json
import os
import shlex
import time
import uuid
from pathlib import Path
from typing import Any

from cw import __version__
from cw.core.diagnostics import redact
from cw.core.errors import CwError, ErrorCode
from cw.core.utils import atomic_json, atomic_json_new, load_json, sha256_file, utc_now

from .events import ExecutionEvent, ExecutionEventType, ExecutionState, StartupProfile

ACTIVE_RUN_FILE = ".cw/runtime/active-run.json"
RUN_LOG_DIRECTORY = ".cw/logs/runs"
RUN_SCHEMA_VERSION = 1


def new_run_id() -> str:
    return f"run_{uuid.uuid4().hex}"


def active_run_path(root: Path) -> Path:
    return root / ACTIVE_RUN_FILE


def run_log_directory(root: Path) -> Path:
    return root / RUN_LOG_DIRECTORY


def load_active_run(root: Path) -> dict[str, Any] | None:
    path = active_run_path(root)
    if not path.exists():
        return None
    if path.is_symlink() or not path.is_file():
        raise CwError("Managed run metadata is unsafe", ErrorCode.INVALID_STATE, "Run: cw repair")
    data = load_json(path)
    if not isinstance(data, dict) or data.get("schema_version") != RUN_SCHEMA_VERSION:
        raise CwError("Managed run metadata is invalid", ErrorCode.INVALID_STATE, "Run: cw repair")
    run_id = data.get("run_id")
    if not isinstance(run_id, str) or not run_id.startswith("run_") or len(run_id) != 36:
        raise CwError("Managed run identifier is invalid", ErrorCode.INVALID_STATE, "Run: cw repair")
    return data


class RunRecorder:
    """Persist a compact run identity and a redacted, versioned event stream."""

    def __init__(
        self,
        root: Path,
        *,
        run_id: str,
        phase_id: str,
        role: str,
        session_id: str | None = None,
        retry_id: str | None = None,
        project_changes_before: dict[str, str] | None = None,
        track_project_changes: bool = False,
    ) -> None:
        self.root = root
        self.run_id = run_id
        self.phase_id = phase_id
        self.role = role
        self._activity_started: dict[str, float] = {}
        self._activity_durations: dict[str, list[int]] = {}
        self._usage_events: list[dict[str, Any]] = []
        self.path = active_run_path(root)
        self.events_path = run_log_directory(root) / f"{run_id}.jsonl"
        self.payload: dict[str, Any] = {
            "schema_version": RUN_SCHEMA_VERSION,
            "run_id": run_id,
            "cw_version": __version__,
            "role": role,
            "phase": phase_id,
            "session_id": session_id,
            "retry_id": retry_id,
            "supervisor_pid": os.getpid(),
            "process_pid": None,
            "status": ExecutionState.STARTING.value,
            "started_at": utc_now(),
            "last_event_at": None,
            "finished_at": None,
            "profile": {},
            "usage": {
                "status": "unavailable",
                "provider": "codex",
                "counter_scope": "provider_reported",
                "values": {},
                "events": [],
                "aggregation": "not_summed",
            },
            "activity_durations_ms": {},
            "last_activity": "Starting Codex session",
        }
        if track_project_changes:
            observation: dict[str, Any] = {"status": "unavailable"}
            if project_changes_before is not None:
                baseline_path = run_log_directory(root) / f"{run_id}.changes.json"
                atomic_json_new(baseline_path, {
                    "schema_version": 1,
                    "run_id": run_id,
                    "snapshot": project_changes_before,
                })
                observation = {
                    "status": "tracking",
                    "baseline_reference": baseline_path.relative_to(root).as_posix(),
                    "baseline_sha256": sha256_file(baseline_path),
                }
            self.payload["project_change_observation"] = observation
        self.events_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_json(self.path, self.payload)

    def record(self, event: ExecutionEvent, state: ExecutionState) -> None:
        record = {
            "schema_version": RUN_SCHEMA_VERSION,
            "run_id": self.run_id,
            "phase": self.phase_id,
            **event.to_dict(),
            "state": state.value,
        }
        # Command/path summaries have already been constrained by the parser;
        # redact again at the persistence boundary as defence in depth.
        serialized = redact(json.dumps(record, ensure_ascii=False, sort_keys=True)) or "{}"
        self._append(serialized)
        self._record_activity_duration(event)
        self.payload["status"] = state.value
        self.payload["last_event_at"] = event.timestamp
        if event.process_id is not None:
            self.payload["process_pid"] = event.process_id
        if event.session_id:
            self.payload["codex_session_id"] = event.session_id
        if event.command:
            self.payload["last_activity"] = f"Running {event.command}" if event.type.value == "COMMAND_STARTED" else event.command
        elif event.summary:
            self.payload["last_activity"] = event.summary
        elif event.type is ExecutionEventType.PROCESS_STARTED:
            self.payload["last_activity"] = "Codex process started"
        elif event.type is ExecutionEventType.SESSION_STARTED:
            self.payload["last_activity"] = "Codex session initialized"
        elif event.type is ExecutionEventType.TURN_STARTED:
            self.payload["last_activity"] = "Codex working"
        elif event.type is ExecutionEventType.FILE_CHANGED:
            self.payload["last_activity"] = "Updating project files"
        elif event.type is ExecutionEventType.TURN_COMPLETED:
            self.payload["last_activity"] = "Codex turn completed"
        if event.usage:
            self._usage_events.append({
                "source_event": event.source_type,
                "recorded_at": event.timestamp,
                "values": event.usage,
            })
            self.payload["usage"] = {
                "status": "measured",
                "provider": "codex",
                "counter_scope": "provider_reported",
                "source_event": event.source_type,
                "recorded_at": event.timestamp,
                "values": event.usage,
                "event_count": len(self._usage_events),
                "aggregation": "not_summed",
                "reasoning_output_tokens_are_not_added_to_output_tokens": True,
            }
        atomic_json(self.path, self.payload)

    def set_project_changes_after(self, snapshot: dict[str, str] | None) -> None:
        observation = self.payload.get("project_change_observation")
        if not isinstance(observation, dict):
            return
        if observation.get("status") != "tracking" or snapshot is None:
            observation["status"] = "unavailable"
        else:
            observation["status"] = "complete"
        atomic_json(self.path, self.payload)

    def _record_activity_duration(self, event: ExecutionEvent) -> None:
        activity_events = {
            ExecutionEventType.VALIDATION_STARTED: ("validation", True),
            ExecutionEventType.VALIDATION_COMPLETED: ("validation", False),
            ExecutionEventType.REVIEW_STARTED: ("review", True),
            ExecutionEventType.REVIEW_COMPLETED: ("review", False),
        }
        selected = activity_events.get(event.type)
        if selected is None:
            if event.type is ExecutionEventType.COMMAND_COMPLETED and event.duration_ms is not None:
                category = _command_activity(event.command or "", event.source_type)
                self._activity_durations.setdefault(category, []).append(event.duration_ms)
                self.payload["activity_durations_ms"] = {
                    **self._activity_durations,
                }
            return
        category, started = selected
        now = time.monotonic()
        if started:
            self._activity_started[category] = now
            return
        start = self._activity_started.pop(category, None)
        if start is not None:
            self._activity_durations.setdefault(category, []).append(
                max(0, round((now - start) * 1000))
            )
            self.payload["activity_durations_ms"] = {
                **self._activity_durations,
            }


    def profile(self, profile: StartupProfile) -> None:
        current = self.payload.get("profile") if isinstance(self.payload.get("profile"), dict) else {}
        self.payload["profile"] = {**current, **profile.to_dict()}
        atomic_json(self.path, self.payload)

    def finish(self, *, status: ExecutionState, elapsed_seconds: float) -> None:
        usage = self.payload.get("usage")
        if isinstance(usage, dict) and self._usage_events:
            usage["events"] = list(self._usage_events)
        self.payload.update({
            "status": status.value,
            "finished_at": utc_now(),
            "elapsed_seconds": round(max(0.0, elapsed_seconds), 3),
        })
        summary = run_log_directory(self.root) / f"{self.run_id}.json"
        atomic_json(summary, self.payload)
        self.path.unlink(missing_ok=True)
        self._retain(20)

    def _append(self, line: str) -> None:
        if self.events_path.is_symlink():
            raise CwError("Managed run event log is unsafe", ErrorCode.INVALID_STATE)
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(self.events_path, flags, 0o600)
        try:
            os.write(descriptor, (line + "\n").encode("utf-8"))
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def _retain(self, count: int) -> None:
        summaries = sorted(
            (path for path in run_log_directory(self.root).glob("run_*.json") if path.is_file() and not path.is_symlink()),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
        for path in summaries[count:]:
            events = path.with_suffix(".jsonl")
            changes = path.with_suffix(".changes.json")
            path.unlink(missing_ok=True)
            events.unlink(missing_ok=True)
            changes.unlink(missing_ok=True)


def _command_activity(command: str, source_type: str | None) -> str:
    if source_type == "cw.verification.command":
        return "verification_commands"
    try:
        parts = [part.lower() for part in shlex.split(command)]
    except ValueError:
        return "agent_commands"
    if not parts:
        return "agent_commands"
    executable = Path(parts[0]).name
    arguments = parts[1:]
    if executable in {"pytest", "tox", "nox", "jest", "vitest", "mocha"}:
        return "agent_tests"
    if executable == "cargo" and arguments and arguments[0] == "test":
        return "agent_tests"
    if executable in {"npm", "pnpm", "yarn"} and (
        arguments[:1] == ["test"] or arguments[:2] == ["run", "test"]
    ):
        return "agent_tests"
    is_build = executable in {
        "cargo", "go", "rustc", "tsc", "cmake", "make", "ninja", "gradle", "mvn", "dotnet",
    } or executable in {"npm", "pnpm", "yarn"} and (
        arguments[:1] == ["build"] or arguments[:2] == ["run", "build"]
    )
    return "agent_builds" if is_build else "agent_commands"


def latest_run(root: Path) -> dict[str, Any] | None:
    active = load_active_run(root)
    if active is not None:
        return active
    directory = run_log_directory(root)
    if not directory.is_dir() or directory.is_symlink():
        return None
    candidates = sorted(
        (path for path in directory.glob("run_*.json") if path.is_file() and not path.is_symlink()),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    if not candidates:
        return None
    try:
        data = load_json(candidates[0])
    except CwError:
        return None
    return data if isinstance(data, dict) else None


def archive_interrupted_run(root: Path, run: dict[str, Any]) -> Path:
    """Preserve crash diagnostics while removing a stale active-run blocker."""

    run_id = str(run.get("run_id", ""))
    if not run_id.startswith("run_") or len(run_id) != 36:
        raise CwError("Managed run identifier is invalid", ErrorCode.INVALID_STATE)
    record = {
        **run,
        "status": "INTERRUPTED",
        "finished_at": utc_now(),
        "last_activity": run.get("last_activity") or "CW supervisor interrupted",
    }
    path = run_log_directory(root) / f"{run_id}.json"
    atomic_json(path, record)
    active_run_path(root).unlink(missing_ok=True)
    return path


def load_run(root: Path, run_id: str) -> dict[str, Any]:
    if not run_id.startswith("run_") or len(run_id) != 36:
        raise CwError("Run identifier is invalid", ErrorCode.USAGE_ERROR, exit_code=2)
    active = load_active_run(root)
    if active and active.get("run_id") == run_id:
        return active
    path = run_log_directory(root) / f"{run_id}.json"
    if path.is_symlink() or not path.is_file():
        raise CwError("Managed run was not found", ErrorCode.INVALID_STATE, "Run: cw logs")
    data = load_json(path)
    if not isinstance(data, dict):
        raise CwError("Managed run record is invalid", ErrorCode.INVALID_STATE)
    return data


def load_run_events(root: Path, run_id: str) -> list[dict[str, Any]]:
    load_run(root, run_id)
    path = run_log_directory(root) / f"{run_id}.jsonl"
    if path.is_symlink() or not path.is_file():
        return []
    events: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            events.append(value)
    return events
