"""L2 Contract tests for FastAPI auth, console routes, and /ws/audio strict framing."""

from __future__ import annotations

import json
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
from klh_poko.main import (
    WS_CLOSE_PROTOCOL_ERROR,
    WS_CLOSE_SUPERSEDED,
    WS_CLOSE_UNAUTHORIZED,
    create_app,
)


def _make_client(
    tmp_path: Path,
    *,
    owner_token: str = "owner-secret",
    satellite_token: str = "sat-secret",
    host: str = "0.0.0.0",
    insecure_dev_mode: bool = False,
    allowed_origins: list[str] | None = None,
) -> TestClient:
    repo_persona = Path(__file__).resolve().parents[2] / "persona"
    settings = ServerSettings(
        poko_host=host,
        poko_persona_dir=repo_persona,
        poko_state_dir=tmp_path,
        poko_workspace_runtime_dir=tmp_path / "ws",
        poko_owner_token=owner_token,
        poko_satellite_token=satellite_token,
        poko_insecure_dev_mode=insecure_dev_mode,
        poko_allowed_origins=allowed_origins or [],
    )
    app = create_app(settings=settings)
    return TestClient(app)


def test_codex_default_and_switch_back_to_agy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("POKO_BRAIN_ADAPTER", "codex")
    client = _make_client(tmp_path)
    health = client.get("/healthz").json()
    assert (health["brain_adapter"], health["brain_model"]) == ("codex", "gpt-6.1-terra")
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

    # Console HTML and AudioWorklet assets must be served with revalidation headers.
    index_resp = client.get("/")
    assert index_resp.status_code == 200
    assert index_resp.headers["cache-control"] == "no-cache"
    worklet_resp = client.get("/static/worklet.js")
    assert worklet_resp.status_code == 200
    assert worklet_resp.headers["cache-control"] == "no-cache"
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
    assert status_resp.headers["cache-control"] == "no-store"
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


@pytest.mark.parametrize("loopback_dev", [False, True])
def test_satellite_has_owner_voice_access_and_cannot_simulate_roles(
    tmp_path: Path, loopback_dev: bool
) -> None:
    headers = {"Authorization": "Bearer sat-secret"}
    with _make_client(tmp_path, host="127.0.0.1", insecure_dev_mode=loopback_dev) as client:
        with client.websocket_connect("/ws/audio", headers=headers) as ws:
            assert ws.receive_json()["caller_role"] == "owner"
            assert ws.receive_json()["type"] == "task_ledger"
            ws.send_json({"type": "runtime_override", "simulated_role": "guest"})
            ws.send_json({"type": "runtime_override", "live_thinking_level": "HIGH"})
            state = ws.receive_json()
            assert (state["caller_role"], state["live_thinking_level"]) == ("owner", "HIGH")
        status = client.get("/api/status", headers=headers).json()
        assert status["caller_role"] == "owner"
        assert "gemini_project_usage" not in status
        for path in ("/api/turn-timings", "/api/room-arbitration", "/api/gemini-usage"):
            assert client.get(path, headers=headers).status_code == 403
        assert client.post("/api/login", json={"token": "sat-secret"}).status_code == 401


def test_console_owner_can_simulate_guest_and_return_to_owner(tmp_path: Path) -> None:
    with _make_client(tmp_path) as client:
        assert client.post("/api/login", json={"token": "owner-secret"}).status_code == 200
        with client.websocket_connect("/ws/audio") as ws:
            assert ws.receive_json()["caller_role"] == "owner"
            assert ws.receive_json()["type"] == "task_ledger"
            for role in ("guest", "owner"):
                ws.send_json({"type": "runtime_override", "simulated_role": role})
                assert ws.receive_json()["caller_role"] == role


def test_ws_audio_header_auth_and_barge_in_flush(tmp_path: Path) -> None:
    client = _make_client(tmp_path)

    with client.websocket_connect(
        "/ws/audio",
        headers={"Authorization": "Bearer sat-secret"},
    ) as ws:
        initial = ws.receive_json()
        assert initial["type"] == "state"
        assert initial["caller_role"] == "owner"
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


def test_turn_timings_requires_authenticated_owner_even_in_dev_mode(tmp_path: Path) -> None:
    client = _make_client(tmp_path, host="127.0.0.1", insecure_dev_mode=True)
    path = "/api/turn-timings"
    assert client.get(path).status_code == 401
    assert client.get(path, headers={"Authorization": "Bearer sat-secret"}).status_code == 403
    response = client.get(path, headers={"Authorization": "Bearer owner-secret"})
    assert response.status_code == 200
    assert response.json() == {"recent": []}
    assert response.headers["cache-control"] == "no-store"
    assert client.post("/api/login", json={"token": "owner-secret"}).is_success
    assert client.get(path).is_success


def test_calibration_requires_an_authenticated_owner_and_same_origin(tmp_path: Path) -> None:
    api = "/api/room-arbitration"
    for dev in (False, True):
        client = _make_client(tmp_path, host="127.0.0.1", insecure_dev_mode=dev)
        for method in ("GET", "PUT", "DELETE"):
            assert client.request(method, api).status_code == 401
            guest = client.request(method, api, headers={"Authorization": "Bearer sat-secret"})
            assert guest.status_code == 403
        client.cookies.set("poko_session", "unissued")
        assert client.get(api).status_code == 401
        client.cookies.clear()
        assert client.post("/api/login", json={"token": "owner-secret"}).is_success
        result = client.get(api)
        assert result.is_success and result.headers["cache-control"] == "no-store"
        for method in ("PUT", "DELETE"):
            for headers in ({}, {"Origin": "https://other.invalid"}, {"Origin": "null"}):
                denied = client.request(
                    method, api, json=result.json()["settings"], headers=headers
                )
                assert denied.status_code == 403
        same_origin = {"Origin": "http://testserver"}
        assert client.put(api, json=result.json()["settings"], headers=same_origin).is_success
        assert client.delete(api, headers=same_origin).is_success


def test_calibration_validation_persistence_and_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = "/api/room-arbitration"
    owner = {"Authorization": "Bearer owner-secret"}
    monkeypatch.setenv("POKO_WAKE_WINDOW_MS", "210")
    client = _make_client(tmp_path)
    defaults = {
        "window_ms": 210,
        "max_lag_ms": 160,
        "min_correlation": 0.94,
        "required_bands": 3,
        "min_variation_db": 3,
    }
    assert client.get(api, headers=owner).json() == {
        "settings": defaults,
        "defaults": defaults,
        "recent": [],
    }
    changed = defaults | {"required_bands": 4}
    assert client.put(api, json=changed, headers=owner).json()["settings"] == changed
    path = tmp_path / "room-arbitration.json"
    assert path.read_text() == '{"required_bands":4}'
    for delta in (
        {"window_ms": -1},
        {"window_ms": 1001},
        {"window_ms": True},
        {"max_lag_ms": 21},
        {"max_lag_ms": 340},
        {"min_correlation": 0.49},
        {"min_correlation": 1.01},
        {"required_bands": 0},
        {"required_bands": 5},
        {"min_variation_db": 0},
        {"min_variation_db": 33},
        {"unknown": 2},
    ):
        assert client.put(api, headers=owner, json=defaults | delta).status_code == 422
    assert client.put(api, headers=owner, json={"window_ms": 0}).status_code == 422
    for bad in ("NaN", "Infinity", "-Infinity", "1e999", "null", "false"):
        payload = json.dumps(defaults).replace("0.94", bad)
        assert client.put(api, headers=owner, content=payload).status_code == 422
    assert client.get(api, headers=owner).json()["settings"] == changed

    with monkeypatch.context() as failure:

        def fail_replace(*args: object) -> None:
            raise OSError("disk full")

        failure.setattr(Path, "replace", fail_replace)
        assert client.put(api, json=changed | {"window_ms": 0}, headers=owner).status_code == 503
    assert [f.name for f in tmp_path.iterdir() if f.is_file()] == [path.name]
    assert client.get(api, headers=owner).json()["settings"] == changed

    monkeypatch.setenv("POKO_WAKE_WINDOW_MS", "250")
    restarted = _make_client(tmp_path)
    assert restarted.get(api, headers=owner).json()["settings"] == changed | {"window_ms": 250}
    disabled = changed | {"window_ms": 0}
    assert restarted.put(api, headers=owner, json=disabled).json()["settings"] == disabled
    assert _make_client(tmp_path).get(api, headers=owner).json()["settings"] == disabled
    assert restarted.delete(api, headers=owner).json()["settings"] == defaults | {"window_ms": 250}
    assert not path.exists()
    path.write_text("invalid")
    assert _make_client(tmp_path).get(api, headers=owner).json()["settings"] == defaults | {
        "window_ms": 250
    }


def test_allowed_origins_apply_to_login_and_owner_mutations(tmp_path: Path) -> None:
    allowed = "https://poko.example"
    client = _make_client(tmp_path, allowed_origins=[allowed])
    assert (
        client.post(
            "/api/login",
            json={"token": "owner-secret"},
            headers={"Origin": "https://evil.example"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/login",
            json={"token": "owner-secret"},
            headers={"Origin": allowed},
        ).status_code
        == 200
    )
    settings = client.get("/api/room-arbitration").json()["settings"]
    assert (
        client.put(
            "/api/room-arbitration",
            json=settings,
            headers={"Origin": allowed},
        ).status_code
        == 200
    )
    assert (
        client.put(
            "/api/room-arbitration",
            json=settings,
            headers={"Origin": "https://evil.example"},
        ).status_code
        == 403
    )


def test_timer_device_reconnect_supersedes_same_credential_and_blocks_cross_credential(
    tmp_path: Path,
) -> None:
    client = _make_client(tmp_path)
    owner_headers = {"Authorization": "Bearer owner-secret"}
    sat_headers = {"Authorization": "Bearer sat-secret"}
    hello = {
        "type": "hello",
        "satellite_id": "web-tab-1",
        "mode": "woke",
        "local_timers": True,
    }

    with client.websocket_connect("/ws/audio", headers=owner_headers) as ws1:
        ws1.receive_json()  # initial state
        ws1.receive_json()  # initial task_ledger
        ws1.send_json(hello)
        assert ws1.receive_json()["type"] == "timer_schedule"
        assert ws1.receive_json()["awake"] is True

        # Different credential must not supersede an active owner timer device.
        with client.websocket_connect("/ws/audio", headers=sat_headers) as ws_sat:
            ws_sat.receive_json()
            ws_sat.receive_json()
            ws_sat.send_json(hello)
            with pytest.raises(WebSocketDisconnect) as cross_exc:
                ws_sat.receive_json()
            assert cross_exc.value.code == WS_CLOSE_PROTOCOL_ERROR

        # Same credential reconnecting supersedes the stale socket cleanly.
        with client.websocket_connect("/ws/audio", headers=owner_headers) as ws2:
            ws2.receive_json()
            ws2.receive_json()
            ws2.send_json(hello)
            assert ws2.receive_json()["type"] == "timer_schedule"
            assert ws2.receive_json()["awake"] is True

            with pytest.raises(WebSocketDisconnect) as superseded_exc:
                ws1.receive_json()
            assert superseded_exc.value.code == WS_CLOSE_SUPERSEDED

            # Stale ws1 cleanup must not unregister ws2 from connected_timer_devices.
            with client.websocket_connect("/ws/audio", headers=sat_headers) as ws_sat2:
                ws_sat2.receive_json()
                ws_sat2.receive_json()
                ws_sat2.send_json(hello)
                with pytest.raises(WebSocketDisconnect) as still_owned_exc:
                    ws_sat2.receive_json()
                assert still_owned_exc.value.code == WS_CLOSE_PROTOCOL_ERROR
