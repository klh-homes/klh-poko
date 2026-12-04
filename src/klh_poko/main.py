"""FastAPI entrypoint for klh-poko (/healthz, auth, /ws/audio, and Web Debug Console)."""

from __future__ import annotations

import hmac
import json
import secrets
import uuid
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import (
    Cookie,
    FastAPI,
    HTTPException,
    Request,
    Response,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ValidationError

from klh_poko import __version__
from klh_poko.audio.protocol import (
    BargeInMessage,
    CancelTaskMessage,
    FlushCommand,
    HelloMessage,
    PlaybackAckMessage,
    RuntimeOverrideMessage,
    SleepRequestMessage,
    StateEvent,
    TaskLedgerEvent,
    TranscriptEvent,
    WakeDetectedMessage,
    decode_client_audio_frame,
)
from klh_poko.config import LoadedPersona, ServerSettings, build_workspace_view, load_persona
from klh_poko.conversation.coordinator import ConversationCoordinator
from klh_poko.conversation.ledger import CallerRole, TaskLedger, TaskRecord

SESSION_COOKIE_NAME = "poko_session"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
WS_CLOSE_PROTOCOL_ERROR = 4400
WS_CLOSE_UNAUTHORIZED = 4401


def resolve_web_dir(configured: Path | None = None) -> Path | None:
    """Locate static Web Console assets in editable dev checkouts and installed wheels."""
    candidates: list[Path] = []
    if configured is not None:
        candidates.append(configured)
    # 1. Packaged inside the installed wheel (`klh_poko/web`)
    candidates.append(Path(__file__).resolve().parent / "web")
    # 2. Editable repo checkout (`<repo>/web`)
    candidates.append(Path(__file__).resolve().parents[2] / "web")

    for candidate in candidates:
        if candidate.is_dir() and (candidate / "index.html").is_file():
            return candidate
    return None


class LoginRequest(BaseModel):
    token: str


class _WebSocketSink:
    def __init__(self, ws: WebSocket, ledger: TaskLedger, conversation_id: str) -> None:
        self._ws = ws
        self._ledger = ledger
        self._conversation_id = conversation_id

    async def send_flush(self, cmd: FlushCommand) -> None:
        await self._ws.send_text(cmd.model_dump_json())

    async def deliver_task_report(self, record: TaskRecord) -> None:
        await self._ws.send_text(
            TranscriptEvent(
                role="assistant",
                text=record.result_text or record.error_text or f"Task {record.task_id} finished.",
                final=True,
            ).model_dump_json()
        )
        await self._emit_ledger()

    async def cancel_brain_job(self, task_id: str) -> str | None:
        return None

    async def emit_state(self, event: StateEvent) -> None:
        await self._ws.send_text(event.model_dump_json())

    async def emit_wake_reminder(self, tasks: list[TaskRecord]) -> None:
        summary = f"剛剛有 {len(tasks)} 個背景任務完成了，要聽結果嗎？"
        await self._ws.send_text(
            TranscriptEvent(role="assistant", text=summary, final=True).model_dump_json()
        )
        await self._emit_ledger()

    async def _emit_ledger(self) -> None:
        items = [r.to_dict() for r in self._ledger.list_for_conversation(self._conversation_id)]
        await self._ws.send_text(TaskLedgerEvent(tasks=items).model_dump_json())


def _constant_time_eq(a: str, b: str) -> bool:
    return bool(a) and bool(b) and hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def create_app(
    settings: ServerSettings | None = None,
    persona: LoadedPersona | None = None,
) -> FastAPI:
    cfg = settings or ServerSettings()
    if cfg.poko_insecure_dev_mode and cfg.poko_host not in LOOPBACK_HOSTS:
        raise ValueError(
            "POKO_INSECURE_DEV_MODE may only be enabled when POKO_HOST is loopback "
            f"(127.0.0.1 / localhost / ::1), got {cfg.poko_host!r}"
        )

    loaded_persona = persona or load_persona(cfg.poko_persona_dir)
    workspace_dir = build_workspace_view(loaded_persona, cfg.resolved_workspace_dir)
    web_dir = resolve_web_dir(cfg.poko_web_dir)

    app = FastAPI(title="klh-poko", version=__version__)
    owner_sessions: set[str] = set()
    ledger = TaskLedger()

    app.state.settings = cfg
    app.state.persona = loaded_persona
    app.state.workspace_dir = workspace_dir
    app.state.web_dir = web_dir
    app.state.ledger = ledger

    def resolve_role(
        *,
        session_cookie: str | None,
        auth_header: str | None,
    ) -> CallerRole | None:
        if cfg.poko_insecure_dev_mode:
            return "owner"

        if session_cookie and session_cookie in owner_sessions:
            return "owner"

        bearer = ""
        if auth_header and auth_header.lower().startswith("bearer "):
            bearer = auth_header[7:].strip()

        if _constant_time_eq(bearer, cfg.poko_owner_token):
            return "owner"
        if _constant_time_eq(bearer, cfg.poko_satellite_token):
            return "guest"
        return None

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        return {
            "status": "ok",
            "version": __version__,
            "agent": loaded_persona.config.name,
            "wake_word": loaded_persona.config.wake_word,
            "live_provider": loaded_persona.config.live.provider,
            "live_model": loaded_persona.config.live.model,
            "brain_adapter": loaded_persona.config.brain.default_adapter,
            "brain_model": loaded_persona.config.brain.default_model,
            "console_mounted": web_dir is not None,
        }

    @app.post("/api/login")
    async def login(body: LoginRequest, response: Response, request: Request) -> dict[str, Any]:
        if not cfg.poko_owner_token:
            raise HTTPException(
                status_code=503,
                detail="Owner login disabled: POKO_OWNER_TOKEN is not configured",
            )
        if not _constant_time_eq(body.token, cfg.poko_owner_token):
            raise HTTPException(status_code=401, detail="Invalid owner token")

        session_id = secrets.token_urlsafe(32)
        owner_sessions.add(session_id)
        is_https = (
            request.url.scheme == "https"
            or request.headers.get("x-forwarded-proto", "").lower() == "https"
        )
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=session_id,
            httponly=True,
            samesite="lax",
            secure=is_https,
        )
        return {"authenticated": True, "caller_role": "owner"}

    @app.get("/api/status")
    async def status(
        request: Request,
        poko_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        role = resolve_role(
            session_cookie=poko_session,
            auth_header=request.headers.get("authorization"),
        )
        if role is None:
            raise HTTPException(status_code=401, detail="Authentication required")
        return {
            "caller_role": role,
            "persona": loaded_persona.config.model_dump(),
            "enabled_mcp_servers": list(loaded_persona.enabled_mcp_servers().keys()),
        }

    @app.websocket("/ws/audio")
    async def ws_audio(ws: WebSocket) -> None:
        role = resolve_role(
            session_cookie=ws.cookies.get(SESSION_COOKIE_NAME),
            auth_header=ws.headers.get("authorization"),
        )
        if role is None:
            await ws.close(code=WS_CLOSE_UNAUTHORIZED, reason="Unauthorized")
            return

        await ws.accept()
        conv_id = f"conv-{uuid.uuid4().hex[:8]}"
        sink = _WebSocketSink(ws, ledger, conv_id)
        coordinator = ConversationCoordinator(
            conversation_id=conv_id,
            caller_role=role,
            sink=sink,
            ledger=ledger,
            idle_timeout_seconds=loaded_persona.config.live.idle_timeout_seconds,
            guest_can_delegate=loaded_persona.config.permissions.guest_can_delegate,
        )
        await sink.emit_state(coordinator.snapshot_state())

        try:
            while True:
                msg = await ws.receive()
                if msg["type"] == "websocket.disconnect":
                    break
                if msg.get("bytes") is not None:
                    try:
                        frame = decode_client_audio_frame(msg["bytes"])
                    except ValueError as exc:
                        await ws.close(code=WS_CLOSE_PROTOCOL_ERROR, reason=str(exc))
                        return
                    if (
                        frame.stream_epoch == coordinator.stream_epoch
                        and not coordinator.mic_active
                    ):
                        await coordinator.set_mic_active(True)
                    continue

                raw_text = msg.get("text")
                if not raw_text:
                    await ws.close(code=WS_CLOSE_PROTOCOL_ERROR, reason="Empty text frame")
                    return
                try:
                    payload = json.loads(raw_text)
                    if not isinstance(payload, dict):
                        raise ValueError("Control frame must be a JSON object")
                    msg_type = payload.get("type")

                    if msg_type == "hello":
                        HelloMessage.model_validate(payload)
                        await coordinator.wake()
                    elif msg_type == "wake_detected":
                        WakeDetectedMessage.model_validate(payload)
                        await coordinator.wake()
                    elif msg_type == "barge_in":
                        bi = BargeInMessage.model_validate(payload)
                        await coordinator.handle_barge_in(played_sample_pos=bi.played_sample_pos)
                    elif msg_type == "playback_ack":
                        ack = PlaybackAckMessage.model_validate(payload)
                        await coordinator.handle_playback_ack(
                            stream_epoch=ack.stream_epoch,
                            played_sample_pos=ack.played_sample_pos,
                            playback_active=ack.playback_active,
                        )
                    elif msg_type == "cancel_task":
                        ct = CancelTaskMessage.model_validate(payload)
                        await coordinator.cancel_task(ct.task_id)
                    elif msg_type == "sleep":
                        SleepRequestMessage.model_validate(payload)
                        await coordinator.sleep()
                    elif msg_type == "runtime_override":
                        ov = RuntimeOverrideMessage.model_validate(payload)
                        if ov.simulated_role is not None and role == "owner":
                            coordinator.caller_role = ov.simulated_role
                            await sink.emit_state(coordinator.snapshot_state())
                    else:
                        raise ValueError(f"Unsupported control message type: {msg_type!r}")
                except (json.JSONDecodeError, ValidationError, ValueError) as exc:
                    await ws.close(code=WS_CLOSE_PROTOCOL_ERROR, reason=str(exc)[:120])
                    return
        except WebSocketDisconnect:
            pass

    if web_dir is not None:
        app.mount("/static", StaticFiles(directory=str(web_dir)), name="static")

        @app.get("/")
        async def console_index() -> FileResponse:
            return FileResponse(web_dir / "index.html")

    return app


def run() -> None:
    settings = ServerSettings()
    app = create_app(settings=settings)
    uvicorn.run(app, host=settings.poko_host, port=settings.poko_port)
