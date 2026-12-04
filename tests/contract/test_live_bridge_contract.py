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

        # 7. Sleep closes the active Live session cleanly.
        await bridge.sleep()
        assert live2.closed is True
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
        await _wait_for(lambda: "t-1" in brain.active_job_ids)

        live.push(ToolCallEvent(call_id="call-c", name="cancel_task", args={"task_id": "latest"}))
        await _wait_for(lambda: any(r["call_id"] == "call-c" for r in live.tool_responses))
        rec = ledger.get("c-cancel", "t-1")
        assert rec is not None
        assert rec.exec_status == "cancelled"
        assert rec.delivery_status == "suppressed"
    finally:
        await bridge.close()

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
