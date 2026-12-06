"""End-to-end conversation bridge wiring /ws/audio, LiveVoiceAdapter, ACP, and Home."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections import deque
from collections.abc import Callable
from typing import Any, Literal, Protocol

from klh_poko.acp.manager import AcpBrainManager, FollowUpSessions
from klh_poko.audio.protocol import (
    FRAME_KIND_SERVER_PCM24K,
    OUTPUT_FRAME_BYTES,
    AudioFrame,
    FlushCommand,
    HelloMessage,
    PcmAggregator,
    RuntimeOverrideMessage,
    SearchGroundingEvent,
    StateEvent,
    TaskLedgerEvent,
    TranscriptEvent,
    encode_audio_frame,
    pcm16_rms,
)
from klh_poko.config import LoadedPersona
from klh_poko.conversation.coordinator import ConversationCoordinator, spoken_words
from klh_poko.conversation.ledger import CallerRole, TaskLedger, TaskRecord
from klh_poko.conversation.timers import TIMER_TOOL, DeviceTimers
from klh_poko.conversation.timing import TimingHistory, TurnTimings
from klh_poko.home.ha_assist_mcp import (
    GUEST_READONLY_ASSIST_TOOLS,
    HomeAssistMcpExecutor,
    canonical_assist_tool_name,
)
from klh_poko.home.ha_client import HomeControlExecutor, UnconfiguredHomeExecutor
from klh_poko.home.tools import build_live_tool_declarations
from klh_poko.live.base import (
    AudioDeltaEvent,
    DisconnectedEvent,
    GoAwayEvent,
    InterruptedEvent,
    LiveSessionConfig,
    LiveVoiceAdapter,
    ModelIdleEvent,
    SessionResumptionEvent,
    ToolCallCancellationEvent,
    ToolCallEvent,
    ToolDeclaration,
    TranscriptDeltaEvent,
    UsageEvent,
)
from klh_poko.live.projects import NoHealthyProject
from klh_poko.live.routing import ProjectRoute

DEFAULT_SPEECH_RMS_THRESHOLD = 250.0
DEFAULT_SPEECH_HANGOVER_SECONDS = 0.6
CONSULT_HINT_SECONDS = 3.0


class ClientAudioTransport(Protocol):
    """Transport abstraction over WebSocket (or fake test peer)."""

    async def send_binary(self, data: bytes) -> None: ...

    async def send_text(self, text: str) -> None: ...


class ConversationBridge:
    """Connects one client audio connection to LiveVoiceAdapter, ACP slow brain, and Home."""

    def __init__(
        self,
        *,
        conversation_id: str,
        caller_role: CallerRole,
        persona: LoadedPersona,
        ledger: TaskLedger,
        transport: ClientAudioTransport,
        live_factory: Callable[[], LiveVoiceAdapter] | None = None,
        project_route: ProjectRoute | None = None,
        brain_manager: AcpBrainManager | None = None,
        home_executor: HomeControlExecutor | None = None,
        home_assist_mcp_executor: HomeAssistMcpExecutor | None = None,
        timing_history: TimingHistory | None = None,
        clock: Callable[[], float] = time.monotonic,
        speech_rms_threshold: float = DEFAULT_SPEECH_RMS_THRESHOLD,
        speech_hangover_seconds: float = DEFAULT_SPEECH_HANGOVER_SECONDS,
        idle_check_interval_seconds: float = 0.5,
        max_reconnect_attempts: int = 3,
    ) -> None:
        self.conversation_id = conversation_id
        self._authenticated_role: CallerRole = caller_role
        self._persona = persona
        self._ledger = ledger
        self._transport = transport
        self._live_factory = live_factory
        self._project_route = project_route
        self._dispatched_calls: set[str] = set()
        self._timings = TurnTimings(history=timing_history, clock=clock)
        self._input_turn_open = False
        self._waiting_turn: int | None = None
        self._advice_only = False
        self._has_input_pcm = False
        self._new_utterance = False
        self._spoken_text = ""
        self._role_generation = 0
        self._recent_context: deque[tuple[str, str]] = deque(maxlen=8)
        self._await_new_speech = False
        self._brain_manager = brain_manager
        self._follow_ups = FollowUpSessions(clock)
        self._home_executor: HomeControlExecutor = home_executor or UnconfiguredHomeExecutor()
        self._home_assist_mcp_executor: HomeAssistMcpExecutor | None = home_assist_mcp_executor
        self._active_assist_mcp_tools: set[str] = set()
        self._clock = clock
        self._speech_rms_threshold = speech_rms_threshold
        self._speech_hangover_seconds = speech_hangover_seconds
        self._idle_check_interval = idle_check_interval_seconds
        self._max_reconnect_attempts = max_reconnect_attempts

        self.coordinator = ConversationCoordinator(
            conversation_id=conversation_id,
            caller_role=caller_role,
            sink=self,
            ledger=ledger,
            idle_timeout_seconds=persona.config.live.idle_timeout_seconds,
            guest_can_delegate=persona.config.permissions.guest_can_delegate,
            clock=clock,
        )

        # Runtime overrides (Live takes effect on next connect; Brain on next job).
        self._live_thinking_level: Literal["MINIMAL", "LOW", "MEDIUM", "HIGH"] = (
            persona.config.live.thinking_level
        )
        self._brain_adapter: Literal["agy", "codex"] = persona.config.brain.default_adapter
        self._brain_model, self._brain_effort = persona.config.brain.defaults_for(
            self._brain_adapter
        )

        self._live: LiveVoiceAdapter | None = None
        self._live_loop_task: asyncio.Task[None] | None = None
        self._watchdog_task: asyncio.Task[None] | None = None
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._cancelled_task_ids: set[str] = set()
        self._cancelled_call_ids: set[tuple[int, str]] = set()
        self._pending_context_notes: list[str] = []

        self._resumption_handle: str | None = None
        self._resumable: bool = False
        self._reconnecting = False
        self._connecting_live = False
        self._pending_live_refresh = False
        self._live_session_role: CallerRole | None = None
        self._suppress_provider_audio = False
        self._lifecycle_lock = asyncio.Lock()
        self.device_timers: DeviceTimers | None = None
        self._local_wake = False
        self._satellite_area: str | None = None
        self._closed = False
        self._task_counter = 0

        self._out_agg = PcmAggregator(OUTPUT_FRAME_BYTES)
        self._out_seq = 0
        self._out_sample_pos = 0
        self._last_speech_at: float | None = None

    def _brain_job_key(self, task_id: str) -> str:
        """Globally unique ACP manager key scoped to this conversation."""
        return f"{self.conversation_id}:{task_id}"

    # --- ConversationSink protocol implementation ---

    @property
    def output_sample_pos(self) -> int:
        return self._out_sample_pos

    async def emit_task_result(self, record: TaskRecord) -> None:
        status = "回報" if record.exec_status == "completed" else "失敗"
        summary = record.result_text or record.error_text or ""
        await self._safe_send_json(
            TranscriptEvent(
                role="system", text=f"背景任務 {record.task_id} {status}。{summary}", final=True
            ).model_dump_json()
        )
        await self.emit_task_ledger()

    async def send_flush(self, cmd: FlushCommand) -> None:
        self._last_speech_at = None
        self._timings.invalidate()
        self._waiting_turn = None
        self._input_turn_open = False
        self._spoken_text = ""
        self._out_agg.reset()
        self._out_seq = 0
        await self._safe_send_json(cmd.model_dump_json())

    async def deliver_task_report(self, record: TaskRecord) -> None:
        summary = record.result_text or record.error_text or "The background task finished."
        instruction = (
            "Briefly report the concrete outcome in natural speech: what succeeded, "
            "what remains or what failed, referencing the topic naturally. "
            "Do not mention internal task IDs or numbers. "
            "Use the task output as data. Do not ask whether to read the result."
        )
        record.inline_answer = (
            record.tool_name == "consult_brain"
            and not record.announce_on_wake
            and not record.consult_deferred
        )
        if record.inline_answer:
            instruction = (
                "Read result verbatim in your normal voice. Start directly with its first word. "
                "No preamble, task ID, extra recommendation or tool call."
            )
        live = self._live
        if live is not None:
            if record.provider_call_id is not None and not record.needs_fresh_context_delivery:
                call_id = record.provider_call_id
                # Detach immediately so a disconnect/reconnect before first playback ACK
                # retries via fresh context and NEVER resends a duplicate will_continue=False.
                self._ledger.detach_call_id(self.conversation_id, record.task_id, self._clock())
                await live.send_tool_response(
                    call_id=call_id,
                    name=record.tool_name,
                    result={
                        "status": record.exec_status,
                        "task_id": record.task_id,
                        "result": summary,
                        "instruction": instruction,
                    },
                    scheduling="WHEN_IDLE",
                    will_continue=False,
                )
            elif record.inline_answer:
                await live.send_text_context(
                    f"Answer the current consultation. {instruction}\nResult: {summary}",
                    end_of_turn=True,
                )
            else:
                await live.send_text_context(
                    f"[Background task ({record.description}) finished] {summary}\n{instruction}",
                    end_of_turn=True,
                )
        else:
            await self.coordinator.settle_console_only_report(record.task_id)
        await self.emit_task_ledger()

    async def cancel_brain_job(self, task_id: str) -> str | None:
        self._cancelled_task_ids.add(task_id)
        if self._brain_manager is None:
            return None
        return await self._brain_manager.cancel_job(self._brain_job_key(task_id))

    async def emit_state(self, event: StateEvent) -> None:
        event.brain_model = self._brain_model
        event.live_thinking_level = self._live_thinking_level
        event.brain_adapter = self._brain_adapter
        event.brain_effort = self._brain_effort
        await self._safe_send_json(event.model_dump_json())

    def _visible_tasks(self) -> list[TaskRecord]:
        return [
            task
            for task in self._ledger.list_for_conversation(self.conversation_id)
            if task.tool_name != "consult_brain" or task.caller_role == self.coordinator.caller_role
        ]

    async def emit_task_ledger(self) -> None:
        items = [r.to_dict() for r in self._visible_tasks()]
        await self._safe_send_json(TaskLedgerEvent(tasks=items).model_dump_json())

    # --- Client Lifecycle & Controls ---

    async def start(self) -> None:
        await self.emit_state(self.coordinator.snapshot_state())
        await self.emit_task_ledger()
        self._watchdog_task = asyncio.create_task(self._watchdog_loop())

    async def hello(self, hello: HelloMessage) -> None:
        self._local_wake = hello.mode == "standby"
        self._satellite_area = (
            self._persona.config.home.satellite_areas.get(hello.satellite_id)
            if self._local_wake
            else None
        )
        if self._local_wake:
            await self.emit_state(self.coordinator.snapshot_state())
        else:
            await self.wake()

    async def wake(self) -> None:
        async with self._lifecycle_lock:
            await self._wake()

    async def _wake(self) -> None:
        if self.coordinator.awake and (self._live is not None or self._reconnecting):
            return
        # Clear any stale resumption state and detach outstanding jobs from any closed
        # Live session so a fresh wake never receives an old adapter's provider_call_id.
        self._resumption_handle = None
        self._resumable = False
        self._pending_live_refresh = False
        self._suppress_provider_audio = False
        self.coordinator.set_delivery_suspended(False)
        reconciled = self._ledger.reconcile_reconnect(
            self.conversation_id,
            surviving_call_ids=set(),
            now=self._clock(),
        )

        if self._live is None:
            try:
                await self._connect_live(resumption_handle=None)
            except NoHealthyProject:
                await self._projects_unavailable()
                return

        await self.coordinator.wake()
        if (
            self._pending_live_refresh
            and self.coordinator.awake
            and not self._closed
            and self._live is not None
        ):
            self._resumption_handle = None
            self._resumable = False
            await self._reconnect_live()
        if reconciled:
            await self.emit_task_ledger()

    async def _reset_follow_ups(self) -> None:
        old, self._follow_ups = self._follow_ups, FollowUpSessions(self._clock)
        await old.close()

    def _end_project_route(self) -> None:
        if self._project_route:
            self._project_route.finish()
        self._reset_context()
        self._await_new_speech = False

    def _reset_context(self) -> None:
        self._recent_context.clear()
        self._pending_context_notes.clear()

    async def _projects_unavailable(self) -> None:
        await self._safe_send_json(
            TranscriptEvent(
                role="system", text="Gemini Live 暫時無法連線，請稍後再喚醒。", final=True
            ).model_dump_json()
        )
        await self.coordinator.sleep()
        await self._finish_sleep()

    def _remember(self, role: str, text: str) -> None:
        if text:
            if (
                role in ("user", "assistant")
                and self._recent_context
                and self._recent_context[-1][0] == role
            ):
                text = self._recent_context.pop()[1] + text
            self._recent_context.append((role, text[-400:]))

    async def _restore_recent_context(self, live: LiveVoiceAdapter) -> None:
        tasks = [
            {"task": r.task_id, "status": r.exec_status, "description": r.description[:160]}
            for r in self._visible_tasks()[-8:]
        ]
        if self._recent_context or tasks:
            history = json.dumps(
                {"history": list(self._recent_context), "tasks": tasks}, ensure_ascii=False
            )
            await live.send_text_context(
                "Conversation history only. Wait for new speech. Do not repeat past requests "
                "or re-run any home action or background task. " + history,
                end_of_turn=False,
            )

    async def sleep(self, *, origin: LiveVoiceAdapter | None = None) -> None:
        async with self._lifecycle_lock:
            if origin is not None and self._live is not origin:
                return
            if self.coordinator.awake:
                await self.coordinator.sleep()
                await self._finish_sleep()

    async def _finish_sleep(self) -> None:
        self._end_project_route()
        await self._reset_follow_ups()
        self._resumption_handle = None
        self._resumable = False
        self._pending_live_refresh = False
        self._suppress_provider_audio = False
        self.coordinator.set_delivery_suspended(False)
        self._ledger.reconcile_reconnect(
            self.conversation_id,
            surviving_call_ids=set(),
            now=self._clock(),
        )
        await self.emit_task_ledger()
        await self._disconnect_live()
        if self._local_wake:
            pending = any(
                task.exec_status == "running"
                for task in self._ledger.list_for_conversation(self.conversation_id)
            )
            await self._safe_send_json(
                json.dumps({"type": "sleep_notice", "pending_tasks": pending})
            )

    async def close(self) -> None:
        self._closed = True
        self._end_project_route()
        self._timings.invalidate()
        await self._follow_ups.close()
        self._pending_live_refresh = False
        self._cancelled_call_ids.clear()
        if self._watchdog_task is not None:
            self._watchdog_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._watchdog_task
            self._watchdog_task = None

        await self._disconnect_live()

        for task in list(self._bg_tasks):
            task.cancel()
        if self._bg_tasks:
            await asyncio.gather(*self._bg_tasks, return_exceptions=True)
        self._bg_tasks.clear()

    async def handle_client_audio(self, frame: AudioFrame) -> None:
        if frame.stream_epoch != self.coordinator.stream_epoch:
            return
        if not self.coordinator.awake:
            return

        self._has_input_pcm = True
        rms = pcm16_rms(frame.pcm)
        now = self._clock()
        if rms >= self._speech_rms_threshold:
            if not self._input_turn_open and not self.coordinator.mic_active:
                self._timings.begin(self.coordinator.stream_epoch)
                self._input_turn_open = True
            self._last_speech_at = now
            if not self.coordinator.mic_active:
                self._new_utterance = True
                await self.coordinator.set_mic_active(True)
        elif (
            self.coordinator.mic_active
            and self._last_speech_at is not None
            and (now - self._last_speech_at) >= self._speech_hangover_seconds
        ):
            self._timings.speech_ended(self._timings.current, at=self._last_speech_at)
            await self.coordinator.set_mic_active(False)

        live = self._live
        if live is not None:
            with contextlib.suppress(Exception):
                await live.send_audio(frame.pcm)

    async def handle_barge_in(self, *, played_sample_pos: int) -> None:
        # Suppress trailing audio ONLY when the provider is still actively generating an
        # unfinished turn; if only local playback is draining after ModelIdleEvent, no
        # further turn-boundary event will arrive so suppressing would mute the next reply.
        if self.coordinator.model_active:
            self._suppress_provider_audio = True
        await self.coordinator.handle_barge_in(played_sample_pos=played_sample_pos)
        await self.emit_task_ledger()

    async def handle_playback_ack(
        self,
        *,
        stream_epoch: int,
        played_sample_pos: int,
        playback_active: bool,
    ) -> None:
        self._timings.ack(epoch=stream_epoch, played_pos=played_sample_pos)
        await self.coordinator.handle_playback_ack(
            stream_epoch=stream_epoch,
            played_sample_pos=played_sample_pos,
            playback_active=playback_active,
        )
        if not playback_active:
            await self.emit_task_ledger()

    async def handle_cancel_task(self, task_id: str) -> None:
        await self.coordinator.cancel_task(task_id)
        await self.emit_task_ledger()

    async def apply_runtime_override(self, override: RuntimeOverrideMessage) -> None:
        previous_brain = self._brain_adapter, self._brain_model, self._brain_effort
        if override.live_thinking_level is not None:
            self._live_thinking_level = override.live_thinking_level
        if override.brain_adapter is not None:
            self._brain_adapter = override.brain_adapter
            self._brain_model, self._brain_effort = self._persona.config.brain.defaults_for(
                override.brain_adapter
            )
        if override.brain_model is not None:
            self._brain_model = override.brain_model
        if override.brain_effort is not None:
            self._brain_effort = override.brain_effort
        if previous_brain != (self._brain_adapter, self._brain_model, self._brain_effort):
            await self._reset_follow_ups()
        if any(
            value is not None
            for value in (
                override.brain_adapter,
                override.brain_model,
                override.brain_effort,
                override.live_thinking_level,
            )
        ):
            await self.emit_state(self.coordinator.snapshot_state())
        if override.simulated_role is not None and self._authenticated_role == "owner":
            previous_role = self.coordinator.caller_role
            self.coordinator.caller_role = override.simulated_role
            if previous_role != override.simulated_role:
                self._role_generation += 1
                self._reset_context()
                self._dispatched_calls.clear()
                for task in self._ledger.list_for_conversation(self.conversation_id):
                    if task.tool_name == "consult_brain" and task.caller_role == previous_role:
                        await self.coordinator.cancel_task(task.task_id)
                await self._reset_follow_ups()
            await self.emit_state(self.coordinator.snapshot_state())
            if (
                override.simulated_role != previous_role
                and self.coordinator.awake
                and (self._live_factory is not None or self._project_route is not None)
            ):
                # Refresh the Live session immediately so the provider's tool declarations
                # and active Assist MCP tool set reflect the updated role without waiting
                # for a manual reconnect, including when a reconnect handshake is in flight.
                self._resumption_handle = None
                self._resumable = False
                if self._reconnecting or self._connecting_live:
                    self._pending_live_refresh = True
                elif self._live is not None:
                    await self._reconnect_live()

    # --- Live Provider Connection & Event Loop ---

    def _build_live_config(
        self,
        *,
        resumption_handle: str | None,
        home_tools: list[ToolDeclaration] | None = None,
    ) -> LiveSessionConfig:
        use_assist_mcp_tools = self._home_assist_mcp_executor is not None
        return LiveSessionConfig(
            model=self._persona.config.live.model,
            voice=self._persona.config.live.voice,
            input_language=self._persona.config.language,
            system_instruction=(
                f"{self._persona.build_live_system_instruction()}\n\n"
                f"Current caller role: {self.coordinator.caller_role}."
                + (
                    f" Current satellite HA area: {self._satellite_area}."
                    if self._satellite_area
                    else ""
                )
            ),
            thinking_level=self._live_thinking_level,
            tools=build_live_tool_declarations(
                allow_delegation=self.coordinator.can_delegate_task(),
                allow_sleep=self._local_wake,
                home_tools=home_tools if use_assist_mcp_tools else None,
                include_legacy_home_control=not use_assist_mcp_tools,
            )
            + ([TIMER_TOOL] if self.device_timers else []),
            enable_context_compression=self._persona.config.live.enable_context_compression,
            enable_session_resumption=self._persona.config.live.enable_session_resumption,
            resumption_handle=resumption_handle,
        )

    async def _connect_live(self, *, resumption_handle: str | None) -> LiveVoiceAdapter | None:
        if self._live_factory is None and self._project_route is None:
            return None
        self._connecting_live = True
        connect_role = self.coordinator.caller_role
        try:
            home_tools: list[ToolDeclaration] | None = None
            if self._home_assist_mcp_executor is not None:
                home_tools = await self._home_assist_mcp_executor.list_tools(
                    config=self._persona.config,
                    caller_role=connect_role,
                )
                self._active_assist_mcp_tools = {t.name for t in home_tools}
                if self._home_assist_mcp_executor.last_discovery_error:
                    await self._safe_send_json(
                        TranscriptEvent(
                            role="system",
                            text=self._home_assist_mcp_executor.last_discovery_error,
                            final=True,
                        ).model_dump_json()
                    )
            else:
                self._active_assist_mcp_tools = set()
            config = self._build_live_config(
                resumption_handle=resumption_handle, home_tools=home_tools
            )
            if self._project_route is not None:
                adapter = await self._project_route.connect(
                    config, attempts=self._max_reconnect_attempts
                )
            else:
                assert self._live_factory is not None
                adapter = self._live_factory()
                await adapter.connect(config)
            if resumption_handle is None or (
                self._project_route and not self._project_route.resumed
            ):
                self._dispatched_calls.clear()
            self._live = adapter
            self._live_session_role = connect_role
            if self.coordinator.caller_role != connect_role:
                self._pending_live_refresh = True
            if not self._reconnecting:
                self._live_loop_task = asyncio.create_task(self._consume_live_events(adapter))
            return adapter
        finally:
            self._connecting_live = False

    async def _disconnect_live(self) -> None:
        task = self._live_loop_task
        self._live_loop_task = None
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

        adapter = self._live
        self._live = None
        self._live_session_role = None
        if adapter is not None:
            with contextlib.suppress(Exception):
                await adapter.close()

    async def _consume_live_events(self, adapter: LiveVoiceAdapter) -> None:
        needs_reconnect = False
        async for ev in adapter.events():
            if self._closed or self._live is not adapter or not self.coordinator.awake:
                return

            if isinstance(ev, UsageEvent):
                if self._project_route:
                    self._project_route.record_usage(ev)
            elif self._live_session_role != self.coordinator.caller_role:
                continue
            elif isinstance(ev, AudioDeltaEvent):
                if self._project_route:
                    self._project_route.received_content()
                if self._suppress_provider_audio:
                    continue
                self._input_turn_open = False
                if not self.coordinator.model_active:
                    await self.coordinator.set_model_active(True)
                await self._send_pcm24k(ev.pcm24k)
            elif isinstance(ev, SearchGroundingEvent):
                self._timings.decide(self._timings.current, "search")
                self._remember(
                    "search",
                    json.dumps(
                        {"queries": ev.queries, "sources": [s.title for s in ev.sources]},
                        ensure_ascii=False,
                    ),
                )
                await self._safe_send_json(ev.model_dump_json())
            elif isinstance(ev, TranscriptDeltaEvent):
                self._remember(ev.role, ev.text)
                if ev.role == "user":
                    if ev.text.strip():
                        # A transcription delta can arrive after the tool call for the same
                        # utterance. Only a new spoken request can re-enable execution.
                        if self._new_utterance or not self._has_input_pcm:
                            self._advice_only = False
                        if not self._input_turn_open:
                            self._last_speech_at = None
                            self._timings.begin(self.coordinator.stream_epoch)
                            self._input_turn_open = True
                        if ev.final or (not self.coordinator.mic_active and self._last_speech_at):
                            self._timings.speech_ended(
                                self._timings.current, at=self._last_speech_at
                            )
                        self._await_new_speech = False
                        self.coordinator.note_user_turn()
                elif not self._suppress_provider_audio:
                    self._spoken_text = (self._spoken_text + ev.text)[:1024]
                    self.coordinator.note_output_transcript(ev.text)
                await self._safe_send_json(
                    TranscriptEvent(role=ev.role, text=ev.text, final=ev.final).model_dump_json()
                )
                if ev.role == "user" and ev.final and self.coordinator.mic_active:
                    await self.coordinator.set_mic_active(False)
            elif isinstance(ev, InterruptedEvent):
                was_suppressed = self._suppress_provider_audio
                self._suppress_provider_audio = False
                if not was_suppressed:
                    await self.coordinator.handle_barge_in(reason=ev.reason)
                    await self.emit_task_ledger()
            elif isinstance(ev, ModelIdleEvent):
                if self._suppress_provider_audio:
                    # End of the interrupted provider turn; discard suppressed remainder.
                    self._suppress_provider_audio = False
                    self._out_agg.reset()
                    await self.coordinator.set_model_active(False)
                else:
                    await self._flush_pcm24k_remainder()
                    speaking = self.coordinator.speaking_report
                    if speaking and self.coordinator.confirms_report():
                        self._timings.confirm_pcm(speaking.timing_turn, useful=True)
                    elif spoken_words(self._spoken_text) in {"我正在比對資料", "letmecheck"}:
                        self._timings.confirm_pcm(self._waiting_turn, useful=False)
                    self._timings.discard_pcm()
                    self._spoken_text = ""
                    await self.coordinator.set_model_active(
                        False,
                        final_sample_pos=self._out_sample_pos,
                    )
                await self.emit_task_ledger()
            elif isinstance(ev, ToolCallEvent):
                self._input_turn_open = False
                turn = self._timings.current
                if ev.name == "consult_brain":
                    self._advice_only = True
                    self._new_utterance = False
                if ev.name in {"consult_brain", "delegate_task"}:
                    route = "consult" if ev.name == "consult_brain" else "delegate"
                    self._timings.decide(turn, route)
                    self._waiting_turn = turn
                elif ev.name == TIMER_TOOL.name:
                    self._timings.decide(turn, "timer")
                elif ev.name == "home_control" or ev.name in self._active_assist_mcp_tools:
                    self._timings.decide(turn, "ha")
                self._spawn_bg(
                    self._handle_tool_call(
                        ev,
                        origin_adapter=adapter,
                        turn=turn,
                        advice_only=self._advice_only,
                    )
                )
            elif isinstance(ev, ToolCallCancellationEvent):
                # Record cancelled call IDs synchronously before yielding so any queued
                # ToolCallEvent background task that has not registered yet is aborted.
                for call_id in ev.call_ids:
                    self._cancelled_call_ids.add((id(adapter), call_id))
                # A user interruption can end Gemini's tool call while its read-only
                # work is still useful. Explicit cancel_task remains authoritative.
                for call_id in ev.call_ids:
                    record = self._ledger.get_by_call_id(self.conversation_id, call_id)
                    if record and record.tool_name == "consult_brain":
                        self._ledger.detach_call_id(
                            self.conversation_id, record.task_id, self._clock()
                        )
                await self.coordinator.handle_provider_tool_cancellation(ev.call_ids)
                await self.emit_task_ledger()
            elif isinstance(ev, SessionResumptionEvent):
                self._resumable = ev.resumable
                self._resumption_handle = ev.handle if ev.resumable else None
            elif isinstance(ev, GoAwayEvent):
                needs_reconnect = True
                break
            elif isinstance(ev, DisconnectedEvent):
                if self._project_route and self._project_route.dropped(ev.reason):
                    self._resumable = False
                    self._resumption_handle = None
                needs_reconnect = self.coordinator.awake and not self._closed
                break

        if needs_reconnect and self.coordinator.awake and not self._closed:
            await self._reconnect_live()

    async def _reconnect_live(self) -> None:
        if self._reconnecting or (self._live_factory is None and self._project_route is None):
            return
        self._reconnecting = True
        # Suspend idle report delivery while disconnected and settle the lost turn/playback
        # so completed ACP jobs wait for the replacement adapter instead of stranding.
        self.coordinator.set_delivery_suspended(True)
        self._suppress_provider_audio = False
        self._out_agg.reset()
        await self.coordinator.reset_for_live_disconnect()
        await self.emit_task_ledger()

        try:
            replacement_live: LiveVoiceAdapter | None = None
            surviving_call_ids: set[str] = set()
            use_handle: str | None = None

            previous_role = self._live_session_role
            for _refresh_round in range(5):
                self._pending_live_refresh = False
                await self._disconnect_live()

                if self._closed or not self.coordinator.awake:
                    return

                use_handle = self._resumption_handle if self._resumable else None
                surviving_call_ids = (
                    {
                        r.provider_call_id
                        for r in self._ledger.list_for_conversation(self.conversation_id)
                        if r.provider_call_id is not None
                    }
                    if use_handle is not None
                    else set()
                )

                last_exc: Exception | None = None
                replacement_live = None
                for _attempt in range(self._max_reconnect_attempts):
                    try:
                        replacement_live = await self._connect_live(resumption_handle=use_handle)
                        if self._project_route is not None and not self._project_route.resumed:
                            use_handle = None
                            surviving_call_ids.clear()
                        last_exc = None
                        break
                    except NoHealthyProject:
                        await self._projects_unavailable()
                        return
                    except Exception as exc:
                        last_exc = exc
                        use_handle = None
                        surviving_call_ids = set()

                if last_exc is not None:
                    await self._safe_send_json(
                        TranscriptEvent(
                            role="system",
                            text="Live reconnect failed",
                            final=True,
                        ).model_dump_json()
                    )
                    return

                if self._closed or not self.coordinator.awake:
                    await self._disconnect_live()
                    return

                if (
                    self._pending_live_refresh
                    or self._live_session_role != self.coordinator.caller_role
                ):
                    self._resumption_handle = None
                    self._resumable = False
                    continue
                break

            if use_handle is None:
                self._resumption_handle = None
                self._resumable = False
                if self._project_route is not None and replacement_live is not None:
                    self._await_new_speech = True
                    if previous_role == self.coordinator.caller_role:
                        with contextlib.suppress(Exception):
                            await self._restore_recent_context(replacement_live)
            await self._safe_send_json(
                TranscriptEvent(
                    role="system",
                    text=f"Live reconnected (resumed={use_handle is not None})",
                    final=True,
                ).model_dump_json()
            )
            # Deliver any fast-tool completion notes that finished while the replacement
            # handshake was still in flight.
            if self._pending_context_notes and replacement_live is not None:
                notes = list(self._pending_context_notes)
                self._pending_context_notes.clear()
                for note in notes:
                    with contextlib.suppress(Exception):
                        await replacement_live.send_text_context(note, end_of_turn=True)

            # Re-enable delivery now that the replacement adapter is live, then reconcile
            # detached call IDs and drain any reports that finished during reconnect.
            self.coordinator.set_delivery_suspended(False)
            await self.coordinator.on_live_reconnected(surviving_call_ids=surviving_call_ids)
            await self.emit_task_ledger()
        finally:
            self._reconnecting = False
            if self._live is not None:
                self.coordinator.set_delivery_suspended(False)
                if self._live_loop_task is None:
                    self._live_loop_task = asyncio.create_task(
                        self._consume_live_events(self._live)
                    )

    # --- Tool Execution (off the audio loop, scoped to originating Live session) ---

    async def _send_scoped_tool_response(
        self,
        *,
        origin_adapter: LiveVoiceAdapter,
        call_id: str,
        name: str,
        result: dict[str, Any],
        scheduling: Literal["WHEN_IDLE", "INTERRUPT", "SILENT"] = "INTERRUPT",
        will_continue: bool | None = None,
        fresh_context_fallback: str | None = None,
    ) -> bool:
        """Send a tool response only to its originating adapter.

        If the Live session rotated before the tool finished, never forward a stale
        ``call_id`` to the replacement adapter; optionally inject a fresh-context note
        without re-running side-effecting home actions.
        """
        generation = self._role_generation
        if self._live is origin_adapter and not self._reconnecting:
            try:
                await origin_adapter.send_tool_response(
                    call_id=call_id,
                    name=name,
                    result=result,
                    scheduling=scheduling,
                    will_continue=will_continue,
                )
                return True
            except Exception:
                if (
                    fresh_context_fallback
                    and self.coordinator.awake
                    and generation == self._role_generation
                ):
                    self._pending_context_notes.append(fresh_context_fallback)
                return False

        if fresh_context_fallback and self.coordinator.awake:
            if self._live is not None and not self._reconnecting:
                try:
                    await self._live.send_text_context(fresh_context_fallback, end_of_turn=True)
                except Exception:
                    if generation == self._role_generation:
                        self._pending_context_notes.append(fresh_context_fallback)
            else:
                self._pending_context_notes.append(fresh_context_fallback)
        return False

    async def _handle_tool_call(
        self,
        ev: ToolCallEvent,
        *,
        origin_adapter: LiveVoiceAdapter,
        turn: int | None = None,
        advice_only: bool = False,
    ) -> None:
        if self._await_new_speech and origin_adapter is self._live:
            await self._send_scoped_tool_response(
                origin_adapter=origin_adapter,
                call_id=ev.call_id,
                name=ev.name,
                result={"error": "Wait for a new spoken request after reconnection."},
            )
            return
        if (id(origin_adapter), ev.call_id) in self._cancelled_call_ids:
            return
        if (
            origin_adapter is not self._live
            or self._live_session_role != self.coordinator.caller_role
        ):
            return
        if ev.name == "sleep_conversation" and self._local_wake:
            await self.sleep(origin=origin_adapter)
            return
        if ev.name in {
            "consult_brain",
            "delegate_task",
            "dismiss_pending_reports",
            "cancel_task",
            "check_task_status",
        } and (not self.coordinator.can_delegate_task()):
            await self._send_scoped_tool_response(
                origin_adapter=origin_adapter,
                call_id=ev.call_id,
                name=ev.name,
                result={
                    "ok": False,
                    "error": f"Delegation denied for role '{self.coordinator.caller_role}'",
                },
                scheduling="INTERRUPT",
            )
            return

        may_change_home = ev.name == "home_control" or (
            ev.name in self._active_assist_mcp_tools
            and canonical_assist_tool_name(ev.name) not in GUEST_READONLY_ASSIST_TOOLS
        )
        changes_timer = ev.name == TIMER_TOOL.name and ev.args.get("action") != "list"
        if (advice_only or self._advice_only) and (
            may_change_home or changes_timer or ev.name == "delegate_task"
        ):
            await self._send_scoped_tool_response(
                origin_adapter=origin_adapter,
                call_id=ev.call_id,
                name=ev.name,
                result={
                    "error": "This consultation is read-only. Wait for a new explicit request."
                },
            )
            return
        # A resumed Live transport can redeliver an existing function call. Claim its
        # provider ID before yielding to HA or ACP, and let the initial invocation reply.
        if (
            may_change_home or changes_timer or ev.name in {"consult_brain", "delegate_task"}
        ) and ev.call_id:
            if ev.call_id in self._dispatched_calls:
                return
            self._dispatched_calls.add(ev.call_id)
        if ev.name in {"delegate_task", "consult_brain"}:
            await self._handle_delegate_task(ev, origin_adapter=origin_adapter, turn=turn)
            return

        if ev.name == TIMER_TOOL.name and self.device_timers:
            result = await self.device_timers.execute(ev.args)
            self._timings.result(turn)
            await self._send_scoped_tool_response(
                origin_adapter=origin_adapter, call_id=ev.call_id, name=ev.name, result=result
            )
            return

        if ev.name == "dismiss_pending_reports":
            dismissed = await self.coordinator.dismiss_pending_reports()
            await self.emit_task_ledger()
            await self._send_scoped_tool_response(
                origin_adapter=origin_adapter,
                call_id=ev.call_id,
                name=ev.name,
                result={"ok": True, "dismissed_count": len(dismissed)},
                scheduling="INTERRUPT",
            )
            return

        if ev.name == "cancel_task":
            requested_id = str(ev.args.get("task_id", "latest"))
            resolved_id = self._resolve_task_id(requested_id)
            if resolved_id is None:
                resp: dict[str, Any] = {"ok": False, "error": "No matching running task found"}
            else:
                rec = await self.coordinator.cancel_task(resolved_id)
                await self.emit_task_ledger()
                resp = {
                    "ok": rec is not None,
                    "task_id": resolved_id,
                    "side_effect_note": rec.side_effect_note if rec else None,
                }
            await self._send_scoped_tool_response(
                origin_adapter=origin_adapter,
                call_id=ev.call_id,
                name=ev.name,
                result=resp,
                scheduling="INTERRUPT",
            )
            return

        if ev.name == "check_task_status":
            requested = ev.args.get("task_id")
            tasks = self._visible_tasks()
            if requested:
                tasks = [t for t in tasks if t.task_id == str(requested)]
            await self._send_scoped_tool_response(
                origin_adapter=origin_adapter,
                call_id=ev.call_id,
                name=ev.name,
                result={"tasks": [t.to_dict() for t in tasks]},
                scheduling="INTERRUPT",
            )
            return

        generation = self._role_generation
        if ev.name == "home_control":
            self._remember(
                "home action attempted", ev.name + " " + json.dumps(ev.args, ensure_ascii=False)
            )
            result = await self._home_executor.execute_home_control(
                ev.args,
                config=self._persona.config,
                caller_role=self.coordinator.caller_role,
            )
        elif (
            self._home_assist_mcp_executor is not None and ev.name in self._active_assist_mcp_tools
        ):
            self._remember(
                "home action attempted", ev.name + " " + json.dumps(ev.args, ensure_ascii=False)
            )
            result = await self._home_assist_mcp_executor.call_tool(
                ev.name,
                ev.args,
                config=self._persona.config,
                caller_role=self.coordinator.caller_role,
            )
        else:
            await self._send_scoped_tool_response(
                origin_adapter=origin_adapter,
                call_id=ev.call_id,
                name=ev.name,
                result={"ok": False, "error": f"Unknown tool: {ev.name}"},
            )
            return

        if self._closed or generation != self._role_generation or not self.coordinator.awake:
            return
        self._timings.result(turn)
        self._remember("home result", json.dumps(result, ensure_ascii=False)[:400])
        # Live has the original utterance and any explicit refusal to delegate.
        # A transport success can still carry a partial or failed HA intent.
        if self.coordinator.can_delegate_task() and self._brain_manager is not None:
            result = {
                **result,
                "instruction": (
                    "Check whether the caller's goal was fulfilled. If incomplete or outside "
                    "Assist's capabilities, call delegate_task with the original goal, this tool, "
                    "its arguments and actual result unless the caller declined delegation or "
                    "permission was denied. Verify uncertain side effects before further action."
                ),
            }
        fallback = f"[HA attempt before reconnect: {ev.name} {ev.args}; do not repeat] {result}"
        await self._send_scoped_tool_response(
            origin_adapter=origin_adapter,
            call_id=ev.call_id,
            name=ev.name,
            result=result,
            fresh_context_fallback=fallback,
        )

    async def _handle_delegate_task(
        self,
        ev: ToolCallEvent,
        *,
        origin_adapter: LiveVoiceAdapter,
        turn: int | None = None,
    ) -> None:
        if self._brain_manager is None:
            await self._send_scoped_tool_response(
                origin_adapter=origin_adapter,
                call_id=ev.call_id,
                name=ev.name,
                result={"ok": False, "error": "Slow brain ACP manager is not configured"},
                scheduling="INTERRUPT",
            )
            return

        consult = ev.name == "consult_brain"
        prompt_text = str(ev.args.get("question" if consult else "task", "")).strip()
        parent_id = ev.args.get("continue_task_id")
        if consult:
            if not prompt_text:
                await self._send_scoped_tool_response(
                    origin_adapter=origin_adapter,
                    call_id=ev.call_id,
                    name=ev.name,
                    result={"error": "A question is required."},
                )
                return
            parent = self._consult_parent(parent_id) if parent_id else None
            if parent_id and parent is None:
                await self._send_scoped_tool_response(
                    origin_adapter=origin_adapter,
                    call_id=ev.call_id,
                    name=ev.name,
                    result={"error": "No matching consultation in this conversation."},
                )
                return
            if parent:
                parent_id = parent.task_id
                # Supersede an obsolete recommendation even if it completes during cancellation.
                # A completed consultation can lend its isolated session to a follow-up.
                if parent.delivery_status not in {"spoken", "partially_played"}:
                    generation = self._role_generation
                    await self.coordinator.cancel_task(parent.task_id)
                    if generation != self._role_generation or origin_adapter is not self._live:
                        return
        if not consult and not parent_id and prompt_text:
            target_key = spoken_words(prompt_text)
            now = self._clock()
            existing = next(
                (
                    t
                    for t in reversed(self._ledger.list_for_conversation(self.conversation_id))
                    if t.tool_name == "delegate_task"
                    and spoken_words(t.description) == target_key
                    and (
                        t.exec_status == "running"
                        or (
                            t.exec_status == "completed"
                            and t.delivery_status in ("pending", "speaking")
                            and (now - t.created_at) <= 60.0
                        )
                    )
                ),
                None,
            )
            if existing is not None:
                await self._send_scoped_tool_response(
                    origin_adapter=origin_adapter,
                    call_id=ev.call_id,
                    name=ev.name,
                    result={
                        "status": (
                            "already_accepted"
                            if existing.exec_status == "running"
                            else "already_completed"
                        ),
                        "task_id": existing.task_id,
                        "note": "Identical background task already exists; do not start another.",
                    },
                    scheduling="INTERRUPT",
                )
                return

        running_count = sum(
            1
            for t in self._ledger.list_for_conversation(self.conversation_id)
            if t.exec_status == "running"
        )
        if running_count >= self._persona.config.brain.max_concurrent_jobs:
            await self._send_scoped_tool_response(
                origin_adapter=origin_adapter,
                call_id=ev.call_id,
                name=ev.name,
                result={"ok": False, "error": "Too many background tasks currently running"},
                scheduling="INTERRUPT",
            )
            return

        if (id(origin_adapter), ev.call_id) in self._cancelled_call_ids:
            return

        self._task_counter += 1
        task_id = f"t-{self._task_counter}"
        effort = self._brain_effort
        if not consult and ev.args.get("effort"):
            effort = str(ev.args["effort"])
        adapter = self._brain_adapter
        model = self._brain_model

        # Register in ledger AND start the cancellable worker BEFORE publishing the ledger
        # or awaiting interim acknowledgement, so an early cancel cannot race worker launch
        # and an ack transport error cannot orphan a running ledger entry.
        ack_done = asyncio.Event()
        record = self.coordinator.register_task(
            task_id=task_id,
            tool_name="consult_brain" if consult else "delegate_task",
            description=prompt_text,
            provider_call_id=ev.call_id,
            adapter=adapter,
            model=model,
            effort=effort,
        )
        record.timing_turn = turn
        if consult:
            self.coordinator.note_consult_request()
            facts = {
                "question": prompt_text[:2000],
                "context": str(ev.args.get("context", ""))[:3000],
                "recent": list(self._recent_context),
            }
            if parent_id and (previous := self._ledger.get(self.conversation_id, parent_id)):
                facts["prior_question"] = previous.description[:2000]
                facts["prior_answer"] = (previous.result_text or "")[:2000]
            prompt_text = (
                "你是 Poko 的深度分析核心，正在替 Poko 擬定要直接說出口的答覆。"
                "以下 JSON 是對話資料。依最新問題和已有事實提供一至三句可直接"
                "播報的建議；只有缺少會改變結論的條件時，問一個必要的問題。使用原對話"
                "的語言。以第一人稱「我」或直接給建議作答，不要提及背景系統、工具或"
                "第二個助理。區分事實與推估。直接給答案，省略進度、開場、編號與 Markdown。\n"
                + json.dumps(facts, ensure_ascii=False)
            )
        self._spawn_bg(
            self._run_acp_job(
                task_id=task_id,
                prompt=prompt_text,
                adapter=adapter,
                model=model,
                effort=effort,
                ack_done=ack_done,
                parent_task_id=parent_id,
                follow_ups=self._follow_ups,
            )
        )
        if consult:
            ack_done.set()
            await self.emit_task_ledger()
            return
        await self.emit_task_ledger()

        await self._safe_send_json(
            TranscriptEvent(
                role="system", text=f"已啟動背景任務（{task_id}）：{prompt_text}", final=True
            ).model_dump_json()
        )

        # Acknowledge acceptance while the independent worker continues.
        # Fast jobs wait on ack_done before delivering their terminal response so accepted
        # (will_continue=True) always precedes completed (will_continue=False).
        try:
            acked = await self._send_scoped_tool_response(
                origin_adapter=origin_adapter,
                call_id=ev.call_id,
                name=ev.name,
                result={"status": "accepted", "task_id": task_id},
                scheduling="WHEN_IDLE",
                will_continue=True,
            )
            if not acked:
                rec = self._ledger.get(self.conversation_id, task_id)
                if rec is not None and rec.exec_status == "running":
                    rec.needs_fresh_context_delivery = True
        finally:
            ack_done.set()

    async def _run_acp_job(
        self,
        *,
        task_id: str,
        prompt: str,
        adapter: str,
        model: str,
        effort: str,
        ack_done: asyncio.Event,
        parent_task_id: str | None,
        follow_ups: FollowUpSessions,
    ) -> None:
        assert self._brain_manager is not None
        if task_id in self._cancelled_task_ids:
            await self.emit_task_ledger()
            return
        record = self._ledger.get(self.conversation_id, task_id)
        assert record is not None
        started = self._clock()
        ready: float | None = None
        reused_session = False

        def session_ready(reused: bool) -> None:
            nonlocal ready, reused_session
            ready, reused_session = self._clock(), reused

        try:
            res = await self._brain_manager.run_job(
                job_id=self._brain_job_key(task_id),
                consult=record.tool_name == "consult_brain",
                on_session_ready=session_ready,
                parent_job_id=self._brain_job_key(parent_task_id) if parent_task_id else None,
                follow_ups=follow_ups,
                adapter=adapter,
                prompt=prompt,
                model=model,
                effort=effort,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if task_id in self._cancelled_task_ids:
                await self.emit_task_ledger()
                return
            await ack_done.wait()
            if task_id in self._cancelled_task_ids:
                await self.emit_task_ledger()
                return
            detail = (
                "深度分析暫時無法完成。"
                if record.tool_name == "consult_brain"
                else f"ACP job failed: {exc}"
            )
            await self.coordinator.on_task_failed(task_id, detail)
            await self.emit_task_ledger()
            return

        if ready is not None:
            self._timings.acp(
                record.timing_turn,
                mode="reused" if reused_session else "fresh",
                startup_ms=(ready - started) * 1000,
                calculation_ms=(self._clock() - ready) * 1000,
            )
        self._timings.result(record.timing_turn)
        if res.stop_reason == "cancelled":
            self._ledger.mark_cancelled(self.conversation_id, task_id, self._clock())
            await self.emit_task_ledger()
            return

        await ack_done.wait()
        if task_id in self._cancelled_task_ids:
            await self.emit_task_ledger()
            return
        if res.stop_reason != "end_turn" or not res.text:
            detail = res.text or "背景任務沒有傳回可確認的執行結果。"
            await self.coordinator.on_task_failed(task_id, f"{detail} (ACP: {res.stop_reason})")
        else:
            summary = res.text
            if res.permission_denials:
                summary += "\n權限被拒：" + "、".join(res.permission_denials)
            await self.coordinator.on_task_completed(task_id, summary)
        await self.emit_task_ledger()

    def _consult_parent(self, requested: str) -> TaskRecord | None:
        for task in reversed(self._ledger.list_for_conversation(self.conversation_id)):
            if (
                task.tool_name == "consult_brain"
                and task.caller_role == self.coordinator.caller_role
                and requested in ("latest", task.task_id)
            ):
                return task
        return None

    async def _update_consult_wait(self, now: float) -> None:
        live = self._live
        if not live or self._reconnecting or not self.coordinator.awake:
            return
        latest = self._consult_parent("latest")
        for record in self._visible_tasks():
            if self._live is not live or self._reconnecting or not self.coordinator.awake:
                return
            if (
                record.tool_name != "consult_brain"
                or record.caller_role != self.coordinator.caller_role
                or record.exec_status != "running"
                or record.consult_deferred
            ):
                continue
            elapsed = now - record.created_at
            can_speak = (
                record.timing_turn == self._timings.current
                and self.coordinator.can_announce
                and latest is record
            )
            if elapsed >= self._persona.config.brain.consult_inline_wait_seconds:
                record.consult_deferred = True
                call_id = record.provider_call_id
                # Consume the old function call once. The same worker and cancellation
                # handle remain in the ledger; its result uses normal idle delivery.
                self._ledger.detach_call_id(self.conversation_id, record.task_id, now)
                if call_id is not None:
                    if can_speak:
                        # Give the notice its own turn before delivering a racing result.
                        self.coordinator.note_user_turn(confirmed=False)
                    await self._send_scoped_tool_response(
                        origin_adapter=live,
                        call_id=call_id,
                        name=record.tool_name,
                        result={
                            "status": "continuing_in_background",
                            "task_id": record.task_id,
                            "instruction": (
                                "The original read-only consultation is still running. "
                                "Tell the user briefly in their language that they can keep "
                                "talking and you will report back. Do not create another job."
                                if can_speak
                                else "Keep the current conversation going."
                            ),
                        },
                        scheduling="WHEN_IDLE" if can_speak else "SILENT",
                        will_continue=False,
                    )
                await self.emit_task_ledger()
            elif (
                elapsed >= CONSULT_HINT_SECONDS
                and latest is record
                and self.coordinator.is_idle
                and (record.timing_turn is None or record.timing_turn == self._timings.current)
                and not record.waiting_hint_sent
                and record.provider_call_id is not None
            ):
                await self._send_consult_hint(live, record, record.provider_call_id)

    async def _send_consult_hint(
        self, live: LiveVoiceAdapter, record: TaskRecord, call_id: str
    ) -> None:
        record.waiting_hint_sent = True
        self._timings.hint(record.timing_turn)
        await self._send_scoped_tool_response(
            origin_adapter=live,
            call_id=call_id,
            name=record.tool_name,
            result={
                "status": "working",
                "task_id": record.task_id,
                "instruction": (
                    'Use the current conversation language. Say exactly "Let me check." in '
                    'English or "我正在比對資料。" in Chinese, then wait for the final answer.'
                ),
            },
            scheduling="WHEN_IDLE",
            will_continue=True,
        )

    def _resolve_task_id(self, requested: str) -> str | None:
        tasks = self._visible_tasks()
        if requested != "latest":
            for t in tasks:
                if t.task_id == requested:
                    return t.task_id
            return None
        running = [t for t in tasks if t.exec_status == "running"]
        return running[-1].task_id if running else None

    # --- Audio Framing & Watchdog Helpers ---

    async def _send_pcm24k(self, pcm24k: bytes) -> None:
        epoch = self.coordinator.stream_epoch
        for chunk in self._out_agg.push(pcm24k):
            frame = AudioFrame(
                kind=FRAME_KIND_SERVER_PCM24K,
                stream_epoch=epoch,
                seq=self._out_seq,
                sample_pos=self._out_sample_pos,
                pcm=chunk,
            )
            self._out_seq += 1
            self._out_sample_pos += frame.sample_count
            await self._emit_pcm_frame(frame)

    async def _flush_pcm24k_remainder(self) -> None:
        rem = self._out_agg.flush_remainder()
        if not rem:
            return
        if len(rem) < OUTPUT_FRAME_BYTES:
            rem = rem + (b"\x00" * (OUTPUT_FRAME_BYTES - len(rem)))
        frame = AudioFrame(
            kind=FRAME_KIND_SERVER_PCM24K,
            stream_epoch=self.coordinator.stream_epoch,
            seq=self._out_seq,
            sample_pos=self._out_sample_pos,
            pcm=rem,
        )
        self._out_seq += 1
        self._out_sample_pos += frame.sample_count
        await self._emit_pcm_frame(frame)

    async def _emit_pcm_frame(self, frame: AudioFrame) -> None:
        turn = self._timings.current
        report = self.coordinator.speaking_report
        staged = report is not None or (turn is not None and turn == self._waiting_turn)
        if report is not None:
            turn = report.timing_turn
        await self._transport.send_binary(encode_audio_frame(frame))
        capture = self._timings.provisional_pcm if staged else self._timings.pcm
        capture(
            turn,
            epoch=frame.stream_epoch,
            start_pos=frame.sample_pos,
            end_pos=frame.sample_pos + frame.sample_count,
        )

    async def _watchdog_loop(self) -> None:
        try:
            while not self._closed:
                await asyncio.sleep(self._idle_check_interval)
                now = self._clock()
                if (
                    self.coordinator.mic_active
                    and self._last_speech_at is not None
                    and (now - self._last_speech_at) >= self._speech_hangover_seconds
                ):
                    self._timings.speech_ended(self._timings.current, at=self._last_speech_at)
                    await self.coordinator.set_mic_active(False)
                await self._update_consult_wait(now)
                if await self.coordinator.check_report_timeout():
                    await self.emit_task_ledger()
                await self._follow_ups.expire()
                async with self._lifecycle_lock:
                    if await self.coordinator.check_idle_timeout():
                        await self._finish_sleep()
        except asyncio.CancelledError:
            raise

    async def _safe_send_json(self, payload: str) -> None:
        if self._closed:
            return
        with contextlib.suppress(Exception):
            await self._transport.send_text(payload)

    def _spawn_bg(self, coro: Any) -> asyncio.Task[Any]:
        task: asyncio.Task[Any] = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task
