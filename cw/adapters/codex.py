from __future__ import annotations

import json
import os
import queue
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

from cw.adapters.invocation import (
    invocation_details,
    managed_codex_environment,
    record_invocation,
    record_run_result,
)
from cw.adapters.prompt_transport import PromptTransport
from cw.adapters.result import CodexResult, CodexRunResult
from cw.adapters.structured_output import validate_codex_output_schema
from cw.checks.verification import private_runtime_directory
from cw.core.errors import CwError, ErrorCode
from cw.core.platform import popen_process_group_kwargs, stop_process_group
from cw.execution.context import current_event_sink
from cw.execution.events import (
    CodexEventParser,
    ExecutionEvent,
    ExecutionEventType,
    ExecutionTracker,
    StartupProfile,
)
from cw.execution.observability import load_observability_settings
from cw.integrations.diagnostics import parse_mcp_diagnostics


class CodexAdapter:
    def __init__(self, command: str = "codex", *, persist: bool = True) -> None:
        self.command = command
        self.persist = persist

    def check_availability(self) -> bool:
        return shutil.which(self.command) is not None

    def _executable(self) -> str:
        """Return the concrete launcher path selected by the host platform."""

        return shutil.which(self.command) or self.command

    def _require(self) -> None:
        if not self.check_availability():
            raise CwError("Codex CLI was not found", ErrorCode.CODEX_NOT_FOUND, "Install Codex and run: cw doctor")

    def _result(
        self,
        root: Path,
        role: str,
        completed: subprocess.CompletedProcess[str],
        *,
        payload: dict | None = None,
        startup_profile: dict[str, int] | None = None,
        session_id: str | None = None,
    ) -> CodexRunResult:
        """Build and persist the canonical result without promoting MCP noise."""

        diagnostics = parse_mcp_diagnostics(completed.stderr)
        terminal_error = None
        if completed.returncode != 0:
            error_role = (
                "implementer" if role.startswith("implementer")
                else "reviewer" if role.endswith("reviewer")
                else "planner" if role.endswith("planner")
                else role
            )
            terminal_error = self.classify_process_error(
                completed.stderr, completed.stdout, role=error_role,
            )
        result = CodexRunResult(
            payload,
            completed.stderr,
            completed.stdout,
            completed.returncode,
            diagnostics,
            terminal_error,
            startup_profile,
            session_id,
        )
        if self.persist:
            record_run_result(
                root, role, exit_code=result.exit_code, stdout=result.stdout,
                stderr=result.stderr,
                diagnostics=tuple(item.to_dict() for item in diagnostics),
            )
        return result

    def _run_streaming(
        self,
        root: Path,
        role: str,
        command: list[str],
        environment: dict[str, str],
        *,
        timeout: int | None,
        prompt: PromptTransport | None = None,
    ) -> CodexRunResult:
        """Run Codex JSONL without blocking stdout behind process completion."""

        sink = current_event_sink()
        if sink is None:
            return self._run_captured(
                root, role, command, environment, timeout=timeout, prompt=prompt,
            )
        started = time.monotonic()
        try:
            process = subprocess.Popen(
                command,
                cwd=root,
                env=environment,
                text=prompt is None,
                encoding="utf-8" if prompt is None else None,
                errors="replace" if prompt is None else None,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                stdin=subprocess.PIPE if prompt is not None else subprocess.DEVNULL,
                bufsize=1 if prompt is None else 0,
                **popen_process_group_kwargs(),
            )
        except OSError as exc:
            raise self._prompt_launch_error(role, exc) from exc
        spawned = time.monotonic()
        profile = StartupProfile(spawn_ms=max(0, round((spawned - started) * 1000)))
        profile_sink = getattr(sink, "set_profile", None)
        if callable(profile_sink):
            profile_sink(profile)
        parser = CodexEventParser(root)
        observability = load_observability_settings()
        tracker = ExecutionTracker(
            quiet_threshold_seconds=observability.quiet_threshold_seconds,
            heartbeat_seconds=observability.heartbeat_seconds,
        )
        sink(ExecutionEvent(
            ExecutionEventType.PROCESS_STARTED,
            process_id=process.pid,
            elapsed_seconds=tracker.elapsed(),
        ))
        output_queue: queue.Queue[tuple[str, str | None]] = queue.Queue()

        def read_stream(name: str, stream: object) -> None:
            try:
                for line in stream:  # type: ignore[union-attr]
                    if isinstance(line, bytes):
                        line = line.decode("utf-8", errors="replace")
                    output_queue.put((name, line))
            finally:
                output_queue.put((name, None))

        def write_prompt() -> None:
            try:
                assert prompt is not None and process.stdin is not None
                process.stdin.write(prompt.payload)
                process.stdin.flush()
            except (BrokenPipeError, OSError) as exc:
                output_queue.put(("prompt_error", f"{type(exc).__name__}: {exc}"))
            finally:
                if process.stdin is not None:
                    process.stdin.close()

        stdout_thread = threading.Thread(target=read_stream, args=("stdout", process.stdout), daemon=True)
        stderr_thread = threading.Thread(target=read_stream, args=("stderr", process.stderr), daemon=True)
        stdout_thread.start()
        stderr_thread.start()
        prompt_thread = None
        if prompt is not None:
            prompt_thread = threading.Thread(target=write_prompt, daemon=True)
            prompt_thread.start()
        stdout: list[str] = []
        stderr: list[str] = []
        closed: set[str] = set()
        codex_session_id: str | None = None
        first_codex_event_at: float | None = None
        session_event_at: float | None = None
        try:
            while len(closed) < 2 or process.poll() is None:
                if timeout is not None and time.monotonic() - started >= timeout:
                    stop_process_group(process)
                    raise subprocess.TimeoutExpired(command, timeout)
                try:
                    stream_name, line = output_queue.get(timeout=0.5)
                except queue.Empty:
                    heartbeat = tracker.poll(process_alive=process.poll() is None)
                    if heartbeat is not None:
                        tracker.observe(heartbeat)
                        sink(heartbeat)
                    continue
                if line is None:
                    closed.add(stream_name)
                    continue
                if stream_name == "prompt_error":
                    stop_process_group(process)
                    raise CwError(
                        "Codex prompt transport failed",
                        self._role_transport_code(role),
                        "Run: cw retry" if role.endswith("planner") or role.endswith("reviewer") else "Run: cw error",
                        details=(
                            "stage=prompt_write provider=codex mode=stdin "
                            f"retry_safe=true cause={line}"
                        ),
                    )
                if stream_name == "stderr":
                    stderr.append(line)
                    continue
                stdout.append(line)
                if first_codex_event_at is None:
                    first_codex_event_at = time.monotonic()
                    profile.first_event_ms = max(0, round((first_codex_event_at - spawned) * 1000))
                    if callable(profile_sink):
                        profile_sink(profile)
                event = parser.parse_line(line)
                if event is None:
                    tracker.touch()
                    continue
                tracker.observe(event)
                if event.type is ExecutionEventType.SESSION_STARTED:
                    codex_session_id = event.session_id
                    session_event_at = time.monotonic()
                    profile.session_init_ms = max(0, round((session_event_at - spawned) * 1000))
                    if callable(profile_sink):
                        profile_sink(profile)
                sink(event)
            return_code = process.wait()
        except BaseException:
            stop_process_group(process)
            raise
        finally:
            if prompt_thread is not None:
                prompt_thread.join(timeout=1)
            stdout_thread.join(timeout=1)
            stderr_thread.join(timeout=1)
        completed_event = ExecutionEvent(
            ExecutionEventType.PROCESS_COMPLETED,
            exit_code=return_code,
            status="completed" if return_code == 0 else "failed",
            elapsed_seconds=tracker.elapsed(),
            process_id=process.pid,
        )
        tracker.observe(completed_event)
        sink(completed_event)
        completed = subprocess.CompletedProcess(command, return_code, "".join(stdout), "".join(stderr))
        if callable(profile_sink):
            profile_sink(profile)
        return self._result(
            root,
            role,
            completed,
            startup_profile=profile.to_dict(),
            session_id=codex_session_id,
        )

    def _run_captured(
        self,
        root: Path,
        role: str,
        command: list[str],
        environment: dict[str, str],
        *,
        timeout: int | None,
        prompt: PromptTransport | None = None,
    ) -> CodexRunResult:
        kwargs = {
            "cwd": root,
            "env": environment,
            "capture_output": True,
            "timeout": timeout,
            "check": False,
            **popen_process_group_kwargs(),
        }
        if prompt is None:
            kwargs.update({
                "text": True, "encoding": "utf-8", "errors": "replace",
                "stdin": subprocess.DEVNULL,
            })
        else:
            kwargs["input"] = prompt.payload
        try:
            completed = subprocess.run(command, **kwargs)
        except OSError as exc:
            raise self._prompt_launch_error(role, exc) from exc
        if isinstance(completed.stdout, bytes) or isinstance(completed.stderr, bytes):
            completed = subprocess.CompletedProcess(
                completed.args,
                completed.returncode,
                completed.stdout.decode("utf-8", errors="replace") if isinstance(completed.stdout, bytes) else completed.stdout,
                completed.stderr.decode("utf-8", errors="replace") if isinstance(completed.stderr, bytes) else completed.stderr,
            )
        return self._result(root, role, completed)

    @staticmethod
    def _role_transport_code(role: str) -> ErrorCode:
        if role.endswith("planner"):
            return ErrorCode.PLANNER_TRANSPORT_ERROR
        if role.endswith("reviewer"):
            return ErrorCode.REVIEWER_INFRASTRUCTURE_ERROR
        return ErrorCode.IMPLEMENTER_PROCESS_ERROR

    @classmethod
    def _prompt_launch_error(cls, role: str, error: OSError) -> CwError:
        return CwError(
            "Codex subprocess prompt transport failed",
            cls._role_transport_code(role),
            "Run: cw retry" if role.endswith("planner") or role.endswith("reviewer") else "Run: cw error",
            details=(
                "stage=subprocess_launch provider=codex mode=stdin "
                f"retry_safe=true cause={type(error).__name__} errno={error.errno}"
            ),
        )

    def _validate_implementer_configuration(
        self,
        root: Path,
        global_arguments: list[str],
        environment: dict[str, str],
    ) -> None:
        command = [self._executable(), *global_arguments, "--cd", str(root), "doctor", "--json"]
        invocation = record_invocation(root, "implementer-config", command, environment)
        result = self._run_captured(
            root, "implementer-config", command, environment, timeout=30,
        )
        if result.exit_code == 0:
            return
        code = self.classify_process_error(result.stderr, result.stdout, role="implementer")
        if code is ErrorCode.CODEX_CONFIG_ERROR:
            diagnostic = self._diagnostic(result.stdout, result.stderr)
            raise CwError(
                "Codex configuration invalid",
                code,
                "Run: cw error",
                details=f"{diagnostic}\n\n{invocation_details(invocation)}",
            )

    def run_implementer(
        self,
        root: Path,
        prompt: str,
        *,
        allow_network: bool = False,
        session_id: str | None = None,
        required_integrations: tuple[str, ...] = (),
        timeout: int | None = None,
    ) -> CodexRunResult:
        self._require()
        environment = managed_codex_environment("implementer", session_id=session_id)
        global_arguments = [
            "--strict-config",
            "--config", f"sandbox_workspace_write.network_access={str(allow_network).lower()}",
        ]
        if not allow_network:
            global_arguments.extend(["--config", 'web_search="disabled"'])
        # Required integrations are checked by the workflow preflight. Optional
        # integrations remain part of Codex's normal effective configuration;
        # CW never writes or overlays mcp_servers.* definitions.
        self._validate_implementer_configuration(root, global_arguments, environment)
        command = [self._executable(), *global_arguments]
        command.extend([
            "--cd", str(root), "--sandbox", "workspace-write",
            "--ask-for-approval", "never", "exec", "--color", "never",
        ])
        if current_event_sink() is not None:
            command.append("--json")
        transport = PromptTransport.create(prompt, role="implementer")
        command.append("-")
        invocation = record_invocation(root, "implementer", command, environment, prompt=prompt)
        try:
            result = self._run_streaming(
                root, "implementer", command, environment, timeout=timeout,
                prompt=transport,
            )
        except subprocess.TimeoutExpired as exc:
            raise CwError(
                "Batch time limit reached during implementation",
                ErrorCode.BATCH_TIME_EXHAUSTED,
                "Run: cw status",
                details=f"Hard agent timeout: {timeout}s",
                exit_code=4,
            ) from exc
        if result.exit_code:
            code = result.terminal_error or ErrorCode.IMPLEMENTER_PROCESS_ERROR
            config_error = code is ErrorCode.CODEX_CONFIG_ERROR
            raise CwError(
                "Codex configuration invalid" if config_error else "Codex implementer exited unexpectedly",
                code,
                "Run: cw error" if config_error else "Run: cw retry",
                details=(
                    f"Codex exit code: {result.exit_code}\n"
                    f"{self._diagnostic(result.stdout, result.stderr)}\n\n"
                    f"{invocation_details(invocation)}"
                ),
            )
        return result

    def _run_structured(
        self, root: Path, prompt: str, schema: Path, timeout: int, *, role: str
    ) -> CodexResult:
        self._require()
        validate_codex_output_schema(schema, role=role)
        with private_runtime_directory(root, role.replace("-", "_")) as temporary:
            output = temporary / "result.json"
            environment = managed_codex_environment(role)
            runtime = Path(temporary) / "runtime"
            cache = runtime / "cache"
            temp = runtime / "tmp"
            for directory in (runtime, cache, temp):
                directory.mkdir(mode=0o700)
                os.chmod(directory, 0o700)
            environment.update({
                "TMPDIR": str(temp), "TMP": str(temp), "TEMP": str(temp),
                "XDG_CACHE_HOME": str(cache), "COMPOSER_CACHE_DIR": str(cache / "composer"),
            })
            command = [self._executable(), "--strict-config"]
            if role.endswith("reviewer"):
                # Avoid inheriting MCP resources from Codex's shared daemon.
                command.append("--no-daemon")
            command.extend([
                "--config", 'web_search="disabled"',
                "--config", "project_doc_max_bytes=0",
            ])
            command.extend(["--ask-for-approval", "never", "exec"])
            if role.endswith("reviewer"):
                # Codex 0.177.4 defines this option on `exec`, not the root
                # parser. Keep it after the subcommand so user MCP config is
                # excluded while authentication remains in CODEX_HOME. Disable
                # app and shell tools explicitly; a semantic reviewer consumes
                # only CW's bounded evidence bundle.
                command.extend([
                    "--ignore-user-config",
                    "--disable", "apps",
                    "--disable", "shell_tool",
                ])
            command.extend([
                "--ephemeral",
                "--disable", "hooks", "--sandbox", "read-only",
                "--ignore-rules", "--color", "never",
            ])
            if current_event_sink() is not None or role.endswith("reviewer"):
                command.append("--json")
            command.extend([
                "--output-schema", str(schema),
                "--output-last-message", str(output), "--cd", str(root), "-",
            ])
            transport = PromptTransport.create(prompt, role=role)
            invocation = record_invocation(root, role, command, environment, prompt=prompt) if self.persist else None
            try:
                result = self._run_streaming(
                    root, role, command, environment, timeout=timeout,
                    prompt=transport,
                )
            except subprocess.TimeoutExpired as exc:
                is_reviewer = role.endswith("reviewer")
                code = ErrorCode.REVIEW_TIMEOUT if is_reviewer else ErrorCode.PLAN_TIMEOUT
                label = "Independent reviewer" if is_reviewer else "Codex planner"
                details = f"timeout_seconds={timeout}" if is_reviewer else str(exc)
                raise CwError(
                    f"{label} timed out", code, "Run: cw retry", details=details
                ) from exc
            if result.exit_code:
                code = result.terminal_error or self.classify_process_error(
                    result.stderr, result.stdout, role=role,
                )
                label = "Independent reviewer" if role.endswith("reviewer") else "Codex planner"
                hint = "Run: cw error" if code in {
                    ErrorCode.PLANNER_SCHEMA_ERROR, ErrorCode.CODEX_CONFIG_ERROR,
                } else "Run: cw retry"
                diagnostic = (
                    "Private reviewer process diagnostics were withheld"
                    if role.endswith("reviewer")
                    else self._diagnostic(result.stdout, result.stderr)
                )
                raise CwError(
                    f"{label} unavailable", code, hint,
                    details=f"{diagnostic}\n\n{invocation_details(invocation or {})}",
                )
            if role.endswith("reviewer") and self._reviewer_executed_command(result.stdout):
                raise CwError(
                    "Semantic reviewer attempted tool execution",
                    ErrorCode.REVIEWER_INFRASTRUCTURE_ERROR,
                    "Run: cw retry",
                    details="The reviewer process was discarded before its semantic result could affect attempts.",
                )
            try:
                payload = json.loads(output.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                code = ErrorCode.REVIEWER_INVALID_OUTPUT if role.endswith("reviewer") else ErrorCode.PLANNER_SCHEMA_ERROR
                hint = "Run: cw retry" if role.endswith("reviewer") else "Run: cw error"
                raise CwError(f"{role.title()} returned invalid JSON", code, hint, details=str(exc)) from exc
            if not isinstance(payload, dict):
                code = ErrorCode.REVIEWER_INVALID_OUTPUT if role.endswith("reviewer") else ErrorCode.PLANNER_SCHEMA_ERROR
                hint = "Run: cw retry" if role.endswith("reviewer") else "Run: cw error"
                raise CwError(f"{role.title()} returned an invalid result", code, hint)
            return CodexRunResult(
                payload, result.stderr, result.stdout, result.exit_code,
                result.integration_diagnostics, result.terminal_error,
                result.startup_profile, result.session_id,
            )

    @staticmethod
    def _reviewer_executed_command(stdout: str) -> bool:
        allowed_events = {
            "thread.started", "turn.started", "turn.completed", "response.completed",
            "item.started", "item.completed", "message.created", "message.completed",
        }
        saw_result = False
        saw_completed_narrative = False
        saw_terminal = False
        for line in stdout.splitlines():
            if not line.strip():
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError as exc:
                raise CwError("Reviewer event stream is malformed", ErrorCode.REVIEWER_INFRASTRUCTURE_ERROR) from exc
            if not isinstance(event, dict):
                raise CwError("Reviewer event stream contains an invalid record", ErrorCode.REVIEWER_INFRASTRUCTURE_ERROR)
            event_type = event.get("type")
            if event_type is not None and event_type not in allowed_events:
                raise CwError("Reviewer event stream contains an unknown event", ErrorCode.REVIEWER_INFRASTRUCTURE_ERROR)
            if event_type in {"turn.completed", "response.completed"}:
                saw_terminal = True
            item = event.get("item")
            if item is not None and not isinstance(item, dict):
                raise CwError("Reviewer event stream contains an invalid item", ErrorCode.REVIEWER_INFRASTRUCTURE_ERROR)
            if isinstance(item, dict):
                item_type = item.get("type")
                if item_type in {"command_execution", "tool_call", "mcp_tool_call", "function_call", "shell_command"}:
                    return True
                if item_type is not None and item_type not in {
                    "message", "reasoning", "output_text", "agent_message",
                }:
                    label = (
                        item_type
                        if isinstance(item_type, str)
                        and re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", item_type)
                        else "[invalid]"
                    )
                    raise CwError(
                        f"Reviewer event stream contains an unknown item type: {label}",
                        ErrorCode.REVIEWER_INFRASTRUCTURE_ERROR,
                    )
                if item_type == "agent_message":
                    phase = item.get("phase")
                    invalid_phase = "phase" in item and (
                        not isinstance(phase, str)
                        or phase not in {"commentary", "final_answer"}
                    )
                    if (
                        set(item) - {"id", "type", "text", "phase"}
                        or invalid_phase
                        or (
                            event_type == "item.completed"
                            and not isinstance(item.get("text"), str)
                        )
                    ):
                        raise CwError(
                            "Reviewer event stream contains an invalid agent_message",
                            ErrorCode.REVIEWER_INFRASTRUCTURE_ERROR,
                        )
                if (
                    event_type in {"item.completed", "message.completed"}
                    and item_type in {"message", "output_text", "agent_message"}
                    and (
                        item_type != "agent_message"
                        or item.get("phase") in {None, "final_answer"}
                    )
                ):
                    saw_completed_narrative = True
            if event.get("decision") is not None:
                if saw_result:
                    raise CwError("Reviewer event stream contains multiple results", ErrorCode.REVIEWER_INFRASTRUCTURE_ERROR)
                saw_result = True
        if stdout and not (saw_result or (saw_completed_narrative and saw_terminal)):
            raise CwError("Reviewer event stream has no complete result", ErrorCode.REVIEWER_INFRASTRUCTURE_ERROR)
        return False

    def run_reviewer(self, root: Path, prompt: str, schema: Path, timeout: int) -> CodexResult:
        return self._run_structured(root, prompt, schema, timeout, role="reviewer")

    def run_planner(self, root: Path, prompt: str, schema: Path, timeout: int) -> CodexResult:
        return self._run_structured(root, prompt, schema, timeout, role="planner")

    def run_completion_reviewer(self, root: Path, prompt: str, schema: Path, timeout: int) -> CodexResult:
        return self._run_structured(root, prompt, schema, timeout, role="completion_reviewer")

    def run_extension_planner(self, root: Path, prompt: str, schema: Path, timeout: int) -> CodexResult:
        return self._run_structured(root, prompt, schema, timeout, role="extension_planner")

    def smoke_test(self, root: Path, schema: Path, timeout: int = 60) -> CodexResult:
        return self.run_reviewer(
            root,
            "Connectivity smoke test only. Do not inspect repository files. Return decision APPROVE, empty criteria and blocking_criteria lists, no blocking issues, and a short summary.",
            schema,
            timeout,
        )

    @staticmethod
    def _diagnostic(stdout: str, stderr: str) -> str:
        return f"STDOUT\n{stdout[-6000:]}\n\nSTDERR\n{stderr[-6000:]}"

    @staticmethod
    def classify_process_error(stderr: str, stdout: str = "", *, role: str = "reviewer") -> ErrorCode:
        """Classify the terminal cause, not earlier unrelated MCP noise."""
        text = f"{stdout}\n{stderr}".lower()
        if (
            any(term in text for term in (
                "error loading config.toml", "invalid transport", "invalid configuration",
            )) and ("mcp_servers." in text or "config.toml" in text)
        ) or any(term in text for term in (
            '"config.load"', "config could not be loaded", "failed to load codex config",
        )):
            return ErrorCode.CODEX_CONFIG_ERROR
        if role == "planner" and any(term in text for term in (
            "invalid_json_schema", "invalid schema for response_format",
            "structured output schema", "text.format.schema",
        )):
            return ErrorCode.PLANNER_SCHEMA_ERROR
        if any(term in text for term in ("unauthorized", "authentication", "invalid api key", "login required")):
            if role == "reviewer":
                return ErrorCode.REVIEWER_PROCESS_ERROR
            if role == "implementer":
                return ErrorCode.IMPLEMENTER_PROCESS_ERROR
            return ErrorCode.PLANNER_PROCESS_ERROR
        if any(term in text for term in ("websocket", "wss://", "transport channel closed", "transport error")):
            if role == "reviewer":
                return ErrorCode.REVIEWER_NETWORK_ERROR
            if role == "implementer":
                return ErrorCode.IMPLEMENTER_PROCESS_ERROR
            return ErrorCode.PLANNER_TRANSPORT_ERROR
        if any(term in text for term in ("network unavailable", "connection refused", "connection failed", "dns", "timed out connecting")):
            if role == "reviewer":
                return ErrorCode.REVIEWER_NETWORK_ERROR
            if role == "implementer":
                return ErrorCode.IMPLEMENTER_PROCESS_ERROR
            return ErrorCode.PLANNER_NETWORK_ERROR
        if role == "reviewer":
            return ErrorCode.REVIEWER_PROCESS_ERROR
        if role == "implementer":
            return ErrorCode.IMPLEMENTER_PROCESS_ERROR
        return ErrorCode.PLANNER_PROCESS_ERROR

    @staticmethod
    def classify_transport_error(text: str, *, role: str = "reviewer") -> ErrorCode:
        """Compatibility wrapper for callers using the v0.1.4 API."""
        return CodexAdapter.classify_process_error(text, role=role)
