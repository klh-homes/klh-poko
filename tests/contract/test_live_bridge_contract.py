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
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from klh_poko.acp.manager import AcpBrainManager, AcpLauncher, SpawnSpec
from klh_poko.audio.protocol import (
    FRAME_KIND_CLIENT_PCM16K,
    INPUT_FRAME_BYTES,
    OUTPUT_FRAME_BYTES,
    AudioFrame,
    decode_audio_frame,
)
from klh_poko.config import McpServerEntry, PersonaConfig, load_persona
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
    ToolCallEvent,
    TranscriptDeltaEvent,
)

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


async def test_phase1_milestone_second_command_reconnect_and_idle_delivery(tmp_path: Path) -> None:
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
        caller_role="owner",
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
        assert live1.tool_responses[0]["scheduling"] == "SILENT"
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
        assert live2.text_contexts == []  # Still speaking -> queued, NOT delivered yet!

        # 5. User finishes second utterance -> idle -> report delivered via fresh context on live2!
        live2.push(TranscriptDeltaEvent(role="user", text="關掉客廳燈", final=True))
        await _wait_for(lambda: len(live2.text_contexts) == 1)
        assert "working...done" in live2.text_contexts[0]

        # 6. live2 streams spoken report audio, finishes turn, client ACKs full playout -> spoken!
        live2.push(AudioDeltaEvent(pcm24k=b"\x03\x04" * (OUTPUT_FRAME_BYTES // 2)))
        live2.push(ModelIdleEvent())
        await _wait_for(lambda: len(transport.binaries) == 2)
        last_frame = decode_audio_frame(transport.binaries[-1])
        assert last_frame.stream_epoch == 1
        final_pos = last_frame.sample_pos + last_frame.sample_count

        await bridge.handle_playback_ack(
            stream_epoch=1,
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

    # Guest is denied delegation with zero ACP processes spawned.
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
