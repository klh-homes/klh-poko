"""L2 Contract tests for FastAPI auth, /healthz, and /ws/audio 20ms PCM + flush protocol."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from klh_poko.audio.protocol import (
    FRAME_KIND_CLIENT_PCM16K,
    INPUT_FRAME_BYTES,
    AudioFrame,
    encode_audio_frame,
)
from klh_poko.config import ServerSettings
from klh_poko.main import create_app


def _make_client(tmp_path: Path) -> TestClient:
    repo_persona = Path(__file__).resolve().parents[2] / "persona"
    settings = ServerSettings(
        poko_persona_dir=repo_persona,
        poko_workspace_runtime_dir=tmp_path / "ws",
        poko_owner_token="owner-secret",
        poko_satellite_token="sat-secret",
    )
    app = create_app(settings=settings)
    return TestClient(app)


def test_healthz_and_auth_boundaries(tmp_path: Path) -> None:
    client = _make_client(tmp_path)

    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.json()["agent"] == "Poko"

    # Unauthenticated status and WS are rejected.
    assert client.get("/api/status").status_code == 401
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect("/ws/audio"):
            pass
    assert exc_info.value.code == 4401

    # Owner login sets HttpOnly session cookie.
    login_resp = client.post("/api/login", json={"token": "owner-secret"})
    assert login_resp.status_code == 200
    assert login_resp.json()["caller_role"] == "owner"

    status_resp = client.get("/api/status")
    assert status_resp.status_code == 200
    assert status_resp.json()["caller_role"] == "owner"


def test_ws_audio_owner_and_guest_roles_plus_barge_in_flush(tmp_path: Path) -> None:
    client = _make_client(tmp_path)

    # Satellite token connects as guest.
    with client.websocket_connect("/ws/audio?token=sat-secret") as ws:
        initial = ws.receive_json()
        assert initial["type"] == "state"
        assert initial["caller_role"] == "guest"

        ws.send_json({"type": "hello", "satellite_id": "living-room-pi", "mode": "woke"})
        awake_state = ws.receive_json()
        assert awake_state["awake"] is True

        # Send a valid 20ms PCM16 frame.
        frame = AudioFrame(
            kind=FRAME_KIND_CLIENT_PCM16K,
            stream_epoch=0,
            seq=0,
            sample_pos=0,
            pcm=b"\x00" * INPUT_FRAME_BYTES,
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
