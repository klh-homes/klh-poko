"""L2 Contract tests for FastAPI auth, console routes, and /ws/audio strict framing."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from klh_poko.audio.protocol import (
    FRAME_KIND_CLIENT_PCM16K,
    FRAME_KIND_SERVER_PCM24K,
    INPUT_FRAME_BYTES,
    OUTPUT_FRAME_BYTES,
    AudioFrame,
    encode_audio_frame,
)
from klh_poko.config import ServerSettings
from klh_poko.main import WS_CLOSE_PROTOCOL_ERROR, WS_CLOSE_UNAUTHORIZED, create_app


def _make_client(
    tmp_path: Path,
    *,
    owner_token: str = "owner-secret",
    satellite_token: str = "sat-secret",
    host: str = "0.0.0.0",
    insecure_dev_mode: bool = False,
) -> TestClient:
    repo_persona = Path(__file__).resolve().parents[2] / "persona"
    settings = ServerSettings(
        poko_host=host,
        poko_persona_dir=repo_persona,
        poko_workspace_runtime_dir=tmp_path / "ws",
        poko_owner_token=owner_token,
        poko_satellite_token=satellite_token,
        poko_insecure_dev_mode=insecure_dev_mode,
    )
    app = create_app(settings=settings)
    return TestClient(app)


def test_codex_default_and_switch_back_to_agy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("POKO_BRAIN_ADAPTER", "codex")
    client = _make_client(tmp_path)
    health = client.get("/healthz").json()
    assert (health["brain_adapter"], health["brain_model"]) == ("codex", "gpt-6.2-astra")
    with client.websocket_connect(
        "/ws/audio", headers={"Authorization": "Bearer owner-secret"}
    ) as ws:
        initial = ws.receive_json()
        assert (initial["brain_adapter"], initial["brain_effort"]) == ("codex", "medium")
        assert ws.receive_json()["type"] == "task_ledger"
        ws.send_json({"type": "runtime_override", "brain_adapter": "agy"})
        updated = ws.receive_json()
        assert (updated["brain_adapter"], updated["brain_effort"]) == ("agy", "high")
        assert updated["brain_model"] == "gemini-4-hydrogen"
        ws.send_json({"type": "runtime_override", "brain_model": "gemini-4-neon"})
        assert ws.receive_json()["brain_model"] == "gemini-4-neon"
        ws.send_json({"type": "runtime_override", "live_thinking_level": "HIGH"})
        updated = ws.receive_json()
        assert (updated["live_thinking_level"], updated["brain_effort"]) == ("HIGH", "high")
        ws.send_json(
            {
                "type": "runtime_override",
                "brain_adapter": "codex",
                "brain_model": "gpt-6-luna",
                "brain_effort": "low",
            }
        )
        updated = ws.receive_json()
        assert (updated["brain_model"], updated["brain_effort"]) == ("gpt-6-luna", "low")
        assert updated["live_thinking_level"] == "HIGH"


def test_healthz_console_routes_and_auth_boundaries(tmp_path: Path) -> None:
    client = _make_client(tmp_path)

    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.json()["agent"] == "Poko"
    assert r.json()["console_mounted"] is True

    # Console HTML and AudioWorklet assets must be served.
    assert client.get("/").status_code == 200
    worklet_resp = client.get("/static/worklet.js")
    assert worklet_resp.status_code == 200
    assert "PokoAudioProcessor" in worklet_resp.text

    # Unauthenticated status and WS are rejected.
    assert client.get("/api/status").status_code == 401
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect("/ws/audio"):
            pass
    assert exc_info.value.code == WS_CLOSE_UNAUTHORIZED

    # Query-string credentials MUST NOT be accepted (prevents token leakage in access logs).
    with pytest.raises(WebSocketDisconnect) as qs_exc:
        with client.websocket_connect("/ws/audio?token=sat-secret"):
            pass
    assert qs_exc.value.code == WS_CLOSE_UNAUTHORIZED

    # Owner login sets HttpOnly session cookie.
    assert client.post("/api/login", json={"token": "wrong"}).status_code == 401
    login_resp = client.post("/api/login", json={"token": "owner-secret"})
    assert login_resp.status_code == 200
    assert login_resp.json()["caller_role"] == "owner"

    status_resp = client.get("/api/status")
    assert status_resp.status_code == 200
    assert status_resp.json()["caller_role"] == "owner"


def test_auth_fails_closed_when_tokens_missing_and_guards_insecure_dev_mode(tmp_path: Path) -> None:
    # Satellite-only config must NOT allow owner login with arbitrary token.
    sat_only = _make_client(tmp_path / "sat", owner_token="", satellite_token="sat-secret")
    assert sat_only.post("/api/login", json={"token": "anything"}).status_code == 503
    assert sat_only.get("/api/status").status_code == 401

    # Both tokens empty on default 0.0.0.0 must fail closed.
    empty_all = _make_client(tmp_path / "empty", owner_token="", satellite_token="")
    assert empty_all.get("/api/status").status_code == 401
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with empty_all.websocket_connect("/ws/audio"):
            pass
    assert exc_info.value.code == WS_CLOSE_UNAUTHORIZED

    # Insecure dev mode MUST be rejected on non-loopback host.
    with pytest.raises(ValueError, match="loopback"):
        _make_client(
            tmp_path / "bad-dev",
            owner_token="",
            satellite_token="",
            host="0.0.0.0",
            insecure_dev_mode=True,
        )

    # Explicit loopback insecure dev mode grants owner for local dev.
    loopback_dev = _make_client(
        tmp_path / "ok-dev",
        owner_token="",
        satellite_token="",
        host="127.0.0.1",
        insecure_dev_mode=True,
    )
    assert loopback_dev.get("/api/status").json()["caller_role"] == "owner"

    # Cross-origin browser WebSocket MUST be rejected even in loopback insecure dev mode.
    with pytest.raises(WebSocketDisconnect) as xorig_dev:
        with loopback_dev.websocket_connect(
            "/ws/audio",
            headers={"Origin": "https://evil.example"},
        ):
            pass
    assert xorig_dev.value.code == WS_CLOSE_UNAUTHORIZED


def test_ws_origin_validation_blocks_cross_origin_cookie_and_allows_same_origin(
    tmp_path: Path,
) -> None:
    client = _make_client(tmp_path)
    assert client.post("/api/login", json={"token": "owner-secret"}).status_code == 200

    # Cross-origin browser WS carrying owner cookie MUST be rejected.
    with pytest.raises(WebSocketDisconnect) as xorig:
        with client.websocket_connect(
            "/ws/audio",
            headers={"Origin": "https://evil.example"},
        ):
            pass
    assert xorig.value.code == WS_CLOSE_UNAUTHORIZED

    # Same-origin browser WS carrying owner cookie succeeds.
    with client.websocket_connect(
        "/ws/audio",
        headers={"Origin": "http://testserver"},
    ) as ws:
        initial = ws.receive_json()
        assert initial["caller_role"] == "owner"


def test_ws_audio_header_auth_and_barge_in_flush(tmp_path: Path) -> None:
    client = _make_client(tmp_path)

    with client.websocket_connect(
        "/ws/audio",
        headers={"Authorization": "Bearer sat-secret"},
    ) as ws:
        initial = ws.receive_json()
        assert initial["type"] == "state"
        assert initial["caller_role"] == "guest"
        ledger_init = ws.receive_json()
        assert ledger_init["type"] == "task_ledger"

        ws.send_json({"type": "hello", "satellite_id": "living-room-pi", "mode": "woke"})
        awake_state = ws.receive_json()
        assert awake_state["awake"] is True

        # Send a loud 20ms PCM16 input frame (640 bytes, RMS > threshold).
        loud_pcm = b"\xe8\x03" * (INPUT_FRAME_BYTES // 2)
        frame = AudioFrame(
            kind=FRAME_KIND_CLIENT_PCM16K,
            stream_epoch=0,
            seq=0,
            sample_pos=0,
            pcm=loud_pcm,
        )
        ws.send_bytes(encode_audio_frame(frame))
        mic_state = ws.receive_json()
        assert mic_state["mic_active"] is True

        # Trigger barge-in -> immediate flush with incremented epoch.
        ws.send_json({"type": "barge_in", "played_sample_pos": 4800})
        flush_msg = ws.receive_json()
        assert flush_msg["type"] == "flush"
        assert flush_msg["stream_epoch"] == 1
        post_state = ws.receive_json()
        assert post_state["stream_epoch"] == 1
        assert post_state["played_sample_pos"] == 4800


@pytest.mark.parametrize(
    "bad_bytes",
    [
        b"\x01\x00",  # truncated header
        encode_audio_frame(  # empty PCM payload
            AudioFrame(kind=FRAME_KIND_CLIENT_PCM16K, stream_epoch=0, seq=0, sample_pos=0, pcm=b"")
        ),
        encode_audio_frame(  # wrong direction (server output frame sent by client)
            AudioFrame(
                kind=FRAME_KIND_SERVER_PCM24K,
                stream_epoch=0,
                seq=0,
                sample_pos=0,
                pcm=b"\x00" * OUTPUT_FRAME_BYTES,
            )
        ),
    ],
)
def test_ws_audio_rejects_invalid_binary_frames_with_protocol_error(
    tmp_path: Path,
    bad_bytes: bytes,
) -> None:
    client = _make_client(tmp_path)
    with client.websocket_connect(
        "/ws/audio",
        headers={"Authorization": "Bearer sat-secret"},
    ) as ws:
        ws.receive_json()  # initial state
        ws.receive_json()  # initial task_ledger
        ws.send_bytes(bad_bytes)
        with pytest.raises(WebSocketDisconnect) as exc_info:
            ws.receive_json()
        assert exc_info.value.code == WS_CLOSE_PROTOCOL_ERROR


@pytest.mark.parametrize(
    "bad_text",
    [
        "{not-json",
        '{"type": "unknown_cmd"}',
        '{"type": "playback_ack", "stream_epoch": -1, "played_sample_pos": 0}',
    ],
)
def test_ws_audio_rejects_malformed_control_messages_with_protocol_error(
    tmp_path: Path,
    bad_text: str,
) -> None:
    client = _make_client(tmp_path)
    with client.websocket_connect(
        "/ws/audio",
        headers={"Authorization": "Bearer sat-secret"},
    ) as ws:
        ws.receive_json()  # initial state
        ws.receive_json()  # initial task_ledger
        ws.send_text(bad_text)
        with pytest.raises(WebSocketDisconnect) as exc_info:
            ws.receive_json()
        assert exc_info.value.code == WS_CLOSE_PROTOCOL_ERROR
