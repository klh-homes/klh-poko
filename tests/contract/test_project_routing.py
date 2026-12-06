"""Two simulated Gemini projects through real wake, reconnect, sleep and WS entry points."""

import asyncio
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_live_bridge_contract import (
    REPO_PERSONA,
    ScriptedFakeLiveAdapter,
    _FakeAcpLauncher,
    _FakeHomeExecutor,
    _RecordingTransport,
    _wait_for,
)

from klh_poko import main
from klh_poko.acp.manager import AcpBrainManager
from klh_poko.audio.protocol import RuntimeOverrideMessage
from klh_poko.config import ServerSettings, load_persona
from klh_poko.conversation.bridge import ConversationBridge
from klh_poko.conversation.ledger import TaskLedger
from klh_poko.live import routing
from klh_poko.live.base import (
    GoAwayEvent,
    LiveSessionConfig,
    SessionResumptionEvent,
    ToolCallEvent,
    TranscriptDeltaEvent,
    UsageEvent,
)
from klh_poko.live.projects import ProjectLedger, ProjectUsage
from klh_poko.live.routing import ProjectRoute


class Projects:
    def __init__(self) -> None:
        self.handshakes: list[tuple[str, str | None]] = []
        self.adapters: list[ScriptedFakeLiveAdapter] = []
        self.failures: dict[str, list[str]] = {}

    def make(self, alias: str) -> ScriptedFakeLiveAdapter:
        projects = self

        class FakeGemini(ScriptedFakeLiveAdapter):
            async def connect(self, config: LiveSessionConfig) -> None:
                projects.handshakes.append((alias, config.resumption_handle))
                failures = projects.failures.get(alias, [])
                if failures:
                    raise RuntimeError(failures.pop(0))
                await super().connect(config)

        adapter = FakeGemini(len(self.adapters))
        self.adapters.append(adapter)
        return adapter


def test_configured_server_counts_usage_and_routes_next_wake(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    projects = Projects()

    def adapter(*, api_key: str):
        return projects.make({"fake-a": "primary", "fake-b": "secondary"}[api_key])

    monkeypatch.setattr(main, "GeminiLiveAdapter", adapter)
    settings = ServerSettings(
        poko_persona_dir=REPO_PERSONA,
        poko_state_dir=tmp_path,
        poko_owner_token="owner",
        poko_satellite_token="room",
        gemini_api_key="fake-a",
        gemini_secondary_api_key="fake-b",
    )
    auth = {"Authorization": "Bearer owner"}
    with TestClient(main.create_app(settings)) as client:
        assert client.get("/healthz").json()["live_configured"]
        assert (
            "gemini_project_usage"
            not in client.get("/api/status", headers={"Authorization": "Bearer room"}).json()
        )
        assert client.get("/api/gemini-usage").status_code == 401
        assert (
            client.get("/api/gemini-usage", headers={"Authorization": "Bearer room"}).status_code
            == 403
        )
        before = client.get("/api/gemini-usage", headers=auth)
        assert before.headers["cache-control"] == "no-store"
        assert set(before.json()["projects"]) == {"primary", "secondary"}
        assert not projects.handshakes
        with client.websocket_connect("/ws/audio", headers=auth) as ws:
            assert not ws.receive_json()["awake"]
            assert ws.receive_json()["type"] == "task_ledger"
            ws.send_json({"type": "hello", "mode": "standby", "satellite_id": "room"})
            assert not ws.receive_json()["awake"] and not projects.handshakes
            ws.send_json({"type": "wake_detected"})
            assert ws.receive_json()["awake"]
            assert projects.handshakes == [("primary", None)]
            first = projects.adapters[0]
            assert client.portal is not None
            for _ in range(2):
                client.portal.call(first.push, UsageEvent(5000, 0, True))
            client.portal.call(first.push, TranscriptDeltaEvent("assistant", "fence", True))
            assert ws.receive_json()["text"] == "fence"
            ws.send_json({"type": "sleep"})
            while ws.receive_json()["type"] != "sleep_notice":
                pass
            saved = client.get("/api/status", headers=auth).json()["gemini_project_usage"]
            assert saved["primary"] == {"actual": 5000, "estimated": 0, "reserved": 0}
            for _ in range(3):
                stats = client.get("/api/gemini-usage", headers=auth).json()
                assert stats["projects"] == saved
                assert len(stats["month"]) == 7
            assert projects.handshakes == [("primary", None)]
            ws.send_json({"type": "wake_detected"})
            assert ws.receive_json()["awake"]
            assert projects.handshakes[-1] == ("secondary", None)
    # Existing one-key config and factory still work without a usage database.
    legacy = settings.model_copy(
        update={"gemini_secondary_api_key": "", "poko_state_dir": tmp_path / "legacy"}
    )
    with (
        TestClient(main.create_app(legacy)) as client,
        client.websocket_connect("/ws/audio", headers=auth) as ws,
    ):
        assert client.get("/api/gemini-usage", headers=auth).json()["projects"] == {}
        ws.receive_json()
        ws.receive_json()
        ws.send_json({"type": "hello"})
        assert ws.receive_json()["awake"]
        assert projects.handshakes[-1] == ("primary", None)
    assert not (tmp_path / "legacy" / "gemini-usage.sqlite3").exists()


async def test_project_affinity_resume_stale_handle_and_no_replay_on_failover(
    tmp_path: Path,
) -> None:
    projects = Projects()
    transport = _RecordingTransport()
    home = _FakeHomeExecutor()
    brain = AcpBrainManager(
        launchers={"agy": _FakeAcpLauncher()}, workspace_dir=tmp_path, mcp_servers={}
    )
    with closing(ProjectLedger(tmp_path / "usage.db", ["a", "b"])) as usage:
        bridge = ConversationBridge(
            conversation_id="room",
            caller_role="owner",
            persona=load_persona(REPO_PERSONA, env={}),
            ledger=TaskLedger(),
            transport=transport,
            project_route=ProjectRoute(usage, projects.make),
            brain_manager=brain,
            home_executor=home,
        )
        await bridge.start()
        try:
            await bridge.wake()
            original = projects.adapters[0]
            original.push(SessionResumptionEvent(handle="A1", resumable=True))
            original.push(GoAwayEvent())
            await _wait_for(lambda: len(projects.handshakes) == 2 and not bridge._reconnecting)
            assert projects.handshakes[-1] == ("a", "A1")
            resumed = projects.adapters[-1]
            projects.failures["a"] = ["invalid resume handle"]
            resumed.push(SessionResumptionEvent(handle="stale", resumable=True))
            resumed.push(GoAwayEvent())
            await _wait_for(lambda: len(projects.handshakes) == 4 and not bridge._reconnecting)
            assert projects.handshakes[-2:] == [("a", "stale"), ("a", None)]

            active = projects.adapters[-1]
            active.push(TranscriptDeltaEvent("user", "客廳的燈", True))
            active.push(ToolCallEvent("old-home-id", "home_control", {"target": "light.room"}))
            active.push(
                ToolCallEvent("old-acp-id", "delegate_task", {"task": "MODE:SLOW check status"})
            )
            await _wait_for(
                lambda: (
                    len(home.calls) == 1
                    and any(r["result"].get("status") == "accepted" for r in active.tool_responses)
                )
            )
            active.push(SessionResumptionEvent(handle="A2", resumable=True))
            projects.failures["a"] = ["429 quota; fake-sensitive-key"]
            active.push(GoAwayEvent())
            await _wait_for(lambda: len(projects.handshakes) == 6 and not bridge._reconnecting)
            assert projects.handshakes[-2:] == [("a", "A2"), ("b", None)]
            fresh = projects.adapters[-1]
            assert any("客廳的燈" in s and "MODE:SLOW" in s for s in fresh.text_contexts)
            # Reconnect context cannot authorize repeating a device change.
            fresh.push(ToolCallEvent("repeat-id", "home_control", {"target": "light.room"}))
            await _wait_for(lambda: any(r["call_id"] == "repeat-id" for r in fresh.tool_responses))
            assert len(home.calls) == 1
            await _wait_for(
                lambda: any(
                    "[Background task (MODE:SLOW check status) finished]" in s
                    for s in fresh.text_contexts
                )
            )
            assert len(bridge._ledger.list_for_conversation("room")) == 1
            assert all(
                r["call_id"] not in {"old-home-id", "old-acp-id"} for r in fresh.tool_responses
            )
            assert "fake-sensitive-key" not in str(transport.texts)
            fresh.push(TranscriptDeltaEvent("user", "新的指令", True))
            fresh.push(ToolCallEvent("new-id", "home_control", {"target": "light.other"}))
            await _wait_for(lambda: len(home.calls) == 2)
            await bridge.apply_runtime_override(RuntimeOverrideMessage(simulated_role="guest"))
            assert projects.handshakes[-1] == ("b", None)
            guest_config = projects.adapters[-1].config
            assert guest_config and "Current caller role: guest" in guest_config.system_instruction
            assert all("客廳的燈" not in text for text in projects.adapters[-1].text_contexts)
        finally:
            await bridge.close()


async def test_both_projects_unavailable_releases_reservations_and_returns_to_sleep(
    tmp_path: Path,
) -> None:
    projects = Projects()
    projects.failures = {"a": ["401 fake-sensitive-key"], "b": ["429 fake-sensitive-key"]}
    transport = _RecordingTransport()
    with closing(ProjectLedger(tmp_path / "usage.db", ["a", "b"])) as usage:
        bridge = ConversationBridge(
            conversation_id="room",
            caller_role="guest",
            persona=load_persona(REPO_PERSONA, env={}),
            ledger=TaskLedger(),
            transport=transport,
            project_route=ProjectRoute(usage, projects.make),
        )
        await bridge.start()
        try:
            await bridge.wake()
            await bridge.wake()
            assert not bridge.coordinator.awake
            assert projects.handshakes == [("a", None), ("b", None)]
            assert all(
                v.actual == v.estimated == v.reserved == 0 for v in usage.snapshot().values()
            )
            assert "暫時無法連線" in str(transport.texts)
            assert "fake-sensitive-key" not in str(transport.texts)
        finally:
            await bridge.close()


async def test_stalled_initial_handshake_releases_project_before_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Stalled(ScriptedFakeLiveAdapter):
        async def connect(self, config: LiveSessionConfig) -> None:
            await asyncio.Event().wait()

    stalled = Stalled(0)
    backup = ScriptedFakeLiveAdapter(1)
    monkeypatch.setattr(routing, "HANDSHAKE_TIMEOUT_SECONDS", 0.02)
    with closing(ProjectLedger(tmp_path / "usage.db", ["a", "b"])) as usage:
        bridge = ConversationBridge(
            conversation_id="room",
            caller_role="owner",
            persona=load_persona(REPO_PERSONA, env={}),
            ledger=TaskLedger(),
            transport=_RecordingTransport(),
            project_route=ProjectRoute(usage, {"a": stalled, "b": backup}.__getitem__),
            max_reconnect_attempts=1,
        )
        await bridge.start()
        try:
            async with asyncio.timeout(2):
                await bridge.wake()
            assert stalled.closed and backup.config and backup.config.resumption_handle is None
            assert usage.snapshot()["a"] == ProjectUsage(0, 0, 0)
        finally:
            await bridge.close()
