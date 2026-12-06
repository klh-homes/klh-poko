"""Conversation coordinator managing independent lifetimes, cancellation, and idle delivery."""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from typing import Literal, Protocol

from klh_poko.audio.protocol import FlushCommand, StateEvent
from klh_poko.conversation.ledger import CallerRole, TaskLedger, TaskRecord


class ConversationSink(Protocol):
    """Side-effect boundary so L1 unit tests can inject a deterministic fake sink."""

    @property
    def output_sample_pos(self) -> int: ...

    async def emit_task_result(self, record: TaskRecord) -> None: ...

    async def send_flush(self, cmd: FlushCommand) -> None: ...

    async def deliver_task_report(self, record: TaskRecord) -> None: ...

    async def cancel_brain_job(self, task_id: str) -> str | None:
        """Cancel the owning ACP session; returns optional side-effect note."""
        ...

    async def emit_state(self, event: StateEvent) -> None: ...


REPORT_RESPONSE_TIMEOUT_SECONDS = 15.0
_TRANSCRIPT_CHARACTERS = str.maketrans("务报零〇一二兩三四五六七八九", "務報001223456789")
_HANDOFF_ACK_PREFIXES = (
    "我在背景幫你",
    "我先在背景幫你",
    "已在背景",
    "已經在背景",
    "好的我在背景",
    "好我在背景",
    "好已在背景",
    "好的已在背景",
    "已開始在背景",
    "已經開始在背景",
    "workingonitinthebackground",
    "startedabackgroundtask",
    "iwillcheckinthebackground",
)


def spoken_words(text: str) -> str:
    return "".join(ch for ch in text.casefold() if ch.isalnum()).translate(_TRANSCRIPT_CHARACTERS)


class ConversationCoordinator:
    """Owns independent mic/model/playback lifetimes, 3 cancellation paths, and idle queue."""

    def __init__(
        self,
        *,
        conversation_id: str,
        caller_role: CallerRole,
        sink: ConversationSink,
        ledger: TaskLedger | None = None,
        idle_timeout_seconds: float = 30.0,
        guest_can_delegate: bool = True,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.conversation_id = conversation_id
        self.caller_role: CallerRole = caller_role
        self.sink = sink
        self.ledger = ledger if ledger is not None else TaskLedger()
        self.idle_timeout_seconds = idle_timeout_seconds
        self.guest_can_delegate = guest_can_delegate
        self._clock = clock

        self.awake: bool = False
        self.mic_active: bool = False
        self.model_active: bool = False
        self.playback_active: bool = False
        self.stream_epoch: int = 0
        self.played_sample_pos: int = 0
        self.last_activity_at: float = self._clock()
        self.delivery_suspended: bool = False
        self._speaking_task_id: str | None = None
        self._delivery_attempt: object | None = None
        self._user_turn_started: float | None = None
        self._report_transcript = ""
        self._mic_onset_at: float | None = None

    @property
    def is_idle(self) -> bool:
        return not self.mic_active and not self.model_active and not self.playback_active

    @property
    def can_announce(self) -> bool:
        return self.is_idle and self._user_turn_started is None and self._speaking_task_id is None

    def set_delivery_suspended(self, suspended: bool) -> None:
        self.delivery_suspended = suspended

    async def reset_for_live_disconnect(self) -> None:
        """Clear lost provider turn/playback state and flush client playout on Live disconnect.

        If a report was actively speaking when the provider dropped, settle it back to
        ``pending`` (if 0 samples played) or ``partially_played`` so reconnect reconciliation
        never strands subsequent reports, and bump ``stream_epoch`` + send ``flush`` so the
        client drops stale queued audio from the dead session.
        """
        self._interrupt_report()
        self._user_turn_started = None
        self.stream_epoch += 1
        self.model_active = False
        self.playback_active = False
        await self.sink.send_flush(
            FlushCommand(stream_epoch=self.stream_epoch, reason="live_reconnect")
        )
        await self.sink.emit_state(self.snapshot_state())

    def can_delegate_task(self) -> bool:
        if self.caller_role == "owner":
            return True
        return self.guest_can_delegate

    def snapshot_state(self) -> StateEvent:
        return StateEvent(
            conversation_id=self.conversation_id,
            caller_role=self.caller_role,
            awake=self.awake,
            mic_active=self.mic_active,
            model_active=self.model_active,
            playback_active=self.playback_active,
            stream_epoch=self.stream_epoch,
            played_sample_pos=self.played_sample_pos,
        )

    async def wake(self) -> list[TaskRecord]:
        """Wake the conversation and surface any tasks retained while sleeping."""
        if self.awake:
            return []
        self.awake = True
        self._mic_onset_at = None
        self.last_activity_at = self._clock()
        retained = self.ledger.retained_deliveries(self.conversation_id)
        for record in retained:
            record.announce_on_wake = True
            record.delivery_status = "pending"
            record.needs_fresh_context_delivery = True
            record.report_retried = False
        await self.sink.emit_state(self.snapshot_state())
        await self.try_deliver_idle_reports()
        return retained

    async def sleep(self) -> None:
        """Settle speaking audio and retain undelivered results for the next wake."""
        if not self.awake:
            return
        now = self._clock()
        self._interrupt_report()
        self._user_turn_started = None
        self.awake = False
        self.mic_active = False
        self.model_active = False
        self.playback_active = False
        for record in self.ledger.list_for_conversation(self.conversation_id):
            if record.exec_status == "running":
                record.announce_on_wake = True
        for record in self.ledger.pending_deliveries(self.conversation_id):
            record.delivery_status = "retained_in_console"
            record.updated_at = now
        self.stream_epoch += 1
        await self.sink.send_flush(FlushCommand(stream_epoch=self.stream_epoch, reason="sleep"))
        await self.sink.emit_state(self.snapshot_state())

    async def check_idle_timeout(self) -> bool:
        """End an unanswered follow-up window after output has finished playing."""
        if not self.awake or self.model_active or self.playback_active:
            return False
        deadline = self.last_activity_at + self.idle_timeout_seconds
        # Give a possible utterance starting just before expiry time to reach Live ASR.
        # Raw microphone energy never renews the clock, even if it stays loud.
        if self._mic_onset_at is not None and deadline - 3 <= self._mic_onset_at <= deadline:
            deadline += 3
        if self._clock() >= deadline:
            await self.sleep()
            return True
        return False

    async def set_mic_active(self, active: bool) -> None:
        self.mic_active = active
        if active:
            self._mic_onset_at = self._clock()
            self.note_user_turn(confirmed=False)
        await self.sink.emit_state(self.snapshot_state())
        if not active:
            await self.try_deliver_idle_reports()

    def note_user_turn(self, *, confirmed: bool = True) -> None:
        if confirmed:
            self.last_activity_at = self._clock()
        # RMS hangover or a final input transcript ends capture before Gemini answers.
        # Keep reports queued through the user's reply and its provider idle boundary.
        self._user_turn_started = self._clock()
        if self._speaking_task_id is not None:
            record = self.ledger.get(self.conversation_id, self._speaking_task_id)
            if record and self.played_sample_pos <= (record.report_start_sample or 0):
                self._interrupt_report()

    @property
    def speaking_report(self) -> TaskRecord | None:
        if self._speaking_task_id is None:
            return None
        return self.ledger.get(self.conversation_id, self._speaking_task_id)

    def confirms_report(self) -> bool:
        record = self.speaking_report
        return record is not None and self._is_report_turn(record, require_result=True)

    def note_consult_request(self) -> None:
        # The tool call itself answers the user turn. Gemini may wait silently for its
        # result without emitting an intervening audio turnComplete.
        self._user_turn_started = None

    def note_output_transcript(self, text: str) -> None:
        if self._speaking_task_id is not None and len(self._report_transcript) < 1024:
            self._report_transcript = (self._report_transcript + spoken_words(text))[:1024]

    def _is_report_turn(self, record: TaskRecord, *, require_result: bool = False) -> bool:
        if record.inline_answer:
            expected = spoken_words(record.result_text or record.error_text or "")
            if not expected or not self._report_transcript:
                return False
            if require_result:
                return self._report_transcript == expected[:1024]
            return expected.startswith(self._report_transcript)
        # Background reports are delivered only when idle and without requiring a
        # spoken task-ID prefix. Reject only obvious handoff-acceptance echoes.
        if self._report_transcript.startswith(_HANDOFF_ACK_PREFIXES):
            return False
        return True

    def _interrupt_report(self) -> None:
        if self._speaking_task_id is None:
            return
        record = self.ledger.get(self.conversation_id, self._speaking_task_id)
        self._speaking_task_id = None
        if record is None or record.delivery_status != "speaking":
            return
        start = record.report_start_sample or 0
        end = record.report_end_sample or self.sink.output_sample_pos
        played = (
            max(0, min(self.played_sample_pos, end) - start) if self._is_report_turn(record) else 0
        )
        record.played_samples = played
        record.delivery_status = "partially_played" if played else "pending"
        record.needs_fresh_context_delivery = True
        record.updated_at = self._clock()

    async def set_model_active(
        self,
        active: bool,
        *,
        final_sample_pos: int | None = None,
    ) -> None:
        if self.model_active != active:
            self.last_activity_at = self._clock()
        self.model_active = active
        if not active and not self.mic_active:
            self._user_turn_started = None
        if not active and self._speaking_task_id is not None:
            record = self.ledger.get(self.conversation_id, self._speaking_task_id)
            if (
                record is not None
                and record.report_end_sample is None
                and final_sample_pos is not None
            ):
                start = record.report_start_sample or 0
                if final_sample_pos > start and self._is_report_turn(record, require_result=True):
                    record.report_end_sample = final_sample_pos
                elif record.inline_answer and final_sample_pos == start:
                    # A silent boundary can end the tool-request turn before the answer begins.
                    pass
                else:
                    self._release_unheard_report(record)
            self._maybe_settle_spoken_report()

        await self.sink.emit_state(self.snapshot_state())
        if not active:
            await self.try_deliver_idle_reports()

    async def handle_playback_ack(
        self,
        *,
        stream_epoch: int,
        played_sample_pos: int,
        playback_active: bool,
    ) -> None:
        if stream_epoch != self.stream_epoch:
            return
        if played_sample_pos > self.played_sample_pos or (
            self.playback_active and not playback_active
        ):
            self.last_activity_at = self._clock()
        self.played_sample_pos = max(self.played_sample_pos, played_sample_pos)
        self.playback_active = playback_active
        if not playback_active:
            self._maybe_settle_spoken_report()

        await self.sink.emit_state(self.snapshot_state())
        if not playback_active:
            await self.try_deliver_idle_reports()

    async def settle_console_only_report(self, task_id: str) -> None:
        """Settle a report delivered only as text when no Live audio adapter is attached."""
        record = self.ledger.get(self.conversation_id, task_id)
        if record is not None and record.delivery_status == "speaking":
            record.delivery_status = "retained_in_console"
            record.updated_at = self._clock()
        if self._speaking_task_id == task_id:
            self._speaking_task_id = None
        self.model_active = False
        await self.sink.emit_state(self.snapshot_state())
        await self.try_deliver_idle_reports()

    def _unanswered_report(self) -> TaskRecord | None:
        if self._speaking_task_id is None or self.model_active:
            return None
        record = self.ledger.get(self.conversation_id, self._speaking_task_id)
        if record is None or record.report_start_sample != self.sink.output_sample_pos:
            return None
        return record

    def _release_unheard_report(self, record: TaskRecord) -> None:
        # Retry once as a fresh announcement. The terminal tool response is single-use.
        self._speaking_task_id = None
        record.delivery_status = "retained_in_console" if record.report_retried else "pending"
        record.needs_fresh_context_delivery = True
        record.report_retried = True
        record.updated_at = self._clock()

    async def check_report_timeout(self) -> bool:
        if (
            self._user_turn_started is not None
            and self.is_idle
            and self._clock() - self._user_turn_started >= REPORT_RESPONSE_TIMEOUT_SECONDS
        ):
            # The provider can also stay silent after an interruption.
            self._user_turn_started = None
            return await self.try_deliver_idle_reports() is not None
        record = self._unanswered_report()
        if record is None:
            return await self.try_deliver_idle_reports() is not None
        if self._clock() - record.updated_at < REPORT_RESPONSE_TIMEOUT_SECONDS:
            return False
        self._release_unheard_report(record)
        await self.try_deliver_idle_reports()
        return True

    def _maybe_settle_spoken_report(self) -> None:
        """Mark the active report spoken only after generation AND actual playback finish."""
        if self._speaking_task_id is None or self.model_active or self.playback_active:
            return
        record = self.ledger.get(self.conversation_id, self._speaking_task_id)
        if record is None or record.delivery_status != "speaking":
            self._speaking_task_id = None
            return
        start = record.report_start_sample or 0
        end = record.report_end_sample
        if end is None or self.played_sample_pos < end:
            return
        record.played_samples = end - start
        record.delivery_status = "spoken"
        record.updated_at = self._clock()
        self._speaking_task_id = None

    # --- Three Cancellation Paths ---

    async def handle_barge_in(
        self,
        *,
        played_sample_pos: int | None = None,
        reason: str = "barge_in",
    ) -> int:
        """Path 1: Ordinary barge-in immediately flushes playout and preserves ACP jobs."""
        if played_sample_pos is not None:
            self.played_sample_pos = max(self.played_sample_pos, played_sample_pos)

        self._interrupt_report()
        self._user_turn_started = self._clock()
        self.stream_epoch += 1
        self.playback_active = False
        self.model_active = False
        self.last_activity_at = self._clock()
        await self.sink.send_flush(FlushCommand(stream_epoch=self.stream_epoch, reason=reason))
        await self.sink.emit_state(self.snapshot_state())
        return self.stream_epoch

    async def dismiss_pending_reports(self) -> list[str]:
        """Suppress the active speaking report and all queued/retained unreported results."""
        now = self._clock()
        dismissed: list[str] = []
        was_speaking = self._speaking_task_id is not None
        self._speaking_task_id = None
        self._report_transcript = ""
        for record in self.ledger.list_for_conversation(self.conversation_id):
            if record.exec_status in ("completed", "failed") and record.delivery_status in (
                "speaking",
                "pending",
                "retained_in_console",
            ):
                record.delivery_status = "suppressed"
                record.updated_at = now
                dismissed.append(record.task_id)
        if was_speaking or self.playback_active:
            self.stream_epoch += 1
            self.playback_active = False
            await self.sink.send_flush(
                FlushCommand(stream_epoch=self.stream_epoch, reason="dismiss_reports")
            )
        await self.sink.emit_state(self.snapshot_state())
        return dismissed

    async def cancel_task(self, task_id: str) -> TaskRecord | None:
        """Path 2: Explicit user cancellation sends ACP session/cancel to the owning job."""
        record = self.ledger.get(self.conversation_id, task_id)
        if record is None:
            return None
        if record.exec_status in ("completed", "failed", "cancelled"):
            if record.delivery_status in ("pending", "retained_in_console", "speaking"):
                if self._speaking_task_id == task_id:
                    self._speaking_task_id = None
                record.delivery_status = "suppressed"
                record.updated_at = self._clock()
            return record

        # Mark cancelled/suppressed BEFORE awaiting I/O so an interleaving
        # completion cannot deliver a stale report while cancellation is in flight.
        cancelled_record = self.ledger.mark_cancelled(
            self.conversation_id,
            task_id,
            self._clock(),
        )
        side_effect_note = await self.sink.cancel_brain_job(task_id)
        if side_effect_note:
            cancelled_record.side_effect_note = side_effect_note
            cancelled_record.updated_at = self._clock()
        return cancelled_record

    async def handle_provider_tool_cancellation(self, call_ids: list[str]) -> list[TaskRecord]:
        """Path 3: Gemini toolCallCancellation cancels strictly the listed call IDs."""
        cancelled: list[TaskRecord] = []
        for call_id in call_ids:
            record = self.ledger.get_by_call_id(self.conversation_id, call_id)
            if record is None:
                continue
            updated = await self.cancel_task(record.task_id)
            if updated is not None:
                cancelled.append(updated)
        return cancelled

    # --- Task Lifecycle & Idle Delivery ---

    def register_task(
        self,
        *,
        task_id: str,
        description: str,
        provider_call_id: str | None = None,
        tool_name: Literal["delegate_task", "consult_brain"] = "delegate_task",
        adapter: str = "agy",
        model: str | None = None,
        effort: str | None = None,
    ) -> TaskRecord:
        if not self.can_delegate_task():
            raise PermissionError(
                f"Caller role '{self.caller_role}' is not permitted to delegate ACP tasks"
            )
        now = self._clock()
        record = TaskRecord(
            conversation_id=self.conversation_id,
            task_id=task_id,
            description=description,
            provider_call_id=provider_call_id,
            tool_name=tool_name,
            caller_role=self.caller_role,
            adapter=adapter,
            model=model,
            effort=effort,
            exec_status="running",
            created_at=now,
            updated_at=now,
        )
        return self.ledger.register(record)

    async def on_task_completed(self, task_id: str, result_text: str) -> TaskRecord:
        now = self._clock()
        record = self.ledger.mark_completed(self.conversation_id, task_id, result_text, now)
        return await self._notify_task_result(record)

    async def on_task_failed(self, task_id: str, error_text: str) -> TaskRecord:
        now = self._clock()
        record = self.ledger.mark_failed(self.conversation_id, task_id, error_text, now)
        return await self._notify_task_result(record)

    async def _notify_task_result(self, record: TaskRecord) -> TaskRecord:
        if record.delivery_status == "suppressed":
            return record
        if not self.awake:
            record.delivery_status = "retained_in_console"
            record.updated_at = self._clock()
        await self.sink.emit_task_result(record)
        await self.try_deliver_idle_reports()
        return record

    async def on_live_reconnected(self, surviving_call_ids: set[str]) -> list[TaskRecord]:
        reconciled = self.ledger.reconcile_reconnect(
            self.conversation_id,
            surviving_call_ids,
            self._clock(),
        )
        await self.try_deliver_idle_reports()
        return reconciled

    async def try_deliver_idle_reports(self) -> TaskRecord | None:
        """Deliver one completed report when awake, connected, and fully idle."""
        if not self.awake or self.delivery_suspended or not self.can_announce:
            return None
        pending = self.ledger.pending_deliveries(self.conversation_id)
        if not pending:
            return None

        record = pending[0]
        record.delivery_status = "speaking"
        record.report_start_sample = self.sink.output_sample_pos
        record.report_end_sample = None
        record.updated_at = self._clock()
        self._report_transcript = ""
        attempt = object()
        self._delivery_attempt = attempt
        self._speaking_task_id = record.task_id
        self.last_activity_at = self._clock()
        try:
            await self.sink.deliver_task_report(record)
        except Exception:
            # Delivery transport failure must NOT turn a completed job into failed;
            # revert to pending so reconnect or the next idle boundary can retry it.
            if self._speaking_task_id == record.task_id and self._delivery_attempt is attempt:
                self._release_unheard_report(record)
            await self.sink.emit_state(self.snapshot_state())
            return None
        return record


# Helper type alias for async callbacks
AsyncCallback = Callable[[], Awaitable[None]]
