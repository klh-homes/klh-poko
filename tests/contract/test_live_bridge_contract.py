"""L2 End-to-End Contract tests for ConversationBridge (Live <-> real ACP child process).

Proves the Phase 1 milestone:
1. Delegate a slow background ACP job while continuing to converse.
2. Handle a second spoken command (allowlisted HA fast tool + ordinary barge-in flush)
   while the ACP job runs without killing it.
3. Survive a non-resumable Live ``GoAway`` reconnect without re-dispatching the job.
4. Deliver the completed ACP result via fresh context once the listener goes idle,
   and mark it ``spoken`` only after generation + playback ACK complete.
"""

from __future__ import annotations

import asyncio
import json
import random
import sys
from collections.abc import AsyncIterator
from contextlib import ExitStack
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from klh_poko.acp.manager import AcpBrainManager, AcpLauncher, SpawnSpec
from klh_poko.audio.protocol import (
    FRAME_KIND_CLIENT_PCM16K,
    INPUT_FRAME_BYTES,
    OUTPUT_FRAME_BYTES,
    AudioFrame,
    RuntimeOverrideMessage,
    decode_audio_frame,
    encode_audio_frame,
)
from klh_poko.config import McpServerEntry, PersonaConfig, ServerSettings, load_persona
from klh_poko.conversation.bridge import ConversationBridge
from klh_poko.conversation.ledger import CallerRole, TaskLedger
from klh_poko.live.base import (
    AudioDeltaEvent,
    GoAwayEvent,
    LiveEvent,
    LiveSessionConfig,
    LiveVoiceAdapter,
    ModelIdleEvent,
    SchedulingMode,
    SessionResumptionEvent,
    ToolCallCancellationEvent,
    ToolCallEvent,
    ToolDeclaration,
    TranscriptDeltaEvent,
)
from klh_poko.main import create_app

FAKE_AGENT_SCRIPT = Path(__file__).resolve().parents[1] / "fixtures" / "fake_acp_agent.py"
REPO_PERSONA = Path(__file__).resolve().parents[2] / "persona"


class _FakeAcpLauncher(AcpLauncher):
    def __init__(self, adapter_id: str = "agy", effort_id: str = "thought_level") -> None:
        self._id = adapter_id
        self._effort_id = effort_id

    @property
    def adapter_id(self) -> str:
        return self._id

    def build_spawn_spec(
        self,
        *,
        workspace_dir: Path,
        mcp_servers: dict[str, McpServerEntry],
    ) -> SpawnSpec:
        return SpawnSpec(
            command=[sys.executable, "-u", str(FAKE_AGENT_SCRIPT), self._effort_id],
            env={"PATH": ""},
            cwd=workspace_dir,
        )

    def translate_mcp_servers(self, mcp_servers: dict[str, McpServerEntry]) -> list[dict[str, Any]]:
        return []


class ScriptedFakeLiveAdapter(LiveVoiceAdapter):
    """In-memory bidirectional Live adapter for deterministic L2 tests."""

    def __init__(self, instance_id: int) -> None:
        self.instance_id = instance_id
        self.config: LiveSessionConfig | None = None
        self.audio_in: list[bytes] = []
        self.text_contexts: list[str] = []
        self.tool_responses: list[dict[str, Any]] = []
        self.closed = False
        self._queue: asyncio.Queue[LiveEvent | None] = asyncio.Queue()

    @property
    def provider_name(self) -> str:
        return "fake-gemini"

    async def connect(self, config: LiveSessionConfig) -> None:
        self.config = config

    async def send_audio(self, pcm16k: bytes) -> None:
        self.audio_in.append(pcm16k)

    async def send_text_context(self, text: str, *, end_of_turn: bool = True) -> None:
        self.text_contexts.append(text)

    async def send_tool_response(
        self,
        *,
        call_id: str,
        name: str,
        result: dict[str, Any],
        scheduling: SchedulingMode = "WHEN_IDLE",
        will_continue: bool | None = None,
    ) -> None:
        self.tool_responses.append(
            {
                "call_id": call_id,
                "name": name,
                "result": result,
                "scheduling": scheduling,
                "will_continue": will_continue,
            }
        )

    def push(self, event: LiveEvent) -> None:
        self._queue.put_nowait(event)

    async def events(self) -> AsyncIterator[LiveEvent]:
        while True:
            item = await self._queue.get()
            if item is None:
                return
            yield item

    async def close(self) -> None:
        self.closed = True
        self._queue.put_nowait(None)


class _RecordingTransport:
    def __init__(self) -> None:
        self.binaries: list[bytes] = []
        self.texts: list[dict[str, Any]] = []

    async def send_binary(self, data: bytes) -> None:
        self.binaries.append(data)

    async def send_text(self, text: str) -> None:
        self.texts.append(json.loads(text))


class _FakeHomeExecutor:
    def __init__(self) -> None:
        self.calls: list[tuple[dict[str, Any], CallerRole]] = []

    async def execute_home_control(
        self,
        args: dict[str, Any],
        *,
        config: PersonaConfig,
        caller_role: CallerRole,
    ) -> dict[str, Any]:
        self.calls.append((args, caller_role))
        return {"ok": True, "entity_id": "light.living_room", "service": "light.turn_off"}


async def _wait_for(predicate: Any, *, max_seconds: float = 5.0) -> None:
    async with asyncio.timeout(max_seconds):
        while not predicate():  # noqa: ASYNC110
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("caller_role", ["owner", "guest"])
async def test_phase1_milestone_second_command_reconnect_and_idle_delivery(
    tmp_path: Path, caller_role: CallerRole
) -> None:
    persona = load_persona(REPO_PERSONA, env={})
    ledger = TaskLedger()
    transport = _RecordingTransport()
    home = _FakeHomeExecutor()
    adapters: list[ScriptedFakeLiveAdapter] = []

    def make_live() -> LiveVoiceAdapter:
        inst = ScriptedFakeLiveAdapter(len(adapters) + 1)
        adapters.append(inst)
        return inst

    brain = AcpBrainManager(
        launchers={"agy": _FakeAcpLauncher("agy", "thought_level")},
        workspace_dir=tmp_path,
        mcp_servers={},
    )
    bridge = ConversationBridge(
        conversation_id="c-milestone",
        caller_role=caller_role,
        persona=persona,
        ledger=ledger,
        transport=transport,
        live_factory=make_live,
        brain_manager=brain,
        home_executor=home,
        idle_check_interval_seconds=60.0,
    )
    await bridge.start()
    try:
        await bridge.wake()
        assert len(adapters) == 1
        live1 = adapters[0]

        assert live1.config is not None
        task_tools = {"delegate_task", "check_task_status", "cancel_task"}
        assert task_tools <= {tool.name for tool in live1.config.tools}

        # 1. Delegate slow background ACP job while user speaks.
        loud_pcm = b"\xe8\x03" * (INPUT_FRAME_BYTES // 2)
        await bridge.handle_client_audio(
            AudioFrame(
                kind=FRAME_KIND_CLIENT_PCM16K,
                stream_epoch=0,
                seq=0,
                sample_pos=0,
                pcm=loud_pcm,
            )
        )
        assert bridge.coordinator.mic_active is True

        live1.push(
            ToolCallEvent(
                call_id="call-bg-1",
                name="delegate_task",
                args={"task": "MODE:SLOW check homelab backups", "effort": "xhigh"},
            )
        )
        await _wait_for(lambda: len(live1.tool_responses) >= 1)
        assert live1.tool_responses[0]["scheduling"] == "WHEN_IDLE"
        assert live1.tool_responses[0]["will_continue"] is True
        assert live1.tool_responses[0]["result"]["task_id"] == "t-1"

        # 2. While ACP job is running, user issues a SECOND spoken command (HA light off)
        #    and triggers an ordinary barge-in flush -> ACP job MUST keep running!
        live1.push(AudioDeltaEvent(pcm24k=b"\x01\x02" * (OUTPUT_FRAME_BYTES // 2)))
        await _wait_for(lambda: len(transport.binaries) == 1)
        await bridge.handle_barge_in(played_sample_pos=240)
        assert any(m.get("type") == "flush" and m.get("stream_epoch") == 1 for m in transport.texts)

        live1.push(
            ToolCallEvent(
                call_id="call-ha-2",
                name="home_control",
                args={"domain": "light", "action": "turn_off", "area": "客廳"},
            )
        )
        await _wait_for(lambda: len(home.calls) == 1)
        await _wait_for(lambda: any(r["call_id"] == "call-ha-2" for r in live1.tool_responses))

        # 3. Live emits non-resumable status then GoAway -> bridge reconnects cleanly.
        live1.push(SessionResumptionEvent(handle=None, resumable=False))
        live1.push(GoAwayEvent(time_left_seconds=5.0))
        await _wait_for(lambda: len(adapters) == 2)
        live2 = adapters[1]
        assert live1.closed is True
        assert live2.config is not None
        assert live2.config.resumption_handle is None

        # Reconcile detached call ID without re-dispatching the ACP job.
        await _wait_for(
            lambda: (
                (rec := ledger.get("c-milestone", "t-1")) is not None
                and rec.needs_fresh_context_delivery is True
            )
        )

        # 4. Wait for real fake ACP child process to finish while mic is still active.
        await _wait_for(
            lambda: (
                (rec := ledger.get("c-milestone", "t-1")) is not None
                and rec.exec_status == "completed"
            )
        )
        notices = [
            m
            for m in transport.texts
            if m.get("role") == "system" and "t-1 回報" in m.get("text", "")
        ]
        assert len(notices) == 1
        assert "working...done" in notices[0]["text"]
        assert live2.text_contexts == []  # Still speaking -> queued, NOT delivered yet!

        # 5. User finishes second utterance -> idle -> report delivered via fresh context on live2!
        live2.push(TranscriptDeltaEvent(role="user", text="關掉客廳燈", final=True))
        live2.push(ModelIdleEvent())
        await _wait_for(lambda: len(live2.text_contexts) == 1)
        assert "working...done" in live2.text_contexts[0]

        # 6. live2 streams spoken report audio, finishes turn, client ACKs full playout -> spoken!
        #    (epoch 1 was barge-in flush; epoch 2 was GoAway live_reconnect flush)
        live2.push(
            TranscriptDeltaEvent(role="assistant", text="小蝸任務一回報，備份正常。", final=True)
        )
        live2.push(AudioDeltaEvent(pcm24k=b"\x03\x04" * (OUTPUT_FRAME_BYTES // 2)))
        live2.push(ModelIdleEvent())
        await _wait_for(lambda: len(transport.binaries) == 2)
        last_frame = decode_audio_frame(transport.binaries[-1])
        assert last_frame.stream_epoch == 2
        final_pos = last_frame.sample_pos + last_frame.sample_count

        await bridge.handle_playback_ack(
            stream_epoch=2,
            played_sample_pos=final_pos,
            playback_active=False,
        )
        rec = ledger.get("c-milestone", "t-1")
        assert rec is not None
        assert rec.delivery_status == "spoken"
        assert rec.played_samples > 0

        # Console MUST receive an updated task_ledger showing delivery_status == "spoken".
        ledger_events = [m for m in transport.texts if m.get("type") == "task_ledger"]
        assert ledger_events
        assert ledger_events[-1]["tasks"][0]["delivery_status"] == "spoken"

        # 7. Sleep closes the active Live session cleanly.
        await bridge.sleep()
        assert live2.closed is True
    finally:
        await bridge.close()


async def test_bridge_multi_tab_job_isolation_and_reconnect_during_handshake_or_generation(
    tmp_path: Path,
) -> None:
    """Covers P1 #1 (two bridges sharing AcpBrainManager) and P1 #2 (reconnect stranding)."""
    persona = load_persona(REPO_PERSONA, env={})
    ledger = TaskLedger()
    brain = AcpBrainManager(
        launchers={"agy": _FakeAcpLauncher("agy", "thought_level")},
        workspace_dir=tmp_path,
        mcp_servers={},
    )

    live_a = ScriptedFakeLiveAdapter(1)
    live_b = ScriptedFakeLiveAdapter(2)
    bridge_a = ConversationBridge(
        conversation_id="conv-a",
        caller_role="owner",
        persona=persona,
        ledger=ledger,
        transport=_RecordingTransport(),
        live_factory=lambda: live_a,
        brain_manager=brain,
        idle_check_interval_seconds=60.0,
    )
    bridge_b = ConversationBridge(
        conversation_id="conv-b",
        caller_role="owner",
        persona=persona,
        ledger=ledger,
        transport=_RecordingTransport(),
        live_factory=lambda: live_b,
        brain_manager=brain,
        idle_check_interval_seconds=60.0,
    )
    await bridge_a.start()
    await bridge_b.start()
    try:
        await bridge_a.wake()
        await bridge_b.wake()
        live_a.push(
            ToolCallEvent(call_id="ca-1", name="delegate_task", args={"task": "MODE:SLOW a"})
        )
        live_b.push(
            ToolCallEvent(call_id="cb-1", name="delegate_task", args={"task": "MODE:SLOW b"})
        )
        await _wait_for(
            lambda: "conv-a:t-1" in brain.active_job_ids and "conv-b:t-1" in brain.active_job_ids
        )

        # Cancelling conv-a's t-1 MUST NOT disturb conv-b's t-1.
        await bridge_a.handle_cancel_task("t-1")
        await _wait_for(
            lambda: (
                (rec := ledger.get("conv-b", "t-1")) is not None and rec.exec_status == "completed"
            )
        )
        rec_a = ledger.get("conv-a", "t-1")
        rec_b = ledger.get("conv-b", "t-1")
        assert rec_a is not None and rec_a.exec_status == "cancelled"
        assert rec_b is not None and rec_b.exec_status == "completed"
    finally:
        await bridge_a.close()
        await bridge_b.close()

    # P1 #2: Job completes while replacement handshake is paused AND old model was generating.
    connect_started = asyncio.Event()
    release_connect = asyncio.Event()
    reconn_adapters: list[ScriptedFakeLiveAdapter] = []

    class _SlowHandshakeLive(ScriptedFakeLiveAdapter):
        async def connect(self, config: LiveSessionConfig) -> None:
            if self.instance_id == 2:
                connect_started.set()
                await release_connect.wait()
            await super().connect(config)

    def make_reconn_live() -> LiveVoiceAdapter:
        inst = _SlowHandshakeLive(len(reconn_adapters) + 1)
        reconn_adapters.append(inst)
        return inst

    reconn_bridge = ConversationBridge(
        conversation_id="conv-reconn",
        caller_role="owner",
        persona=persona,
        ledger=ledger,
        transport=_RecordingTransport(),
        live_factory=make_reconn_live,
        brain_manager=brain,
        idle_check_interval_seconds=60.0,
    )
    await reconn_bridge.start()
    try:
        await reconn_bridge.wake()
        old_live = reconn_adapters[0]
        # Start generating on old_live AND start a background job.
        old_live.push(AudioDeltaEvent(pcm24k=b"\x01\x02" * (OUTPUT_FRAME_BYTES // 2)))
        old_live.push(
            ToolCallEvent(call_id="c-rec", name="delegate_task", args={"task": "MODE:SLOW report"})
        )
        await _wait_for(
            lambda: (
                reconn_bridge.coordinator.model_active and "conv-reconn:t-1" in brain.active_job_ids
            )
        )

        # Disconnect mid-generation -> replacement connect pauses at handshake.
        old_live.push(GoAwayEvent(time_left_seconds=1.0))
        await asyncio.wait_for(connect_started.wait(), timeout=2.0)

        # ACP job finishes while replacement adapter is still connecting!
        await _wait_for(
            lambda: (
                (rec := ledger.get("conv-reconn", "t-1")) is not None
                and rec.exec_status == "completed"
            )
        )
        # Delivery MUST be suspended until replacement finishes connecting.
        rec = ledger.get("conv-reconn", "t-1")
        assert rec is not None and rec.delivery_status == "pending"

        # Release handshake -> replacement adapter receives the completed report!
        release_connect.set()
        await _wait_for(
            lambda: len(reconn_adapters) == 2 and len(reconn_adapters[1].text_contexts) == 1
        )
        assert "working...done" in reconn_adapters[1].text_contexts[0]
    finally:
        await reconn_bridge.close()


async def test_bridge_barge_in_suppresses_stale_turn_audio_and_scopes_handles_and_tools(
    tmp_path: Path,
) -> None:
    """Covers P1 #4 (interrupted tail suppression), P1 #5 (cancel during ack), and P2 #1."""
    persona = load_persona(REPO_PERSONA, env={})
    ledger = TaskLedger()
    transport = _RecordingTransport()
    brain = AcpBrainManager(
        launchers={"agy": _FakeAcpLauncher("agy", "thought_level")},
        workspace_dir=tmp_path,
        mcp_servers={},
    )
    adapters: list[ScriptedFakeLiveAdapter] = []

    def make_live() -> LiveVoiceAdapter:
        inst = ScriptedFakeLiveAdapter(len(adapters) + 1)
        adapters.append(inst)
        return inst

    ha_started = asyncio.Event()
    release_ha = asyncio.Event()

    class _SlowHomeExecutor:
        async def execute_home_control(
            self,
            args: dict[str, Any],
            *,
            config: PersonaConfig,
            caller_role: CallerRole,
        ) -> dict[str, Any]:
            ha_started.set()
            await release_ha.wait()
            return {"ok": True, "entity_id": "light.living_room", "service": "light.turn_off"}

    bridge = ConversationBridge(
        conversation_id="conv-guard",
        caller_role="owner",
        persona=persona,
        ledger=ledger,
        transport=transport,
        live_factory=make_live,
        brain_manager=brain,
        home_executor=_SlowHomeExecutor(),
        idle_check_interval_seconds=60.0,
    )
    await bridge.start()
    try:
        await bridge.wake()
        live1 = adapters[0]

        # P1 #4: Client barge-in suppresses trailing audio from the SAME provider turn.
        live1.push(AudioDeltaEvent(pcm24k=b"\x01\x02" * (OUTPUT_FRAME_BYTES // 2)))
        await _wait_for(lambda: len(transport.binaries) == 1)
        await bridge.handle_barge_in(played_sample_pos=240)

        # Late audio from the uninterrupted old turn MUST be dropped (not stamped epoch 1!).
        live1.push(AudioDeltaEvent(pcm24k=b"\x05\x06" * (OUTPUT_FRAME_BYTES // 2)))
        live1.push(ModelIdleEvent())
        await _wait_for(lambda: not bridge._suppress_provider_audio)
        assert len(transport.binaries) == 1

        # Audio from the NEXT provider turn plays cleanly on epoch 1.
        live1.push(AudioDeltaEvent(pcm24k=b"\x07\x08" * (OUTPUT_FRAME_BYTES // 2)))
        live1.push(ModelIdleEvent())
        await _wait_for(
            lambda: len(transport.binaries) == 2 and not bridge.coordinator.model_active
        )
        assert decode_audio_frame(transport.binaries[-1]).stream_epoch == 1

        # Barge-in when ONLY local playback is active (model already idle) MUST NOT mute next reply.
        await bridge.handle_playback_ack(
            stream_epoch=1,
            played_sample_pos=480,
            playback_active=True,
        )
        assert bridge.coordinator.model_active is False
        assert bridge.coordinator.playback_active is True
        await bridge.handle_barge_in(played_sample_pos=600)
        assert bridge._suppress_provider_audio is False

        live1.push(AudioDeltaEvent(pcm24k=b"\x09\x0a" * (OUTPUT_FRAME_BYTES // 2)))
        await _wait_for(lambda: len(transport.binaries) == 3)
        assert decode_audio_frame(transport.binaries[-1]).stream_epoch == 2

        # P2 #1: Delayed HA call completing after reconnect MUST NOT send stale call_id to live2.
        live1.push(SessionResumptionEvent(handle="old-handle-1", resumable=True))
        live1.push(
            ToolCallEvent(
                call_id="ha-old-call",
                name="home_control",
                args={"domain": "light", "action": "turn_off", "area": "客廳"},
            )
        )
        await asyncio.wait_for(ha_started.wait(), timeout=2.0)

        # Sleep and fresh wake -> MUST NOT reuse "old-handle-1"!
        await bridge.sleep()
        await bridge.wake()
        live2 = adapters[1]
        assert live2.config is not None
        assert live2.config.resumption_handle is None

        # Now release slow HA -> live2 must NOT receive tool_response for ha-old-call.
        release_ha.set()
        await _wait_for(lambda: len(live2.text_contexts) == 1)
        assert live2.tool_responses == []
        assert "light.living_room" in live2.text_contexts[0]
    finally:
        await bridge.close()


async def test_bridge_explicit_cancel_and_guest_delegation_guard(tmp_path: Path) -> None:
    persona = load_persona(REPO_PERSONA, env={})
    ledger = TaskLedger()
    transport = _RecordingTransport()
    live = ScriptedFakeLiveAdapter(1)
    brain = AcpBrainManager(
        launchers={"agy": _FakeAcpLauncher("agy", "thought_level")},
        workspace_dir=tmp_path,
        mcp_servers={},
    )

    # Owner cancels running job explicitly via cancel_task tool.
    bridge = ConversationBridge(
        conversation_id="c-cancel",
        caller_role="owner",
        persona=persona,
        ledger=ledger,
        transport=transport,
        live_factory=lambda: live,
        brain_manager=brain,
        idle_check_interval_seconds=60.0,
    )
    await bridge.start()
    try:
        await bridge.wake()
        live.push(
            ToolCallEvent(
                call_id="call-slow",
                name="delegate_task",
                args={"task": "MODE:SLOW never mind this"},
            )
        )
        await _wait_for(lambda: "c-cancel:t-1" in brain.active_job_ids)

        live.push(ToolCallEvent(call_id="call-c", name="cancel_task", args={"task_id": "latest"}))
        await _wait_for(lambda: any(r["call_id"] == "call-c" for r in live.tool_responses))
        rec = ledger.get("c-cancel", "t-1")
        assert rec is not None
        assert rec.exec_status == "cancelled"
        assert rec.delivery_status == "suppressed"
    finally:
        await bridge.close()

    # P1 #5: Cancel while interim acknowledgement is paused MUST NOT leave a running worker.
    ack_started = asyncio.Event()
    release_ack = asyncio.Event()

    class _SlowAckLive(ScriptedFakeLiveAdapter):
        async def send_tool_response(
            self,
            *,
            call_id: str,
            name: str,
            result: dict[str, Any],
            scheduling: SchedulingMode = "WHEN_IDLE",
            will_continue: bool | None = None,
        ) -> None:
            if name == "delegate_task" and will_continue is True:
                ack_started.set()
                await release_ack.wait()
            await super().send_tool_response(
                call_id=call_id,
                name=name,
                result=result,
                scheduling=scheduling,
                will_continue=will_continue,
            )

    slow_ack_live = _SlowAckLive(9)
    ack_bridge = ConversationBridge(
        conversation_id="c-ack-race",
        caller_role="owner",
        persona=persona,
        ledger=ledger,
        transport=_RecordingTransport(),
        live_factory=lambda: slow_ack_live,
        brain_manager=brain,
        idle_check_interval_seconds=60.0,
    )
    await ack_bridge.start()
    try:
        await ack_bridge.wake()
        slow_ack_live.push(
            ToolCallEvent(
                call_id="call-ack-race",
                name="delegate_task",
                args={"task": "MODE:SLOW cancelled during ack"},
            )
        )
        await asyncio.wait_for(ack_started.wait(), timeout=2.0)

        # Cancel while interim ack is still paused -> worker MUST abort and stay cancelled!
        await ack_bridge.handle_cancel_task("t-1")
        release_ack.set()
        await _wait_for(lambda: "c-ack-race:t-1" not in brain.active_job_ids)
        rec = ledger.get("c-ack-race", "t-1")
        assert rec is not None
        assert rec.exec_status == "cancelled"
        assert rec.delivery_status == "suppressed"
    finally:
        await ack_bridge.close()

    # An explicit opt-out denies delegation before spawning an ACP process.
    persona.config.permissions.guest_can_delegate = False
    guest_live = ScriptedFakeLiveAdapter(2)
    guest_bridge = ConversationBridge(
        conversation_id="c-guest",
        caller_role="guest",
        persona=persona,
        ledger=ledger,
        transport=_RecordingTransport(),
        live_factory=lambda: guest_live,
        brain_manager=brain,
        idle_check_interval_seconds=60.0,
    )
    await guest_bridge.start()
    try:
        await guest_bridge.wake()
        guest_live.push(
            ToolCallEvent(
                call_id="call-denied",
                name="delegate_task",
                args={"task": "read personal notes"},
            )
        )
        await _wait_for(lambda: len(guest_live.tool_responses) == 1)
        assert guest_live.tool_responses[0]["result"]["ok"] is False
        assert "denied" in guest_live.tool_responses[0]["result"]["error"]
        assert ledger.list_for_conversation("c-guest") == []
    finally:
        await guest_bridge.close()


async def test_bridge_queued_tool_cancellation_prevents_job_execution(tmp_path: Path) -> None:
    """P1 #1: ToolCallEvent immediately followed by ToolCallCancellationEvent MUST NOT run."""
    persona = load_persona(REPO_PERSONA, env={})
    ledger = TaskLedger()
    live = ScriptedFakeLiveAdapter(1)
    brain = AcpBrainManager(
        launchers={"agy": _FakeAcpLauncher("agy", "thought_level")},
        workspace_dir=tmp_path,
        mcp_servers={},
    )
    bridge = ConversationBridge(
        conversation_id="c-queued-cancel",
        caller_role="owner",
        persona=persona,
        ledger=ledger,
        transport=_RecordingTransport(),
        live_factory=lambda: live,
        brain_manager=brain,
        idle_check_interval_seconds=60.0,
    )
    await bridge.start()
    try:
        await bridge.wake()
        # Push both events back-to-back before yielding to the event loop.
        live.push(
            ToolCallEvent(
                call_id="call-instant-cancel",
                name="delegate_task",
                args={"task": "should never execute"},
            )
        )
        live.push(ToolCallCancellationEvent(call_ids=["call-instant-cancel"]))

        # Let all background tasks settle.
        await asyncio.sleep(0.15)
        assert ledger.list_for_conversation("c-queued-cancel") == []
        assert live.tool_responses == []
        assert live.text_contexts == []
        assert brain.active_job_ids == []
    finally:
        await bridge.close()


async def test_bridge_sleep_wake_detaches_running_job_from_old_live_session(tmp_path: Path) -> None:
    """P1 #2: Running job finishing after sleep -> wake MUST NOT send old call_id to new adapter."""
    persona = load_persona(REPO_PERSONA, env={})
    ledger = TaskLedger()
    adapters: list[ScriptedFakeLiveAdapter] = []

    def make_live() -> LiveVoiceAdapter:
        inst = ScriptedFakeLiveAdapter(len(adapters) + 1)
        adapters.append(inst)
        return inst

    brain = AcpBrainManager(
        launchers={"agy": _FakeAcpLauncher("agy", "thought_level")},
        workspace_dir=tmp_path,
        mcp_servers={},
    )
    bridge = ConversationBridge(
        conversation_id="c-sleep-wake",
        caller_role="owner",
        persona=persona,
        ledger=ledger,
        transport=_RecordingTransport(),
        live_factory=make_live,
        brain_manager=brain,
        idle_check_interval_seconds=60.0,
    )
    await bridge.start()
    try:
        await bridge.wake()
        live1 = adapters[0]
        live1.push(
            ToolCallEvent(
                call_id="call-session-1",
                name="delegate_task",
                args={"task": "MODE:SLOW still running across sleep"},
            )
        )
        await _wait_for(lambda: "c-sleep-wake:t-1" in brain.active_job_ids)

        # Sleep and wake on a brand new Live adapter while the ACP job is still running.
        await bridge.sleep()
        await bridge.wake()
        live2 = adapters[1]

        # Wait for the ACP job to complete and deliver to live2.
        await _wait_for(lambda: len(live2.text_contexts) == 1)
        assert live2.tool_responses == []
        assert "working...done" in live2.text_contexts[0]
    finally:
        await bridge.close()


async def test_bridge_resumed_reconnect_during_report_playback_flushes_and_no_dup_terminal_reply(
    tmp_path: Path,
) -> None:
    """P1 #3: Disconnect mid-report before ACK flushes client & avoids duplicate terminal reply."""
    persona = load_persona(REPO_PERSONA, env={})
    ledger = TaskLedger()
    transport = _RecordingTransport()
    adapters: list[ScriptedFakeLiveAdapter] = []

    def make_live() -> LiveVoiceAdapter:
        inst = ScriptedFakeLiveAdapter(len(adapters) + 1)
        adapters.append(inst)
        return inst

    brain = AcpBrainManager(
        launchers={"agy": _FakeAcpLauncher("agy", "thought_level")},
        workspace_dir=tmp_path,
        mcp_servers={},
    )
    bridge = ConversationBridge(
        conversation_id="c-dup-terminal",
        caller_role="owner",
        persona=persona,
        ledger=ledger,
        transport=transport,
        live_factory=make_live,
        brain_manager=brain,
        idle_check_interval_seconds=60.0,
    )
    await bridge.start()
    try:
        await bridge.wake()
        live1 = adapters[0]
        live1.push(SessionResumptionEvent(handle="resume-tok-1", resumable=True))
        live1.push(
            ToolCallEvent(
                call_id="call-terminal-1",
                name="delegate_task",
                args={"task": "quick summary"},
            )
        )
        # Wait for accepted (will_continue=True) AND terminal completed (will_continue=False).
        await _wait_for(
            lambda: any(
                r["call_id"] == "call-terminal-1" and r["will_continue"] is False
                for r in live1.tool_responses
            )
        )

        # live1 emits report audio, then drops BEFORE the client ACKs any playback.
        live1.push(AudioDeltaEvent(pcm24k=b"\x01\x02" * (OUTPUT_FRAME_BYTES // 2)))
        await _wait_for(lambda: len(transport.binaries) == 1)
        live1.push(GoAwayEvent(time_left_seconds=1.0))

        await _wait_for(lambda: len(adapters) == 2 and len(adapters[1].text_contexts) == 1)
        live2 = adapters[1]
        assert live2.config is not None
        assert live2.config.resumption_handle == "resume-tok-1"
        # Resumed live2 MUST NOT receive a duplicate will_continue=False tool response!
        assert live2.tool_responses == []
        assert len(live2.text_contexts) == 1
        # Client MUST have received a flush command to drop queued audio from live1.
        assert any(
            m.get("type") == "flush" and m.get("reason") == "live_reconnect"
            for m in transport.texts
        )
    finally:
        await bridge.close()


async def test_bridge_delivery_transport_error_keeps_job_completed_and_retries(
    tmp_path: Path,
) -> None:
    """P1 #4: Final report transport failure keeps job completed & pending for retry."""
    persona = load_persona(REPO_PERSONA, env={})
    ledger = TaskLedger()

    class _FailFinalReportLive(ScriptedFakeLiveAdapter):
        async def send_tool_response(
            self,
            *,
            call_id: str,
            name: str,
            result: dict[str, Any],
            scheduling: SchedulingMode = "WHEN_IDLE",
            will_continue: bool | None = None,
        ) -> None:
            if name == "delegate_task" and will_continue is False:
                raise ConnectionError("provider socket reset mid-report")
            await super().send_tool_response(
                call_id=call_id,
                name=name,
                result=result,
                scheduling=scheduling,
                will_continue=will_continue,
            )

    live = _FailFinalReportLive(1)
    brain = AcpBrainManager(
        launchers={"agy": _FakeAcpLauncher("agy", "thought_level")},
        workspace_dir=tmp_path,
        mcp_servers={},
    )
    bridge = ConversationBridge(
        conversation_id="c-delivery-err",
        caller_role="owner",
        persona=persona,
        ledger=ledger,
        transport=_RecordingTransport(),
        live_factory=lambda: live,
        brain_manager=brain,
        idle_check_interval_seconds=60.0,
    )
    await bridge.start()
    try:
        await bridge.wake()
        live.push(
            ToolCallEvent(
                call_id="call-fail-report",
                name="delegate_task",
                args={"task": "summarize status"},
            )
        )
        await _wait_for(
            lambda: (
                (rec := ledger.get("c-delivery-err", "t-1")) is not None
                and rec.exec_status == "completed"
                and rec.delivery_status == "pending"
            )
        )
        rec = ledger.get("c-delivery-err", "t-1")
        assert rec is not None
        assert rec.exec_status == "completed"
        assert rec.delivery_status == "pending"
        assert rec.result_text is not None
        assert bridge.coordinator.model_active is False

        # Retry succeeds via fresh context once idle delivery runs again!
        await bridge.coordinator.try_deliver_idle_reports()
        assert len(live.text_contexts) == 1
        assert rec.delivery_status == "speaking"
    finally:
        await bridge.close()


async def test_bridge_ha_result_during_reconnect_handshake_queued_for_replacement_and_ack_order(
    tmp_path: Path,
) -> None:
    """P2 #6 (HA fallback queued during handshake) & P2 #7 (accepted precedes completed)."""
    persona = load_persona(REPO_PERSONA, env={})
    ledger = TaskLedger()

    # P2 #6: Slow HA finishes while replacement handshake is paused.
    ha_started = asyncio.Event()
    release_ha = asyncio.Event()
    connect_started = asyncio.Event()
    release_connect = asyncio.Event()
    adapters: list[ScriptedFakeLiveAdapter] = []

    class _SlowHandshakeLive(ScriptedFakeLiveAdapter):
        async def connect(self, config: LiveSessionConfig) -> None:
            if self.instance_id == 2:
                connect_started.set()
                await release_connect.wait()
            await super().connect(config)

    class _PausedHome:
        async def execute_home_control(
            self,
            args: dict[str, Any],
            *,
            config: PersonaConfig,
            caller_role: CallerRole,
        ) -> dict[str, Any]:
            ha_started.set()
            await release_ha.wait()
            return {"ok": True, "entity_id": "light.kitchen_ceiling", "service": "light.turn_off"}

    def make_live() -> LiveVoiceAdapter:
        inst = _SlowHandshakeLive(len(adapters) + 1)
        adapters.append(inst)
        return inst

    bridge = ConversationBridge(
        conversation_id="c-ha-handshake",
        caller_role="owner",
        persona=persona,
        ledger=ledger,
        transport=_RecordingTransport(),
        live_factory=make_live,
        home_executor=_PausedHome(),
        idle_check_interval_seconds=60.0,
    )
    await bridge.start()
    try:
        await bridge.wake()
        live1 = adapters[0]
        live1.push(
            ToolCallEvent(
                call_id="ha-mid-reconn",
                name="home_control",
                args={"domain": "light", "action": "turn_off", "area": "廚房"},
            )
        )
        await asyncio.wait_for(ha_started.wait(), timeout=2.0)

        # Trigger GoAway -> replacement connect pauses at handshake (self._live is None).
        live1.push(GoAwayEvent(time_left_seconds=1.0))
        await asyncio.wait_for(connect_started.wait(), timeout=2.0)

        # Complete HA call while self._live is None during reconnect handshake.
        release_ha.set()
        await _wait_for(lambda: len(bridge._pending_context_notes) == 1)

        # Release replacement handshake -> queued HA confirmation MUST be delivered to live2!
        release_connect.set()
        await _wait_for(lambda: len(adapters) == 2 and len(adapters[1].text_contexts) == 1)
        assert "light.kitchen_ceiling" in adapters[1].text_contexts[0]
    finally:
        await bridge.close()

    # P2 #7: Fast ACP job finishes while interim accepted (will_continue=True) is still in flight.
    ack_entered = asyncio.Event()
    release_ack = asyncio.Event()

    class _OrderCheckLive(ScriptedFakeLiveAdapter):
        async def send_tool_response(
            self,
            *,
            call_id: str,
            name: str,
            result: dict[str, Any],
            scheduling: SchedulingMode = "WHEN_IDLE",
            will_continue: bool | None = None,
        ) -> None:
            if name == "delegate_task" and will_continue is True:
                ack_entered.set()
                await release_ack.wait()
            await super().send_tool_response(
                call_id=call_id,
                name=name,
                result=result,
                scheduling=scheduling,
                will_continue=will_continue,
            )

    order_live = _OrderCheckLive(1)
    brain = AcpBrainManager(
        launchers={"agy": _FakeAcpLauncher("agy", "thought_level")},
        workspace_dir=tmp_path,
        mcp_servers={},
    )
    order_bridge = ConversationBridge(
        conversation_id="c-ack-order",
        caller_role="owner",
        persona=persona,
        ledger=ledger,
        transport=_RecordingTransport(),
        live_factory=lambda: order_live,
        brain_manager=brain,
        idle_check_interval_seconds=60.0,
    )
    await order_bridge.start()
    try:
        await order_bridge.wake()
        order_live.push(
            ToolCallEvent(
                call_id="call-fast-order",
                name="delegate_task",
                args={"task": "instant answer"},
            )
        )
        await asyncio.wait_for(ack_entered.wait(), timeout=2.0)
        # Give fast fake ACP agent time to finish while interim ack is still blocked.
        await asyncio.sleep(0.25)
        # Terminal will_continue=False MUST NOT have been sent before interim accepted!
        assert order_live.tool_responses == []

        release_ack.set()
        await _wait_for(lambda: len(order_live.tool_responses) == 2)
        assert order_live.tool_responses[0]["result"]["status"] == "accepted"
        assert order_live.tool_responses[0]["will_continue"] is True
        assert order_live.tool_responses[1]["result"]["status"] == "completed"
        assert order_live.tool_responses[1]["will_continue"] is False
    finally:
        await order_bridge.close()


async def test_bridge_wires_ha_native_mcp_fast_tools_and_executes_calls() -> None:
    """Fast brain uses HA native Assist /api/mcp tools and refreshes them on simulated_role flip."""
    persona = load_persona(REPO_PERSONA, env={})
    ledger = TaskLedger()
    adapters: list[ScriptedFakeLiveAdapter] = []

    def make_live() -> LiveVoiceAdapter:
        inst = ScriptedFakeLiveAdapter(len(adapters) + 1)
        adapters.append(inst)
        return inst

    mcp_calls: list[tuple[str, dict[str, Any], CallerRole]] = []

    class _FakeHaMcp:
        @property
        def last_discovery_error(self) -> str | None:
            return None

        async def list_tools(
            self,
            *,
            config: PersonaConfig,
            caller_role: CallerRole,
            force_refresh: bool = False,
        ) -> list[ToolDeclaration]:
            tools = [
                ToolDeclaration(
                    name="homeassistant__GetLiveContext",
                    description="Get current exposed entity states.",
                    parameters={"type": "object", "properties": {}},
                ),
                ToolDeclaration(
                    name="intent__HassTurnOff",
                    description="Turn off a device.",
                    parameters={
                        "type": "object",
                        "properties": {"area": {"type": "string"}},
                    },
                ),
            ]
            if caller_role == "owner":
                tools.append(
                    ToolDeclaration(
                        name="intent__HassListAddItem",
                        description="Owner-only shopping list tool.",
                        parameters={"type": "object", "properties": {}},
                    )
                )
            return tools

        async def call_tool(
            self,
            name: str,
            args: dict[str, Any],
            *,
            config: PersonaConfig,
            caller_role: CallerRole,
        ) -> dict[str, Any]:
            mcp_calls.append((name, args, caller_role))
            return {"ok": True, "tool": name, "result": "Turned off living room lights"}

    bridge = ConversationBridge(
        conversation_id="c-ha-mcp",
        caller_role="owner",
        persona=persona,
        ledger=ledger,
        transport=_RecordingTransport(),
        live_factory=make_live,
        home_assist_mcp_executor=_FakeHaMcp(),
        idle_check_interval_seconds=60.0,
    )
    await bridge.start()
    try:
        await bridge.wake()
        live1 = adapters[0]
        assert live1.config is not None
        tool_names = {t.name for t in live1.config.tools}
        assert "homeassistant__GetLiveContext" in tool_names
        assert "intent__HassTurnOff" in tool_names
        assert "intent__HassListAddItem" in tool_names
        assert "home_control" not in tool_names
        assert "delegate_task" in tool_names

        live1.push(
            ToolCallEvent(
                call_id="ha-mcp-1",
                name="intent__HassTurnOff",
                args={"area": "客廳"},
            )
        )
        await _wait_for(lambda: len(live1.tool_responses) == 1)
        assert mcp_calls == [("intent__HassTurnOff", {"area": "客廳"}, "owner")]
        assert live1.tool_responses[0]["call_id"] == "ha-mcp-1"
        assert live1.tool_responses[0]["result"]["ok"] is True

        # P2 #5: Downgrade Owner -> Guest on awake session refreshes Live declarations immediately.
        await bridge.apply_runtime_override(RuntimeOverrideMessage(simulated_role="guest"))
        assert len(adapters) == 2
        live2 = adapters[1]
        assert live2.config is not None
        guest_names = {t.name for t in live2.config.tools}
        assert "intent__HassListAddItem" not in guest_names
        assert "delegate_task" in guest_names
        assert "intent__HassTurnOff" in guest_names

        # Upgrade Guest -> Owner restores Owner-only Assist tools immediately.
        await bridge.apply_runtime_override(RuntimeOverrideMessage(simulated_role="owner"))
        assert len(adapters) == 3
        live3 = adapters[2]
        assert live3.config is not None
        owner_names_again = {t.name for t in live3.config.tools}
        assert "intent__HassListAddItem" in owner_names_again
        assert "delegate_task" in owner_names_again
    finally:
        await bridge.close()


async def test_bridge_role_change_during_reconnect_handshake_refreshes_session() -> None:
    """Round 2 P2 #5: Owner -> Guest flip while reconnect handshake is paused must not leak."""
    persona = load_persona(REPO_PERSONA, env={})
    ledger = TaskLedger()
    connect_started = asyncio.Event()
    release_connect = asyncio.Event()
    adapters: list[ScriptedFakeLiveAdapter] = []

    class _PausedSecondConnectLive(ScriptedFakeLiveAdapter):
        async def connect(self, config: LiveSessionConfig) -> None:
            if self.instance_id == 2:
                connect_started.set()
                await release_connect.wait()
            await super().connect(config)

    def make_live() -> LiveVoiceAdapter:
        inst = _PausedSecondConnectLive(len(adapters) + 1)
        adapters.append(inst)
        return inst

    class _RoleAwareFakeHaMcp:
        @property
        def last_discovery_error(self) -> str | None:
            return None

        async def list_tools(
            self,
            *,
            config: PersonaConfig,
            caller_role: CallerRole,
            force_refresh: bool = False,
        ) -> list[ToolDeclaration]:
            tools = [
                ToolDeclaration(
                    name="homeassistant__GetLiveContext",
                    description="Context",
                    parameters={"type": "object", "properties": {}},
                ),
                ToolDeclaration(
                    name="light__HassLightSet",
                    description="Light",
                    parameters={"type": "object", "properties": {}},
                ),
            ]
            if caller_role == "owner":
                tools.append(
                    ToolDeclaration(
                        name="todo__HassListAddItem",
                        description="Owner-only todo",
                        parameters={"type": "object", "properties": {}},
                    )
                )
            return tools

        async def call_tool(
            self,
            name: str,
            args: dict[str, Any],
            *,
            config: PersonaConfig,
            caller_role: CallerRole,
        ) -> dict[str, Any]:
            return {"ok": True, "tool": name, "result": "ok"}

    bridge = ConversationBridge(
        conversation_id="c-role-during-reconnect",
        caller_role="owner",
        persona=persona,
        ledger=ledger,
        transport=_RecordingTransport(),
        live_factory=make_live,
        home_assist_mcp_executor=_RoleAwareFakeHaMcp(),
        idle_check_interval_seconds=60.0,
    )
    await bridge.start()
    try:
        await bridge.wake()
        live1 = adapters[0]
        live1.push(SessionResumptionEvent(handle="owner-resume-handle", resumable=True))
        live1.push(GoAwayEvent(time_left_seconds=1.0))

        # Wait until replacement handshake (adapter #2, built for Owner) is paused in connect().
        await asyncio.wait_for(connect_started.wait(), timeout=2.0)
        assert bridge._live is None
        assert bridge._reconnecting is True

        # Switch Owner -> Guest while reconnect handshake is paused.
        await bridge.apply_runtime_override(RuntimeOverrideMessage(simulated_role="guest"))

        # Release the paused Owner handshake -> bridge MUST discard adapter #2 and open
        # a fresh non-resumed Guest adapter #3 with guest permissions.
        release_connect.set()
        await _wait_for(lambda: len(adapters) == 3 and not bridge._reconnecting)
        live3 = adapters[2]
        assert bridge._live is live3
        assert live3.config is not None
        assert live3.config.resumption_handle is None
        final_tool_names = {t.name for t in live3.config.tools}
        assert "delegate_task" in final_tool_names
        assert "todo__HassListAddItem" not in final_tool_names
        assert "light__HassLightSet" in final_tool_names
        assert "homeassistant__GetLiveContext" in final_tool_names
        assert adapters[1].closed is True
    finally:
        await bridge.close()


async def test_wake_delivers_each_retained_outcome_only_after_its_playback_ack() -> None:
    transport = _RecordingTransport()
    adapters: list[ScriptedFakeLiveAdapter] = []

    def make_live() -> LiveVoiceAdapter:
        live = ScriptedFakeLiveAdapter(len(adapters))
        adapters.append(live)
        return live

    bridge = ConversationBridge(
        conversation_id="c-retained",
        caller_role="owner",
        persona=load_persona(REPO_PERSONA, env={}),
        ledger=TaskLedger(),
        transport=transport,
        live_factory=make_live,
    )
    coord = bridge.coordinator
    await bridge.start()
    try:
        await bridge.wake()
        outcomes = ["備份校驗成功。", "客廳燈已關，廚房燈離線。", "查詢失敗，資料庫逾時。"]
        records = [
            coord.register_task(
                task_id=f"t-{i}", description="家中任務", provider_call_id=f"old-{i}"
            )
            for i in range(3)
        ]
        await bridge.sleep()
        await coord.on_task_completed(records[0].task_id, outcomes[0])
        await coord.on_task_completed(records[1].task_id, outcomes[1])
        await coord.on_task_failed(records[2].task_id, outcomes[2])
        await bridge.wake()
        live = adapters[-1]
        # Live can speak the complete wire ID, including the word "dash".
        spoken_labels = ("零", "t dash 1", "T-two")
        for i, (record, outcome) in enumerate(zip(records, outcomes, strict=True)):
            await _wait_for(lambda expected=i + 1: len(live.text_contexts) == expected)
            assert outcome in live.text_contexts[-1]
            assert record.delivery_status == "speaking"
            live.push(TranscriptDeltaEvent(role="assistant", text="小蝸任務 "))
            live.push(AudioDeltaEvent(pcm24k=bytes(OUTPUT_FRAME_BYTES)))
            live.push(
                TranscriptDeltaEvent(
                    role="assistant", text=f"{spoken_labels[i]} 回報，{outcome}", final=True
                )
            )
            live.push(ModelIdleEvent())
            await _wait_for(lambda current=record: current.report_end_sample is not None)
            await bridge.handle_playback_ack(
                stream_epoch=coord.stream_epoch - 1,
                played_sample_pos=(i + 1) * 480,
                playback_active=False,
            )
            assert record.delivery_status == "speaking"
            await bridge.handle_playback_ack(
                stream_epoch=coord.stream_epoch,
                played_sample_pos=(i + 1) * 480,
                playback_active=False,
            )
            assert record.delivery_status == "spoken"
        assert live.tool_responses == []
        await bridge.sleep()
        await bridge.wake()
        assert adapters[-1].text_contexts == []
        assert all(r.played_samples == 480 for r in records)
    finally:
        await bridge.close()


@pytest.mark.parametrize(
    ("caller_role", "guest_can_delegate", "expect_handoff"),
    [("owner", False, True), ("guest", True, True), ("guest", False, False)],
)
async def test_assist_failure_preserves_attempt_and_handoff_guidance(
    caller_role: CallerRole, guest_can_delegate: bool, expect_handoff: bool, tmp_path: Path
) -> None:
    class FailedAssist:
        last_discovery_error = None

        async def list_tools(self, **kwargs: Any) -> list[ToolDeclaration]:
            return [
                ToolDeclaration(name="intent__HassTurnOff", description="Turn off", parameters={})
            ]

        async def call_tool(self, name: str, args: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
            return {"ok": False, "error": "Timed out waiting for device confirmation"}

    live = ScriptedFakeLiveAdapter(1)
    persona = load_persona(REPO_PERSONA, env={})
    persona.config.permissions.guest_can_delegate = guest_can_delegate
    bridge = ConversationBridge(
        conversation_id="assist-failure",
        caller_role=caller_role,
        persona=persona,
        ledger=TaskLedger(),
        transport=_RecordingTransport(),
        live_factory=lambda: live,
        brain_manager=AcpBrainManager(launchers={}, workspace_dir=tmp_path, mcp_servers={}),
        home_assist_mcp_executor=FailedAssist(),
    )
    await bridge.start()
    try:
        await bridge.wake()
        live.push(
            ToolCallEvent(call_id="ha-attempt", name="intent__HassTurnOff", args={"area": "客廳"})
        )
        await _wait_for(lambda: len(live.tool_responses) == 1)
        response = live.tool_responses[0]
        assert response["call_id"] == "ha-attempt"
        result = response["result"]
        assert not result["ok"]
        assert "device confirmation" in result["error"]
        if expect_handoff:
            assert "delegate_task" in result["instruction"]
            assert "side effects" in result["instruction"]
        else:
            assert "instruction" not in result
    finally:
        await bridge.close()


@pytest.mark.parametrize(
    ("device", "mode", "expected"),
    [
        ("primary-bedroom", "standby", "primary_bedroom"),
        ("unknown-room", "standby", None),
        ("primary-bedroom", "woke", None),
    ],
)
def test_live_receives_only_configured_satellite_area(
    tmp_path: Path, device: str, mode: str, expected: str | None
) -> None:
    live = ScriptedFakeLiveAdapter(0)
    app = create_app(
        ServerSettings(
            poko_satellite_token="room", poko_persona_dir=REPO_PERSONA, poko_state_dir=tmp_path
        ),
        live_factory=lambda: live,
    )
    with (
        TestClient(app) as client,
        client.websocket_connect("/ws/audio", headers={"Authorization": "Bearer room"}) as ws,
    ):
        ws.receive_json()
        ws.receive_json()
        ws.send_json({"type": "hello", "mode": mode, "satellite_id": device})
        if mode == "standby":
            assert not ws.receive_json()["awake"]
            ws.send_json({"type": "wake_detected"})
        assert ws.receive_json()["awake"]
        assert live.config is not None
        instruction = live.config.system_instruction
        if expected:
            assert f"Current satellite HA area: {expected}." in instruction
        else:
            assert "Current satellite HA area:" not in instruction


@pytest.mark.parametrize("same_utterance", [True, False])
def test_room_wake_routing_and_tool_delivery(tmp_path: Path, same_utterance: bool) -> None:
    home = _FakeHomeExecutor()
    brain = AcpBrainManager(
        launchers={"agy": _FakeAcpLauncher()}, workspace_dir=tmp_path, mcp_servers={}
    )
    lives: list[ScriptedFakeLiveAdapter] = []

    def live_factory() -> ScriptedFakeLiveAdapter:
        adapter = ScriptedFakeLiveAdapter(len(lives))
        lives.append(adapter)
        return adapter

    app = create_app(
        ServerSettings(
            poko_owner_token="owner",
            poko_satellite_token="rooms",
            poko_state_dir=tmp_path / "state",
            poko_persona_dir=REPO_PERSONA,
            poko_wake_window_ms=120,
        ),
        live_factory=live_factory,
        brain_manager=brain,
        home_executor=home,
    )

    def signature(seed: int) -> list[list[int]]:
        rng = random.Random(seed)
        return [[rng.randrange(20, 100) for _ in range(4)] for _ in range(32)]

    with TestClient(app) as client, ExitStack() as stack:
        portal = client.portal
        assert portal is not None
        api = "/api/room-arbitration"
        owner = {"Authorization": "Bearer owner"}
        tuned = client.get(api, headers=owner).json()["settings"] | {"max_lag_ms": 40}
        assert client.put(api, headers=owner, json=tuned).is_success
        rooms = []
        for name in ("kitchen", "office"):
            room = stack.enter_context(
                client.websocket_connect("/ws/audio", headers={"Authorization": "Bearer rooms"})
            )
            assert not room.receive_json()["awake"]
            assert room.receive_json()["type"] == "task_ledger"
            room.send_json({"type": "hello", "mode": "standby", "satellite_id": name})
            assert not room.receive_json()["awake"]
            rooms.append(room)

        first = signature(1)
        second = signature(2)
        if same_utterance:
            # Second device detected 40 ms later with a different mic gain.
            second = [[level + 8 for level in row] for row in first[2:]] + second[:2]
        for room, score, bands in zip(rooms, (0.63, 0.92), (first, second), strict=True):
            room.send_json({"type": "wake_detected", "confidence": score, "signature": bands})

        if same_utterance:
            assert rooms[0].receive_json() == {"type": "wake_suppressed"}
            assert rooms[1].receive_json()["awake"]
            (record,) = client.get(api, headers=owner).json()["recent"]
            assert record["settings"] == tuned
            assert record["winner"] == "office" and record["decision"] == "highest_confidence"
            assert record["candidates"] == [
                {"room": "kitchen", "confidence": 0.63},
                {"room": "office", "confidence": 0.92},
            ]
            (pair,) = record["comparisons"]
            assert pair["matched"] and pair["lag_ms"] == -40
            assert len(lives) == 1
            adapter = lives[0]
            portal.call(
                adapter.push,
                ToolCallEvent(call_id="light", name="home_control", args={"target": "light.room"}),
            )
            portal.call(_wait_for, lambda: len(adapter.tool_responses) > 0)
            assert len(home.calls) == 1
            portal.call(adapter.push, AudioDeltaEvent(pcm24k=bytes(OUTPUT_FRAME_BYTES)))
            # State precedes the first reply frame. The losing room can wake independently.
            assert rooms[1].receive_json()["model_active"]
            assert decode_audio_frame(rooms[1].receive_bytes()).pcm == bytes(OUTPUT_FRAME_BYTES)
            rooms[0].send_json({"type": "wake_detected", "confidence": 0.8, "signature": first})
            assert rooms[0].receive_json()["awake"]
            return

        # Two unrelated simultaneous detections keep independent task and audio streams.
        for index, room in enumerate(rooms):
            assert room.receive_json()["awake"]
            room.send_bytes(
                encode_audio_frame(
                    AudioFrame(
                        FRAME_KIND_CLIENT_PCM16K,
                        0,
                        0,
                        0,
                        bytes([index + 1, 0]) * (INPUT_FRAME_BYTES // 2),
                    )
                )
            )
        portal.call(_wait_for, lambda: len(lives) == 2 and all(live.audio_in for live in lives))
        by_room = sorted(lives, key=lambda live: live.audio_in[0][0])
        for index, adapter in enumerate(by_room):
            portal.call(
                adapter.push,
                ToolCallEvent(
                    call_id="local-call", name="delegate_task", args={"task": f"room-item-{index}"}
                ),
            )
        for index, adapter in enumerate(by_room):
            portal.call(
                _wait_for,
                lambda a=adapter: any(
                    r["result"].get("status") == "completed" for r in a.tool_responses
                ),
            )
            report = next(
                r["result"]["result"]
                for r in adapter.tool_responses
                if r["result"].get("status") == "completed"
            )
            assert f"room-item-{index}" in report and f"room-item-{1 - index}" not in report


def test_local_timer_survives_live_idle_and_reconnect_without_provider_usage(
    tmp_path: Path,
) -> None:
    live = ScriptedFakeLiveAdapter(1)
    persona = load_persona(REPO_PERSONA)
    persona.config.live.idle_timeout_seconds = 0.7
    app = create_app(
        ServerSettings(poko_state_dir=tmp_path, poko_satellite_token="room", poko_wake_window_ms=0),
        persona=persona,
        live_factory=lambda: live,
    )
    with TestClient(app) as client:
        portal = client.portal
        assert portal
        headers = {"Authorization": "Bearer room"}
        hello = {
            "type": "hello",
            "satellite_id": "kitchen",
            "mode": "standby",
            "local_timers": True,
        }
        with client.websocket_connect("/ws/audio", headers=headers) as ws:
            ws.receive_json()
            ws.receive_json()
            ws.send_json(hello)
            assert ws.receive_json()["timers"] == []
            assert not ws.receive_json()["awake"]
            ws.send_json({"type": "wake_detected"})
            assert ws.receive_json()["awake"]
            assert live.config and "room_timer" in {t.name for t in live.config.tools}
            call = ToolCallEvent(
                call_id="five-minutes", name="room_timer", args={"action": "create", "seconds": 300}
            )
            portal.call(live.push, call)
            schedule = ws.receive_json()
            assert schedule["type"] == "timer_schedule" and len(schedule["timers"]) == 1
            assert not live.tool_responses
            ws.send_json({"type": "timer_ack", "token": schedule["token"], "armed": True})
            portal.call(_wait_for, lambda: bool(live.tool_responses))
            assert live.tool_responses[0]["result"]["ok"]
            portal.call(live.push, call)  # duplicated provider call
            portal.call(_wait_for, lambda: live.closed)
        with client.websocket_connect("/ws/audio", headers=headers) as ws:
            ws.receive_json()
            ws.receive_json()
            ws.send_json(hello)
            restored = ws.receive_json()
            assert [t["id"] for t in restored["timers"]] == [schedule["timers"][0]["id"]]
            assert 0 < restored["timers"][0]["remaining_ms"] < 300_000
            assert not ws.receive_json()["awake"]
            assert live.closed and live.audio_in == []


async def test_duplicate_delegate_task_is_deduplicated_and_dismiss_silences_queue(
    tmp_path: Path,
) -> None:
    live = ScriptedFakeLiveAdapter(1)
    transport = _RecordingTransport()
    ledger = TaskLedger()
    brain = AcpBrainManager(
        launchers={"agy": _FakeAcpLauncher()},
        workspace_dir=tmp_path,
        mcp_servers={},
    )
    bridge = ConversationBridge(
        conversation_id="conv-ux",
        caller_role="owner",
        persona=load_persona(REPO_PERSONA),
        ledger=ledger,
        transport=transport,
        live_factory=lambda: live,
        brain_manager=brain,
        home_executor=_FakeHomeExecutor(),
    )
    await bridge.start()
    try:
        await bridge.wake()
        # Two identical delegate_task calls with different call_ids while running -> only 1 job.
        live.push(ToolCallEvent("dup-1", "delegate_task", {"task": "MODE:SLOW 關閉臥室燈。"}))
        await _wait_for(
            lambda: any(
                r["call_id"] == "dup-1" and r["result"].get("status") == "accepted"
                for r in live.tool_responses
            )
        )
        live.push(ToolCallEvent("dup-2", "delegate_task", {"task": "MODE:SLOW 關閉臥室燈"}))
        await _wait_for(lambda: any(r["call_id"] == "dup-2" for r in live.tool_responses))
        dup_reply = next(r for r in live.tool_responses if r["call_id"] == "dup-2")
        assert dup_reply["result"]["status"] == "already_accepted"
        assert dup_reply["result"]["task_id"] == "t-1"
        assert len(ledger.list_for_conversation("conv-ux")) == 1

        # Queue two completed reports, then call dismiss_pending_reports -> neither speaks again.
        await bridge.coordinator.cancel_task("t-1")
        r2 = bridge.coordinator.register_task(
            task_id="t-2", description="查桌燈", provider_call_id="c2"
        )
        r3 = bridge.coordinator.register_task(
            task_id="t-3", description="查臥室燈", provider_call_id="c3"
        )
        await bridge.coordinator.on_task_completed("t-2", "書桌條燈已關閉。")
        await bridge.coordinator.on_task_completed("t-3", "主臥燈已關閉。")
        assert r2.delivery_status == "speaking"
        assert r3.delivery_status == "pending"
        before_responses = len(live.tool_responses)
        live.push(ToolCallEvent("stop-reports", "dismiss_pending_reports", {}))
        await _wait_for(lambda: any(r["call_id"] == "stop-reports" for r in live.tool_responses))
        dismiss_reply = next(r for r in live.tool_responses if r["call_id"] == "stop-reports")
        assert dismiss_reply["result"] == {"ok": True, "dismissed_count": 2}
        assert r2.delivery_status == "suppressed"
        assert r3.delivery_status == "suppressed"
        live.push(ModelIdleEvent())
        await asyncio.sleep(0.05)
        assert len(live.tool_responses) == before_responses + 1
        assert live.text_contexts == []
    finally:
        await bridge.close()
