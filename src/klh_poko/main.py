"""FastAPI entrypoint for klh-poko (/healthz, auth, /ws/audio, and Web Debug Console)."""

from __future__ import annotations

import asyncio
import hmac
import json
import secrets
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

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
from starlette.requests import HTTPConnection
from starlette.responses import Response as StarletteResponse
from starlette.types import Message, Scope

from klh_poko import __version__
from klh_poko.acp.agy import AgyAcpLauncher
from klh_poko.acp.codex import CodexAcpLauncher
from klh_poko.acp.manager import AcpBrainManager, AcpLauncher
from klh_poko.audio.protocol import (
    BargeInMessage,
    CancelTaskMessage,
    HelloMessage,
    PlaybackAckMessage,
    RuntimeOverrideMessage,
    SleepRequestMessage,
    TimerAckMessage,
    WakeDetectedMessage,
    decode_client_audio_frame,
)
from klh_poko.config import LoadedPersona, ServerSettings, build_workspace_view, load_persona
from klh_poko.conversation.bridge import ConversationBridge
from klh_poko.conversation.calibration import ArbitrationSettings, CalibrationStore
from klh_poko.conversation.ledger import CallerRole, TaskLedger
from klh_poko.conversation.rooms import RoomArbiter
from klh_poko.conversation.timers import DeviceTimers
from klh_poko.conversation.timing import TimingHistory, TimingValue
from klh_poko.home.ha_assist_mcp import (
    HomeAssistantAssistMcpClient,
    HomeAssistMcpExecutor,
)
from klh_poko.home.ha_client import (
    HomeAssistantClient,
    HomeControlExecutor,
    UnconfiguredHomeExecutor,
)
from klh_poko.live.base import LiveVoiceAdapter
from klh_poko.live.gemini import GeminiLiveAdapter
from klh_poko.live.projects import ProjectLedger
from klh_poko.live.routing import ProjectRoute

SESSION_COOKIE_NAME = "poko_session"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
WS_CLOSE_PROTOCOL_ERROR = 4400
WS_CLOSE_UNAUTHORIZED = 4401
WS_CLOSE_SUPERSEDED = 4409
WS_MAX_CLOSE_REASON_BYTES = 123


def truncate_ws_close_reason(reason: str, max_bytes: int = WS_MAX_CLOSE_REASON_BYTES) -> str:
    """Truncate a WebSocket close reason safely to at most ``max_bytes`` UTF-8 bytes."""
    encoded = reason.encode("utf-8")
    if len(encoded) <= max_bytes:
        return reason
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def is_console_origin_allowed(
    request: HTTPConnection,
    *,
    allowed_origins: list[str] | None = None,
) -> bool:
    """Compare a browser Origin with the public Console origin behind the reverse proxy."""
    origin = request.headers.get("origin")
    if origin is None:
        return True

    normalized = origin.strip().rstrip("/").lower()
    if allowed_origins:
        if normalized in {o.strip().rstrip("/").lower() for o in allowed_origins}:
            return True

    fwd_proto = request.headers.get("x-forwarded-proto", "").split(",", 1)[0].strip().lower()
    if fwd_proto in ("http", "https"):
        scheme = fwd_proto
    else:
        scheme = "https" if request.url.scheme in ("https", "wss") else "http"

    host = (
        request.headers.get("x-forwarded-host", "").split(",", 1)[0].strip()
        or request.headers.get("host", "").strip()
        or request.url.netloc
    ).lower()
    expected = f"{scheme}://{host}"
    return normalized == expected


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


class _WsClientTransport:
    def __init__(self, ws: WebSocket) -> None:
        self._ws = ws

    async def send_binary(self, data: bytes) -> None:
        await self._ws.send_bytes(data)

    async def send_text(self, text: str) -> None:
        await self._ws.send_text(text)


class _NoCacheStaticFiles(StaticFiles):
    async def get_response(self, path: str, scope: Scope) -> StarletteResponse:
        response = await super().get_response(path, scope)
        response.headers.setdefault("Cache-Control", "no-cache")
        return response


@dataclass
class _TimerConnection:
    ws: WebSocket
    credential: Literal["owner", "satellite"]
    conv_id: str
    bridge: ConversationBridge


def _constant_time_eq(a: str, b: str) -> bool:
    return bool(a) and bool(b) and hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def create_app(
    settings: ServerSettings | None = None,
    persona: LoadedPersona | None = None,
    *,
    live_factory: Callable[[], LiveVoiceAdapter] | None = None,
    brain_manager: AcpBrainManager | None = None,
    home_executor: HomeControlExecutor | None = None,
    home_assist_mcp_executor: HomeAssistMcpExecutor | None = None,
) -> FastAPI:
    cfg = settings or ServerSettings()
    if cfg.poko_insecure_dev_mode and cfg.poko_host not in LOOPBACK_HOSTS:
        raise ValueError(
            "POKO_INSECURE_DEV_MODE may only be enabled when POKO_HOST is loopback "
            f"(127.0.0.1 / localhost / ::1), got {cfg.poko_host!r}"
        )

    loaded_persona = persona or load_persona(cfg.poko_persona_dir, env=cfg.build_persona_env())
    if cfg.poko_brain_adapter is not None:
        loaded_persona = loaded_persona.model_copy(deep=True)
        loaded_persona.config.brain.default_adapter = cfg.poko_brain_adapter
    brain = loaded_persona.config.brain
    workspace_dir = build_workspace_view(loaded_persona, cfg.resolved_workspace_dir)
    web_dir = resolve_web_dir(cfg.poko_web_dir)

    # Wire real adapters automatically when credentials are configured, while allowing
    # deterministic injection in L2/L3 tests.
    effective_live_factory = live_factory
    project_keys = {
        alias: key
        for alias, key in (
            ("primary", cfg.gemini_api_key),
            ("secondary", cfg.gemini_secondary_api_key),
        )
        if key
    }
    project_ledger = None
    if live_factory is None and len(project_keys) == 2:
        if len(set(project_keys.values())) != len(project_keys):
            raise ValueError("Use credentials from distinct Gemini projects for dual routing")
        project_ledger = ProjectLedger(
            cfg.poko_state_dir / "gemini-usage.sqlite3", tuple(project_keys)
        )
    elif live_factory is None and project_keys:
        api_key = next(iter(project_keys.values()))
        effective_live_factory = lambda: GeminiLiveAdapter(api_key=api_key)  # noqa: E731

    effective_brain = brain_manager
    if effective_brain is None:
        launchers: dict[str, AcpLauncher] = {
            "agy": AgyAcpLauncher(binary=cfg.poko_agy_bin, home_dir=cfg.resolved_agy_home),
            "codex": CodexAcpLauncher(
                binary=cfg.poko_codex_bin,
                home_dir=cfg.resolved_codex_home,
                openai_api_key=cfg.openai_api_key,
            ),
        }
        effective_brain = AcpBrainManager(
            launchers=launchers,
            workspace_dir=workspace_dir,
            mcp_servers=loaded_persona.enabled_mcp_servers(),
            permission_timeout_seconds=loaded_persona.config.brain.permission_timeout_seconds,
        )

    owned_ha_client: HomeAssistantClient | None = None
    owned_ha_assist_mcp_client: HomeAssistantAssistMcpClient | None = None
    effective_home: HomeControlExecutor = UnconfiguredHomeExecutor()
    effective_home_assist_mcp: HomeAssistMcpExecutor | None = home_assist_mcp_executor

    if home_executor is not None:
        effective_home = home_executor
    elif effective_home_assist_mcp is None and cfg.ha_url and cfg.ha_token:
        if loaded_persona.config.home.mode == "assist_mcp":
            owned_ha_assist_mcp_client = HomeAssistantAssistMcpClient(
                base_url=cfg.ha_url,
                token=cfg.ha_token,
                mcp_path=loaded_persona.config.home.mcp_path,
            )
            effective_home_assist_mcp = owned_ha_assist_mcp_client
        else:
            owned_ha_client = HomeAssistantClient(base_url=cfg.ha_url, token=cfg.ha_token)
            effective_home = owned_ha_client

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            if project_ledger is not None:
                project_ledger.close()
            if owned_ha_client is not None:
                await owned_ha_client.aclose()
            if owned_ha_assist_mcp_client is not None:
                await owned_ha_assist_mcp_client.aclose()

    app = FastAPI(title="klh-poko", version=__version__, lifespan=lifespan)
    owner_sessions: set[str] = set()
    ledger = TaskLedger()
    timing_history = TimingHistory()
    connected_timer_devices: dict[str, _TimerConnection] = {}
    calibration = CalibrationStore(cfg.poko_state_dir, cfg.poko_wake_window_ms)
    room_arbiter = RoomArbiter(cfg.poko_wake_window_ms)
    room_arbiter.settings = calibration.load()

    app.state.settings = cfg
    app.state.persona = loaded_persona
    app.state.workspace_dir = workspace_dir
    app.state.web_dir = web_dir
    app.state.ledger = ledger

    def credential_kind(
        *,
        session_cookie: str | None,
        auth_header: str | None,
        allow_dev: bool = True,
    ) -> Literal["owner", "satellite"] | None:
        if session_cookie and session_cookie in owner_sessions:
            return "owner"

        bearer = ""
        if auth_header and auth_header.lower().startswith("bearer "):
            bearer = auth_header[7:].strip()

        if _constant_time_eq(bearer, cfg.poko_owner_token):
            return "owner"
        if _constant_time_eq(bearer, cfg.poko_satellite_token):
            return "satellite"
        if allow_dev and cfg.poko_insecure_dev_mode:
            return "owner"
        return None

    # Until speaker identification ships, every authenticated voice connection has this role.
    role: CallerRole = "owner"

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        return {
            "status": "ok",
            "version": __version__,
            "agent": loaded_persona.config.name,
            "wake_word": loaded_persona.config.wake_word,
            "live_provider": loaded_persona.config.live.provider,
            "live_model": loaded_persona.config.live.model,
            "live_configured": effective_live_factory is not None or project_ledger is not None,
            "brain_adapter": loaded_persona.config.brain.default_adapter,
            "brain_model": brain.defaults_for(brain.default_adapter)[0],
            "ha_mode": loaded_persona.config.home.mode,
            "ha_configured": (
                effective_home_assist_mcp is not None
                or not isinstance(effective_home, UnconfiguredHomeExecutor)
            ),
            "ha_discovery_error": (
                effective_home_assist_mcp.last_discovery_error
                if effective_home_assist_mcp is not None
                else None
            ),
            "console_mounted": web_dir is not None,
        }

    @app.post("/api/login")
    async def login(body: LoginRequest, response: Response, request: Request) -> dict[str, Any]:
        if not is_console_origin_allowed(request, allowed_origins=cfg.poko_allowed_origins):
            raise HTTPException(status_code=403, detail="Cross-origin login rejected")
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
        response: Response,
        poko_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        credential = credential_kind(
            session_cookie=poko_session,
            auth_header=request.headers.get("authorization"),
        )
        if credential is None:
            raise HTTPException(status_code=401, detail="Authentication required")
        response.headers["Cache-Control"] = "no-store"
        return {
            "caller_role": role,
            "persona": loaded_persona.config.model_dump(),
            "enabled_mcp_servers": list(loaded_persona.enabled_mcp_servers().keys()),
            **(
                {"gemini_project_usage": project_ledger.snapshot()}
                if credential == "owner" and project_ledger is not None
                else {}
            ),
        }

    def require_console_owner(request: Request) -> None:
        auth = request.headers.get("authorization")
        credential = credential_kind(
            session_cookie=request.cookies.get(SESSION_COOKIE_NAME),
            auth_header=auth,
            allow_dev=False,
        )
        if credential != "owner":
            raise HTTPException(
                status_code=401 if credential is None else 403, detail="Owner required"
            )
        if request.method != "GET":
            # Browsers attach Origin to these methods. A native client may omit it
            # only when it explicitly presents the owner bearer credential.
            if not is_console_origin_allowed(request, allowed_origins=cfg.poko_allowed_origins) or (
                request.headers.get("origin") is None
                and credential_kind(session_cookie=None, auth_header=auth, allow_dev=False)
                != "owner"
            ):
                raise HTTPException(status_code=403, detail="Same-origin owner request required")

    @app.get("/api/turn-timings")
    async def turn_timings(
        request: Request, response: Response
    ) -> dict[str, list[dict[str, TimingValue]]]:
        require_console_owner(request)
        response.headers["Cache-Control"] = "no-store"
        return {"recent": timing_history.snapshot()}

    @app.get("/api/gemini-usage")
    async def gemini_usage(request: Request, response: Response) -> dict[str, Any]:
        require_console_owner(request)
        month = datetime.now(UTC).strftime("%Y-%m")
        response.headers["Cache-Control"] = "no-store"
        return {
            "month": month,
            "projects": project_ledger.snapshot(month) if project_ledger is not None else {},
        }

    def calibration_status(response: Response) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        return {
            "settings": room_arbiter.settings.model_dump(),
            "defaults": calibration.defaults.model_dump(),
            "recent": list(room_arbiter.recent),
        }

    def save_calibration(settings: ArbitrationSettings) -> None:
        try:
            calibration.save(settings)
        except OSError as exc:
            raise HTTPException(status_code=503, detail="Could not save room settings") from exc
        room_arbiter.settings = settings

    @app.get("/api/room-arbitration")
    async def get_calibration(request: Request, response: Response) -> dict[str, Any]:
        require_console_owner(request)
        return calibration_status(response)

    @app.put("/api/room-arbitration")
    async def set_calibration(request: Request, response: Response) -> dict[str, Any]:
        require_console_owner(request)
        try:
            settings = ArbitrationSettings.model_validate_json(await request.body())
        except ValidationError as exc:
            # Invalid nonfinite numbers cannot themselves be serialized into a JSON response.
            error = exc.errors(include_input=False, include_url=False)[0]
            field = ".".join(map(str, error["loc"]))
            raise HTTPException(422, detail=f"{field} {error['msg']}".strip()) from exc
        if settings.model_fields_set != set(ArbitrationSettings.model_fields):
            raise HTTPException(422, detail="Supply all five room arbitration settings")
        save_calibration(settings)
        return calibration_status(response)

    @app.delete("/api/room-arbitration")
    async def reset_calibration(request: Request, response: Response) -> dict[str, Any]:
        require_console_owner(request)
        save_calibration(calibration.defaults)
        return calibration_status(response)

    @app.websocket("/ws/audio")
    async def ws_audio(ws: WebSocket) -> None:
        if not is_console_origin_allowed(ws, allowed_origins=cfg.poko_allowed_origins):
            await ws.close(code=WS_CLOSE_UNAUTHORIZED, reason="Cross-origin WebSocket rejected")
            return

        credential = credential_kind(
            session_cookie=ws.cookies.get(SESSION_COOKIE_NAME),
            auth_header=ws.headers.get("authorization"),
        )
        if credential is None:
            # Uvicorn rejects pre-accept closes as HTTP 403 on the wire; Starlette TestClient
            # exposes WS_CLOSE_UNAUTHORIZED (4401). Both cleanly block unauthenticated clients.
            await ws.close(code=WS_CLOSE_UNAUTHORIZED, reason="Unauthorized")
            return

        await ws.accept()
        conv_id = f"conv-{uuid.uuid4().hex[:8]}"
        bridge = ConversationBridge(
            conversation_id=conv_id,
            caller_role=role,
            persona=loaded_persona,
            ledger=ledger,
            timing_history=timing_history,
            transport=_WsClientTransport(ws),
            live_factory=effective_live_factory,
            project_route=(
                ProjectRoute(
                    project_ledger, lambda alias: GeminiLiveAdapter(api_key=project_keys[alias])
                )
                if project_ledger is not None
                else None
            ),
            brain_manager=effective_brain,
            home_executor=effective_home,
            home_assist_mcp_executor=effective_home_assist_mcp,
        )
        await bridge.start()

        timer_device: str | None = None
        decision: asyncio.Future[bool] | None = None
        incoming: asyncio.Task[Message] | None = None
        try:
            while True:
                if decision is not None:
                    # Keep reading so a disconnect or sleep can withdraw the candidate.
                    if incoming is None:
                        incoming = asyncio.create_task(ws.receive())
                    done, _ = await asyncio.wait(
                        (incoming, decision), return_when=asyncio.FIRST_COMPLETED
                    )
                    if incoming not in done:
                        selected = decision.result()
                        decision = None
                        if selected:
                            await bridge.wake()
                        else:
                            await ws.send_json({"type": "wake_suppressed"})
                        continue
                msg = await incoming if incoming is not None else await ws.receive()
                incoming = None
                if msg["type"] == "websocket.disconnect":
                    break
                if msg.get("bytes") is not None:
                    try:
                        frame = decode_client_audio_frame(msg["bytes"])
                    except ValueError as exc:
                        await ws.close(
                            code=WS_CLOSE_PROTOCOL_ERROR,
                            reason=truncate_ws_close_reason(str(exc)),
                        )
                        return
                    await bridge.handle_client_audio(frame)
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
                        hello = HelloMessage.model_validate(payload)
                        room_arbiter.withdraw(conv_id)
                        decision = None
                        if hello.mode == "standby":
                            room_arbiter.register(conv_id, hello.satellite_id)
                        if hello.local_timers:
                            device = f"{role}:{hello.satellite_id}"
                            if not hello.satellite_id.strip() or len(hello.satellite_id) > 128:
                                raise ValueError("Invalid timer device ID")
                            if timer_device is None:
                                previous = connected_timer_devices.get(device)
                                if previous is not None and previous.ws is not ws:
                                    if previous.credential != credential:
                                        raise ValueError("Timer device already connected")
                                timer_device = device
                                connected_timer_devices[device] = _TimerConnection(
                                    ws=ws,
                                    credential=credential,
                                    conv_id=conv_id,
                                    bridge=bridge,
                                )
                                if previous is not None and previous.ws is not ws:
                                    prev_timers = previous.bridge.device_timers
                                    previous.bridge.device_timers = None
                                    if prev_timers is not None:
                                        prev_timers.cancel_pending()
                                    room_arbiter.withdraw(previous.conv_id)
                                    with suppress(Exception):
                                        async with asyncio.timeout(1.0):
                                            await previous.ws.close(
                                                code=WS_CLOSE_SUPERSEDED,
                                                reason="Replaced by newer connection",
                                            )
                                bridge.device_timers = DeviceTimers(
                                    cfg.poko_state_dir / "timers.sqlite3", device, ws.send_json
                                )
                                if not await bridge.device_timers.restore():
                                    bridge.device_timers = None
                                    if (
                                        entry := connected_timer_devices.get(device)
                                    ) is not None and entry.ws is ws:
                                        connected_timer_devices.pop(device, None)
                                    timer_device = None
                                    await ws.send_json(
                                        {
                                            "type": "transcript",
                                            "role": "system",
                                            "text": "裝置計時器儲存空間不可用。",
                                            "final": True,
                                        }
                                    )
                            elif device != timer_device:
                                raise ValueError("Cannot change timer device")
                        await bridge.hello(hello)
                    elif msg_type == "timer_ack" and bridge.device_timers is not None:
                        timer_ack = TimerAckMessage.model_validate(payload)
                        bridge.device_timers.acknowledge(timer_ack.token, timer_ack.armed)
                    elif msg_type == "wake_detected":
                        wake = WakeDetectedMessage.model_validate(payload)
                        if decision is None and not bridge.coordinator.awake:
                            decision = room_arbiter.offer(conv_id, wake)
                            if decision is None:
                                await bridge.wake()
                    elif msg_type == "barge_in":
                        bi = BargeInMessage.model_validate(payload)
                        await bridge.handle_barge_in(played_sample_pos=bi.played_sample_pos)
                    elif msg_type == "playback_ack":
                        ack = PlaybackAckMessage.model_validate(payload)
                        await bridge.handle_playback_ack(
                            stream_epoch=ack.stream_epoch,
                            played_sample_pos=ack.played_sample_pos,
                            playback_active=ack.playback_active,
                        )
                    elif msg_type == "cancel_task":
                        ct = CancelTaskMessage.model_validate(payload)
                        await bridge.handle_cancel_task(ct.task_id)
                    elif msg_type == "sleep":
                        SleepRequestMessage.model_validate(payload)
                        if decision is not None:
                            room_arbiter.cancel_offer(conv_id)
                            decision = None
                            await ws.send_json({"type": "wake_suppressed"})
                        await bridge.sleep()
                    elif msg_type == "runtime_override":
                        ov = RuntimeOverrideMessage.model_validate(payload)
                        if credential == "satellite":
                            ov.simulated_role = None
                        await bridge.apply_runtime_override(ov)
                    else:
                        raise ValueError(f"Unsupported control message type: {msg_type!r}")
                except (json.JSONDecodeError, ValidationError, ValueError) as exc:
                    await ws.close(
                        code=WS_CLOSE_PROTOCOL_ERROR,
                        reason=truncate_ws_close_reason(str(exc)),
                    )
                    return
        except WebSocketDisconnect:
            pass
        finally:
            room_arbiter.withdraw(conv_id)
            if incoming is not None:
                incoming.cancel()
                with suppress(asyncio.CancelledError, WebSocketDisconnect):
                    await incoming
            if bridge.device_timers is not None:
                bridge.device_timers.cancel_pending()
            if (
                timer_device is not None
                and (entry := connected_timer_devices.get(timer_device)) is not None
                and entry.ws is ws
            ):
                connected_timer_devices.pop(timer_device, None)
            await bridge.close()

    if web_dir is not None:
        app.mount("/static", _NoCacheStaticFiles(directory=str(web_dir)), name="static")

        @app.get("/")
        async def console_index() -> FileResponse:
            return FileResponse(web_dir / "index.html", headers={"Cache-Control": "no-cache"})

    return app


def run() -> None:
    settings = ServerSettings()
    app = create_app(settings=settings)
    uvicorn.run(app, host=settings.poko_host, port=settings.poko_port)
