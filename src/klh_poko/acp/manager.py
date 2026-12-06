"""Newline-delimited JSON-RPC 2.0 ACP client and per-job slow-brain manager.

Key invariants:
- One ACP session per concurrent delegated job (clean cancellation + per-task model/effort).
- Jobs are reserved before subprocess spawn so cancellation during spawn stops cleanly.
- Stderr is continuously drained into a bounded ring buffer and stdout uses an explicit
  4 MiB record limit so noisy or large CLI responses never deadlock.
- Dynamic ``configOptions`` discovery after ``session/new``: set ``model`` first,
  re-read returned choices, then set effort (``thought_level`` / ``reasoning_effort`` /
  ``effort``) and strictly verify readback for explicit overrides.
- Unattended ``session/request_permission`` calls resolve via a bounded auto-deny path
  so background voice jobs never hang silently.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import time
from abc import ABC, abstractmethod
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from klh_poko import __version__
from klh_poko.config import McpServerEntry

EFFORT_OPTION_IDS = ("thought_level", "reasoning_effort", "effort")
MODEL_OPTION_IDS = ("model",)
DEFAULT_MAX_LINE_BYTES = 4 * 1024 * 1024  # 4 MiB explicit NDJSON record limit
STDERR_RING_LINES = 50


@dataclass(frozen=True, slots=True)
class SpawnSpec:
    command: list[str]
    env: dict[str, str]
    cwd: Path
    scratch: TemporaryDirectory[str] | None = None


@dataclass(frozen=True, slots=True)
class AcpConfigOption:
    id: str
    category: str | None
    current_value: str | None
    values: list[str] = field(default_factory=list)


@dataclass(slots=True)
class AcpSessionResult:
    text: str
    stop_reason: str | None = None
    effective_model: str | None = None
    effective_effort: str | None = None
    permission_denials: list[str] = field(default_factory=list)


class AcpLauncher(ABC):
    """Knows how to spawn a specific unmodified ACP CLI binary with an isolated HOME."""

    @property
    @abstractmethod
    def adapter_id(self) -> str: ...

    @abstractmethod
    def build_spawn_spec(
        self,
        *,
        workspace_dir: Path,
        mcp_servers: dict[str, McpServerEntry],
    ) -> SpawnSpec: ...

    def build_consult_spawn_spec(self, *, workspace_dir: Path) -> SpawnSpec:
        """Opt in only when the launcher can enforce facts-only consult execution."""
        raise RuntimeError(
            f"Read-only consultation unavailable for ACP adapter '{self.adapter_id}'"
        )

    async def verify_consult_session(self, session: AcpSession) -> None:
        """Check any adapter-specific guarantees that require a live session."""
        return None

    @abstractmethod
    def translate_mcp_servers(
        self,
        mcp_servers: dict[str, McpServerEntry],
    ) -> list[dict[str, Any]]: ...


def parse_config_options(raw_options: list[dict[str, Any]] | None) -> list[AcpConfigOption]:
    parsed: list[AcpConfigOption] = []
    for item in raw_options or []:
        opt_id = str(item.get("id", ""))
        if not opt_id:
            continue
        category_raw = item.get("category")
        category = str(category_raw) if category_raw is not None else None
        current_raw = item.get("currentValue", item.get("value"))
        current_value = str(current_raw) if current_raw is not None else None

        values: list[str] = []
        raw_choices = item.get("options") or item.get("values") or []
        for choice in raw_choices:
            if isinstance(choice, str):
                values.append(choice)
            elif isinstance(choice, dict):
                if "value" in choice:
                    values.append(str(choice["value"]))
                elif "options" in choice and isinstance(choice["options"], list):
                    for nested in choice["options"]:
                        if isinstance(nested, dict) and "value" in nested:
                            values.append(str(nested["value"]))
        parsed.append(
            AcpConfigOption(
                id=opt_id,
                category=category,
                current_value=current_value,
                values=values,
            )
        )
    return parsed


def find_config_option(
    options: list[AcpConfigOption],
    *,
    preferred_ids: tuple[str, ...],
    categories: tuple[str, ...],
) -> AcpConfigOption | None:
    for opt_id in preferred_ids:
        for opt in options:
            if opt.id == opt_id:
                return opt
    for opt in options:
        if opt.category in categories:
            return opt
    return None


def _select_deny_option_id(params: dict[str, Any]) -> str | None:
    for opt in params.get("options") or []:
        if not isinstance(opt, dict):
            continue
        kind = str(opt.get("kind", "")).lower()
        opt_id = str(opt.get("optionId", opt.get("id", "")))
        if kind in ("reject_once", "reject_always", "reject", "deny") and opt_id:
            return opt_id
    return None


class AcpSession:
    """One live stdio JSON-RPC 2.0 ACP subprocess session."""

    def __init__(
        self,
        *,
        process: asyncio.subprocess.Process,
        permission_timeout_seconds: float = 5.0,
        client_name: str = "klh-poko",
        client_version: str = __version__,
    ) -> None:
        if process.stdin is None or process.stdout is None:
            raise RuntimeError("ACP subprocess must be spawned with piped stdin and stdout")
        self._proc = process
        self._stdin = process.stdin
        self._stdout = process.stdout
        self._stderr = process.stderr
        self._permission_timeout_seconds = permission_timeout_seconds
        self._client_name = client_name
        self._client_version = client_version

        self._next_id = 1
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._chunks: list[str] = []
        self._message_start = 0
        self._message_id: str | None = None
        self._permission_denials: list[str] = []
        self._stderr_tail: deque[str] = deque(maxlen=STDERR_RING_LINES)
        self._on_chunk: Callable[[str], None] | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._terminal_error: Exception | None = None
        self._cancelled = False
        self._scratch: TemporaryDirectory[str] | None = None

        self.session_id: str | None = None
        self.config_options: list[AcpConfigOption] = []
        self.effective_model: str | None = None
        self.effective_effort: str | None = None

    @property
    def reusable(self) -> bool:
        return (
            not self._cancelled and self._terminal_error is None and self._proc.returncode is None
        )

    @property
    def stderr_tail(self) -> list[str]:
        return list(self._stderr_tail)

    @classmethod
    async def spawn(
        cls,
        spec: SpawnSpec,
        *,
        permission_timeout_seconds: float = 5.0,
        max_line_bytes: int = DEFAULT_MAX_LINE_BYTES,
    ) -> AcpSession:
        binary = spec.command[0] if spec.command else ""
        cwd = spec.cwd.absolute()
        candidate = str(cwd / binary) if os.path.dirname(binary) else binary
        search_path = os.pathsep.join(str(cwd / path) for path in os.get_exec_path(spec.env))
        executable = shutil.which(candidate, path=search_path)
        if executable is None:
            raise RuntimeError(
                f"ACP CLI executable '{binary or '<empty>'}' not found on PATH. "
                "Install it in the deployment image or bind-mount it in compose.yaml "
                "(or set POKO_AGY_BIN / POKO_CODEX_BIN)."
            )
        # uvloop does not implement the subprocess umask keyword. Set the mask in
        # the child and exec the CLI so cancellation still signals the same PID.
        proc = await asyncio.create_subprocess_exec(
            "/bin/sh",
            "-c",
            'umask 077 && exec "$@"',
            "poko-acp",
            executable,
            *spec.command[1:],
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(cwd),
            env=spec.env,
            limit=max_line_bytes,
        )
        session = cls(
            process=proc,
            permission_timeout_seconds=permission_timeout_seconds,
        )
        session._scratch = spec.scratch
        session._reader_task = asyncio.create_task(session._read_loop())
        if proc.stderr is not None:
            session._stderr_task = asyncio.create_task(session._drain_stderr())
        return session

    async def initialize_and_open(
        self,
        *,
        cwd: Path,
        mcp_servers: list[dict[str, Any]],
        model: str | None = None,
        effort: str | None = None,
    ) -> list[AcpConfigOption]:
        await self.request(
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {},
                "clientInfo": {
                    "name": self._client_name,
                    "version": self._client_version,
                },
            },
        )
        new_resp = await self.request(
            "session/new",
            {
                "cwd": str(cwd),
                "mcpServers": mcp_servers,
            },
        )
        self.session_id = str(new_resp["sessionId"])
        self.config_options = parse_config_options(new_resp.get("configOptions"))

        # Discover and apply model first, re-read returned choices, then apply effort.
        if model is not None:
            model_opt = find_config_option(
                self.config_options,
                preferred_ids=MODEL_OPTION_IDS,
                categories=("model",),
            )
            if model_opt is None:
                raise ValueError(
                    f"ACP session did not advertise a model option for requested model '{model}'"
                )
            if model_opt.values and model not in model_opt.values:
                raise ValueError(
                    f"Requested model '{model}' not in advertised choices: {model_opt.values}"
                )
            resp = await self.set_config_option(model_opt.id, model)
            self.config_options = parse_config_options(resp.get("configOptions"))
            verified = find_config_option(
                self.config_options,
                preferred_ids=(model_opt.id,),
                categories=("model",),
            )
            if verified is None or verified.current_value != model:
                actual = verified.current_value if verified is not None else None
                raise RuntimeError(
                    f"ACP failed to confirm requested model '{model}' (effective={actual!r})"
                )
            self.effective_model = verified.current_value

        if effort is not None:
            effort_opt = find_config_option(
                self.config_options,
                preferred_ids=EFFORT_OPTION_IDS,
                categories=("thought_level", "reasoning_effort", "effort"),
            )
            if effort_opt is None:
                raise ValueError(
                    f"ACP session did not advertise an effort option for requested effort "
                    f"'{effort}'"
                )
            if effort_opt.values and effort not in effort_opt.values:
                raise ValueError(
                    f"Requested effort '{effort}' not in advertised choices: {effort_opt.values}"
                )
            resp = await self.set_config_option(effort_opt.id, effort)
            self.config_options = parse_config_options(resp.get("configOptions"))
            verified = find_config_option(
                self.config_options,
                preferred_ids=(effort_opt.id,),
                categories=("thought_level", "reasoning_effort", "effort"),
            )
            if verified is None or verified.current_value != effort:
                actual = verified.current_value if verified is not None else None
                raise RuntimeError(
                    f"ACP failed to confirm requested effort '{effort}' (effective={actual!r})"
                )
            self.effective_effort = verified.current_value

        # Record current advertised defaults if caller left them untouched.
        if self.effective_model is None:
            opt = find_config_option(
                self.config_options, preferred_ids=MODEL_OPTION_IDS, categories=("model",)
            )
            if opt is not None:
                self.effective_model = opt.current_value
        if self.effective_effort is None:
            opt = find_config_option(
                self.config_options,
                preferred_ids=EFFORT_OPTION_IDS,
                categories=("thought_level", "reasoning_effort", "effort"),
            )
            if opt is not None:
                self.effective_effort = opt.current_value

        return self.config_options

    async def set_config_option(self, config_id: str, value: str) -> dict[str, Any]:
        if self.session_id is None:
            raise RuntimeError("ACP session has not been opened")
        return await self.request(
            "session/set_config_option",
            {
                "sessionId": self.session_id,
                "configId": config_id,
                "value": value,
            },
        )

    async def prompt(
        self,
        text: str,
        *,
        last_message_only: bool = False,
        on_chunk: Callable[[str], None] | None = None,
    ) -> AcpSessionResult:
        if self.session_id is None:
            raise RuntimeError("ACP session has not been opened")
        if self._cancelled:
            return AcpSessionResult(
                text="",
                stop_reason="cancelled",
                effective_model=self.effective_model,
                effective_effort=self.effective_effort,
            )
        self._chunks.clear()
        self._message_start = 0
        self._message_id = None
        self._permission_denials.clear()
        self._on_chunk = on_chunk
        try:
            resp = await self.request(
                "session/prompt",
                {
                    "sessionId": self.session_id,
                    "prompt": [{"type": "text", "text": text}],
                },
            )
        finally:
            self._on_chunk = None

        stop_reason = resp.get("stopReason") if isinstance(resp, dict) else None
        return AcpSessionResult(
            text="".join(
                self._chunks[self._message_start :] if last_message_only else self._chunks
            ).strip(),
            stop_reason=str(stop_reason) if stop_reason is not None else None,
            effective_model=self.effective_model,
            effective_effort=self.effective_effort,
            permission_denials=list(self._permission_denials),
        )

    async def cancel(self) -> None:
        self._cancelled = True
        if self.session_id is None:
            return
        with contextlib.suppress(Exception):
            await self.notify("session/cancel", {"sessionId": self.session_id})

    async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if self._terminal_error is not None:
            raise self._terminal_error
        req_id = self._next_id
        self._next_id += 1
        fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[req_id] = fut
        try:
            await self._write_json(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": method,
                    "params": params,
                }
            )
        except Exception as exc:
            self._pending.pop(req_id, None)
            if not fut.done():
                fut.cancel()
            raise RuntimeError(f"ACP write failed: {exc}") from exc
        result = await fut
        return result if isinstance(result, dict) else {"value": result}

    async def notify(self, method: str, params: dict[str, Any]) -> None:
        if self._terminal_error is not None:
            raise self._terminal_error
        await self._write_json(
            {
                "jsonrpc": "2.0",
                "method": method,
                "params": params,
            }
        )

    async def close(self) -> None:
        if self._proc.returncode is None:
            self._proc.terminate()
            try:
                await asyncio.wait_for(self._proc.wait(), timeout=2.0)
            except TimeoutError:
                self._proc.kill()
                await self._proc.wait()
        for task in (self._reader_task, self._stderr_task):
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        if self._scratch is not None:
            self._scratch.cleanup()
            self._scratch = None

    async def _write_json(self, payload: dict[str, Any]) -> None:
        line = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        self._stdin.write(line)
        await self._stdin.drain()

    async def _drain_stderr(self) -> None:
        if self._stderr is None:
            return
        try:
            while True:
                chunk = await self._stderr.read(4096)
                if not chunk:
                    break
                text = chunk.decode("utf-8", errors="replace")
                for line in text.splitlines():
                    if line:
                        self._stderr_tail.append(line[:500])
        except asyncio.CancelledError:
            raise
        except Exception:
            return

    def _fail_pending(self, err: Exception) -> None:
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(err)
        self._pending.clear()

    async def _read_loop(self) -> None:
        read_error: Exception | None = None
        try:
            while True:
                raw = await self._stdout.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(msg, dict):
                    await self._handle_message(msg)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            read_error = RuntimeError(f"ACP stdout reader failed: {exc}")
        finally:
            # Persist terminal error and fail waiting requests immediately BEFORE
            # any await so in-flight and subsequent callers never hang after EOF.
            if read_error is not None:
                terminal_err: Exception = read_error
            else:
                code = self._proc.returncode
                terminal_err = RuntimeError(f"ACP subprocess exited unexpectedly (code={code})")
            self._terminal_error = terminal_err
            self._fail_pending(terminal_err)

    async def _handle_message(self, msg: dict[str, Any]) -> None:
        if "id" in msg and "method" not in msg:
            req_id = msg["id"]
            fut = self._pending.pop(req_id, None)
            if fut is None or fut.done():
                return
            if "error" in msg and msg["error"] is not None:
                err_obj = msg["error"]
                fut.set_exception(
                    RuntimeError(
                        f"ACP error {err_obj.get('code')}: {err_obj.get('message', err_obj)}"
                    )
                )
            else:
                fut.set_result(msg.get("result"))
            return

        method = msg.get("method")
        params = msg.get("params") or {}

        if method == "session/update" and isinstance(params, dict):
            update = params.get("update") or {}
            if isinstance(update, dict):
                kind = update.get("sessionUpdate")
                if kind == "agent_message_chunk":
                    content = update.get("content") or {}
                    if isinstance(content, dict) and content.get("type") == "text":
                        text = str(content.get("text", ""))
                        if text:
                            message_id = update.get("messageId")
                            if isinstance(message_id, str) and message_id != self._message_id:
                                self._message_start = len(self._chunks)
                                self._message_id = message_id
                            self._chunks.append(text)
                            if self._on_chunk is not None:
                                self._on_chunk(text)
                elif kind == "config_option_update":
                    self.config_options = parse_config_options(update.get("configOptions"))
            return

        if method == "session/request_permission" and "id" in msg:
            req_id = msg["id"]
            tool_call = params.get("toolCall") if isinstance(params, dict) else {}
            title = (
                str(tool_call.get("title", "unknown tool"))
                if isinstance(tool_call, dict)
                else "unknown tool"
            )
            self._permission_denials.append(title)

            if self._cancelled:
                outcome: dict[str, Any] = {"outcome": "cancelled"}
            else:
                deny_id = _select_deny_option_id(params if isinstance(params, dict) else {})
                if deny_id is not None:
                    outcome = {"outcome": "selected", "optionId": deny_id}
                else:
                    outcome = {"outcome": "cancelled"}

            await self._write_json(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"outcome": outcome},
                }
            )


type SessionSettings = tuple[str, str | None, str | None, bool]


@dataclass(slots=True)
class IdleSession:
    job_id: str
    settings: SessionSettings
    session: AcpSession
    expires_at: float


class FollowUpSessions:
    """One idle ACP session for the most recently completed job of this conversation."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._idle: IdleSession | None = None
        self._closed = False

    def take(self, parent_id: str | None, settings: SessionSettings) -> AcpSession | None:
        idle = self._idle
        if (
            idle is None
            or idle.job_id != parent_id
            or idle.settings != settings
            or idle.expires_at <= self._clock()
            or not idle.session.reusable
        ):
            return None
        self._idle = None
        return idle.session

    def park(
        self, job_id: str, settings: SessionSettings, session: AcpSession
    ) -> AcpSession | None:
        """Transfer ownership, returning any displaced process to the caller for cleanup."""
        if self._closed or not session.reusable:
            return session
        previous = self._idle
        self._idle = IdleSession(job_id, settings, session, self._clock() + 120.0)
        return previous.session if previous else None

    async def expire(self) -> None:
        if self._idle and self._idle.expires_at <= self._clock():
            await self._drop_idle()

    async def close(self) -> None:
        self._closed = True
        await self._drop_idle()

    async def _drop_idle(self) -> None:
        idle, self._idle = self._idle, None
        if idle:
            await idle.session.close()


class AcpBrainManager:
    """Manages one dedicated ``AcpSession`` per concurrent delegated job."""

    def __init__(
        self,
        *,
        launchers: dict[str, AcpLauncher],
        workspace_dir: Path,
        mcp_servers: dict[str, McpServerEntry],
        permission_timeout_seconds: float = 5.0,
        max_line_bytes: int = DEFAULT_MAX_LINE_BYTES,
    ) -> None:
        self._launchers = launchers
        self._workspace_dir = workspace_dir
        self._mcp_servers = mcp_servers
        self._permission_timeout_seconds = permission_timeout_seconds
        self._max_line_bytes = max_line_bytes
        self._reserved_jobs: set[str] = set()
        self._pre_cancelled_jobs: set[str] = set()
        self._active_sessions: dict[str, AcpSession] = {}

    @property
    def active_job_ids(self) -> list[str]:
        return list(self._reserved_jobs | set(self._active_sessions.keys()))

    async def run_job(
        self,
        *,
        job_id: str,
        adapter: str,
        prompt: str,
        model: str | None = None,
        effort: str | None = None,
        follow_ups: FollowUpSessions | None = None,
        parent_job_id: str | None = None,
        consult: bool = False,
        on_session_ready: Callable[[bool], None] | None = None,
        on_chunk: Callable[[str], None] | None = None,
    ) -> AcpSessionResult:
        launcher = self._launchers.get(adapter)
        if launcher is None:
            raise KeyError(f"Unknown ACP adapter: {adapter}")

        # Reserve job_id BEFORE spawning so cancel_job() racing spawn() is never missed.
        self._reserved_jobs.add(job_id)
        settings = (adapter, model, effort, consult)
        session = follow_ups.take(parent_job_id, settings) if follow_ups else None
        reused = session is not None
        try:
            if session is None:
                if consult:
                    spec = launcher.build_consult_spawn_spec(workspace_dir=self._workspace_dir)
                    servers: list[dict[str, Any]] = []
                else:
                    spec = launcher.build_spawn_spec(
                        workspace_dir=self._workspace_dir, mcp_servers=self._mcp_servers
                    )
                    servers = launcher.translate_mcp_servers(self._mcp_servers)
                try:
                    session = await AcpSession.spawn(
                        spec,
                        permission_timeout_seconds=self._permission_timeout_seconds,
                        max_line_bytes=self._max_line_bytes,
                    )
                except BaseException:
                    if spec.scratch is not None:
                        spec.scratch.cleanup()
                    raise
                if job_id in self._pre_cancelled_jobs:
                    return AcpSessionResult(text="", stop_reason="cancelled")
                self._active_sessions[job_id] = session
                if not consult and (self._workspace_dir / "AGENTS.md").is_file():
                    prompt = f"Follow workspace AGENTS.md and its applicable skills.\n\n{prompt}"
                await session.initialize_and_open(
                    cwd=spec.cwd,
                    mcp_servers=servers,
                    model=model,
                    effort=effort,
                )
                if consult:
                    await launcher.verify_consult_session(session)
            else:
                self._active_sessions[job_id] = session
            if job_id in self._pre_cancelled_jobs:
                return AcpSessionResult(
                    text="",
                    stop_reason="cancelled",
                    effective_model=session.effective_model,
                    effective_effort=session.effective_effort,
                )
            if on_session_ready is not None:
                on_session_ready(reused)
            if consult and prompt.lstrip().startswith("/"):
                # ACP adapters can interpret slash commands locally, including /logout.
                prompt = f"Consultation question:\n{prompt}"
            result = await session.prompt(prompt, on_chunk=on_chunk, last_message_only=consult)
            if (
                follow_ups
                and result.stop_reason == "end_turn"
                and job_id not in self._pre_cancelled_jobs
            ):
                session = follow_ups.park(job_id, settings, session)
            return result
        finally:
            self._reserved_jobs.discard(job_id)
            self._pre_cancelled_jobs.discard(job_id)
            self._active_sessions.pop(job_id, None)
            if session is not None:
                await session.close()

    async def cancel_job(self, job_id: str) -> str | None:
        if job_id in self._reserved_jobs:
            self._pre_cancelled_jobs.add(job_id)
        session = self._active_sessions.get(job_id)
        if session is not None:
            await session.cancel()
        return None
