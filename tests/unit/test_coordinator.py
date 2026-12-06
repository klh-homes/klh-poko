"""L1 Unit tests for ConversationCoordinator with monotonic clock and fake sink."""

from __future__ import annotations

import pytest

from klh_poko.audio.protocol import FlushCommand, StateEvent
from klh_poko.conversation.coordinator import ConversationCoordinator
from klh_poko.conversation.ledger import TaskRecord


class FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeSink:
    def __init__(self) -> None:
        self.output_sample_pos = 0
        self.results: list[str] = []
        self.flushes: list[FlushCommand] = []
        self.delivered: list[str] = []
        self.cancelled_jobs: list[str] = []
        self.states: list[StateEvent] = []
        self.side_effect_notes: dict[str, str] = {}

    async def emit_task_result(self, record: TaskRecord) -> None:
        self.results.append(record.task_id)

    async def send_flush(self, cmd: FlushCommand) -> None:
        self.flushes.append(cmd)

    async def deliver_task_report(self, record: TaskRecord) -> None:
        self.delivered.append(record.task_id)

    async def cancel_brain_job(self, task_id: str) -> str | None:
        self.cancelled_jobs.append(task_id)
        return self.side_effect_notes.get(task_id)

    async def emit_state(self, event: StateEvent) -> None:
        self.states.append(event)


async def test_idle_delivery_waits_for_speech_and_playback_completion() -> None:
    clock = FakeClock()
    sink = FakeSink()
    coord = ConversationCoordinator(
        conversation_id="c1",
        caller_role="owner",
        sink=sink,
        clock=clock,
    )
    await coord.wake()
    coord.register_task(task_id="t1", description="Check backups", provider_call_id="call-1")

    # User is speaking a second command while task completes -> must NOT deliver yet.
    await coord.set_mic_active(True)
    await coord.on_task_completed("t1", "All backups healthy.")
    assert sink.delivered == []

    # Wait for the reply to the user before delivering the report.
    await coord.set_mic_active(False)
    assert sink.delivered == []
    await coord.set_model_active(False, final_sample_pos=0)
    assert sink.delivered == ["t1"]
    rec = coord.ledger.get("c1", "t1")
    assert rec is not None
    assert rec.delivery_status == "speaking"

    # Playback completes -> marks task spoken with exact played samples.
    coord.note_output_transcript("小蜗任务 T 一回报，备份都正常。")
    await coord.set_model_active(False, final_sample_pos=48_000)
    await coord.handle_playback_ack(
        stream_epoch=coord.stream_epoch,
        played_sample_pos=48_000,
        playback_active=False,
    )
    assert rec.delivery_status == "spoken"
    assert rec.played_samples == 48_000


async def test_ordinary_barge_in_flushes_playback_and_preserves_running_job() -> None:
    clock = FakeClock()
    sink = FakeSink()
    coord = ConversationCoordinator(
        conversation_id="c1",
        caller_role="owner",
        sink=sink,
        clock=clock,
    )
    await coord.wake()
    coord.register_task(task_id="t-speak", description="Report A", provider_call_id="call-a")
    coord.register_task(task_id="t-bg", description="Long job B", provider_call_id="call-b")

    await coord.on_task_completed("t-speak", "Report A ready")
    assert sink.delivered == ["t-speak"]

    # User interrupts mid-report after 12,000 samples.
    sink.output_sample_pos = 15_000
    coord.note_output_transcript("小蝸任務 speak 回報，")
    new_epoch = await coord.handle_barge_in(played_sample_pos=12_000)
    assert new_epoch == 1
    assert len(sink.flushes) == 1
    assert sink.flushes[0].stream_epoch == 1
    assert sink.cancelled_jobs == []  # Background job MUST survive ordinary barge-in!

    rec_speak = coord.ledger.get("c1", "t-speak")
    rec_bg = coord.ledger.get("c1", "t-bg")
    assert rec_speak is not None and rec_speak.delivery_status == "partially_played"
    assert rec_speak.played_samples == 12_000
    assert rec_bg is not None and rec_bg.exec_status == "running"


async def test_explicit_and_provider_cancellations_suppress_late_reports() -> None:
    clock = FakeClock()
    sink = FakeSink()
    sink.side_effect_notes["t1"] = "Already turned off bedroom light before cancel"
    coord = ConversationCoordinator(
        conversation_id="c1",
        caller_role="owner",
        sink=sink,
        clock=clock,
    )
    await coord.wake()
    coord.register_task(task_id="t1", description="Job 1", provider_call_id="call-1")
    coord.register_task(task_id="t2", description="Job 2", provider_call_id="call-2")

    # Path 2: explicit cancel_task
    cancelled = await coord.cancel_task("t1")
    assert cancelled is not None
    assert cancelled.exec_status == "cancelled"
    assert cancelled.side_effect_note == "Already turned off bedroom light before cancel"
    assert sink.cancelled_jobs == ["t1"]

    # Late completion from t1 must be suppressed.
    await coord.on_task_completed("t1", "late output")
    assert sink.delivered == []

    # Path 3: Gemini toolCallCancellation for call-2 only
    prov_cancelled = await coord.handle_provider_tool_cancellation(["call-2", "unknown-id"])
    assert [r.task_id for r in prov_cancelled] == ["t2"]
    assert sink.cancelled_jobs == ["t1", "t2"]


async def test_reconnect_reconciliation_and_sleep_wake_delivery() -> None:
    clock = FakeClock()
    sink = FakeSink()
    coord = ConversationCoordinator(
        conversation_id="c1",
        caller_role="owner",
        sink=sink,
        idle_timeout_seconds=60.0,
        clock=clock,
    )
    await coord.wake()
    coord.register_task(task_id="t1", description="Analyze logs", provider_call_id="call-lost")

    # Live reconnects with non-resumable GoAway -> old call ID vanished.
    reconciled = await coord.on_live_reconnected(surviving_call_ids=set())
    assert [r.task_id for r in reconciled] == ["t1"]
    assert reconciled[0].needs_fresh_context_delivery is True
    assert reconciled[0].provider_call_id is None

    # Silence timeout triggers sleep BEFORE task completes.
    clock.advance(61.0)
    assert await coord.check_idle_timeout() is True
    assert coord.awake is False

    # Task finishes while sleeping -> retained in console, NOT spoken.
    await coord.on_task_completed("t1", "Found 2 errors")
    assert sink.delivered == []
    rec = coord.ledger.get("c1", "t1")
    assert rec is not None and rec.delivery_status == "retained_in_console"

    # Next wake delivers the actual retained report.
    retained = await coord.wake()
    assert [r.task_id for r in retained] == ["t1"]
    assert sink.delivered == ["t1"]
    assert rec.result_text == "Found 2 errors"


async def test_guest_role_cannot_delegate_when_disabled() -> None:
    coord = ConversationCoordinator(
        conversation_id="c-guest",
        caller_role="guest",
        sink=FakeSink(),
        guest_can_delegate=False,
    )
    await coord.wake()
    with pytest.raises(PermissionError, match="guest"):
        coord.register_task(task_id="t1", description="Personal memory lookup")


async def test_cancel_suppresses_completion_interleaving_during_cancel_io() -> None:
    """Completion arriving while cancel_brain_job awaits I/O MUST NOT deliver."""
    import asyncio

    clock = FakeClock()
    sink = FakeSink()
    cancel_entered = asyncio.Event()
    release_cancel = asyncio.Event()

    async def slow_cancel(task_id: str) -> str | None:
        sink.cancelled_jobs.append(task_id)
        cancel_entered.set()
        await release_cancel.wait()
        return "stopped cleanly"

    sink.cancel_brain_job = slow_cancel  # type: ignore[method-assign]

    coord = ConversationCoordinator(
        conversation_id="c1",
        caller_role="owner",
        sink=sink,
        clock=clock,
    )
    await coord.wake()
    coord.register_task(task_id="t1", description="Long job", provider_call_id="call-1")

    cancel_task = asyncio.create_task(coord.cancel_task("t1"))
    await asyncio.wait_for(cancel_entered.wait(), timeout=2.0)

    # Interleave completion while cancel_brain_job is still awaiting.
    await coord.on_task_completed("t1", "late output during cancel")
    assert sink.delivered == []

    release_cancel.set()
    rec = await cancel_task
    assert rec is not None
    assert rec.exec_status == "cancelled"
    assert rec.delivery_status == "suppressed"
    assert rec.side_effect_note == "stopped cleanly"
    assert sink.delivered == []


async def test_reconnect_detaches_old_call_id_and_sleep_clears_speaking_task() -> None:
    clock = FakeClock()
    sink = FakeSink()
    coord = ConversationCoordinator(
        conversation_id="c1",
        caller_role="owner",
        sink=sink,
        clock=clock,
    )
    await coord.wake()
    coord.register_task(task_id="t1", description="Detached job", provider_call_id="call-old")

    # Reconnect drops call-old -> reverse index must be purged so late cancellation is ignored.
    await coord.on_live_reconnected(surviving_call_ids=set())
    late_cancelled = await coord.handle_provider_tool_cancellation(["call-old"])
    assert late_cancelled == []
    rec1 = coord.ledger.get("c1", "t1")
    assert rec1 is not None and rec1.exec_status == "running"

    # Complete t1 -> starts speaking report.
    await coord.on_task_completed("t1", "Report 1")
    assert sink.delivered == ["t1"]
    assert rec1.delivery_status == "speaking"

    # Sleep mid-report -> settles t1 and clears speaking ownership.
    await coord.sleep()
    assert rec1.delivery_status == "retained_in_console"

    # The retained result owns playback first, then the next result can speak.
    await coord.wake()
    coord.register_task(task_id="t2", description="Job 2", provider_call_id="call-2")
    await coord.on_task_completed("t2", "Report 2")
    assert sink.delivered == ["t1", "t1"]
    coord.note_output_transcript("小蝸任務 t1 回報一切正常")
    sink.output_sample_pos = 480
    await coord.set_model_active(False, final_sample_pos=480)
    await coord.handle_playback_ack(
        stream_epoch=coord.stream_epoch, played_sample_pos=480, playback_active=False
    )
    assert sink.delivered == ["t1", "t1", "t2"]


async def test_temporary_playback_underrun_does_not_mark_report_spoken() -> None:
    clock = FakeClock()
    sink = FakeSink()
    coord = ConversationCoordinator(
        conversation_id="c1",
        caller_role="owner",
        sink=sink,
        clock=clock,
    )
    await coord.wake()
    coord.register_task(task_id="t1", description="Long summary", provider_call_id="call-1")
    await coord.on_task_completed("t1", "Full spoken report.")

    rec = coord.ledger.get("c1", "t1")
    assert rec is not None and rec.delivery_status == "speaking"
    assert coord.model_active is False
    await coord.set_model_active(True)

    coord.note_output_transcript("Task t one report: all clear.")

    # First 20ms frame (480 samples) drains while model is still generating -> NOT spoken yet!
    await coord.handle_playback_ack(
        stream_epoch=coord.stream_epoch,
        played_sample_pos=480,
        playback_active=False,
    )
    assert rec.delivery_status == "speaking"

    # Model finishes generating with final sample offset 4800 -> still waiting for playback.
    await coord.set_model_active(False, final_sample_pos=4800)
    assert rec.delivery_status == "speaking"

    # Playback reaches final sample and drains -> now marked spoken.
    await coord.handle_playback_ack(
        stream_epoch=coord.stream_epoch,
        played_sample_pos=4800,
        playback_active=False,
    )
    assert rec.delivery_status == "spoken"
    assert rec.played_samples == 4800


@pytest.mark.parametrize("empty_turn", [True, False], ids=["silent-idle", "no-provider-reply"])
async def test_unheard_report_retries_once_and_never_credits_other_playback(empty_turn: bool):
    clock = FakeClock()
    sink = FakeSink()
    coord = ConversationCoordinator(
        conversation_id="c1", caller_role="owner", sink=sink, clock=clock
    )
    await coord.wake()
    sink.output_sample_pos = 960  # Last frame of an earlier turn is still in transit.
    record = coord.register_task(task_id="t1", description="Check status")
    await coord.on_task_completed("t1", "All green")

    await coord.handle_playback_ack(stream_epoch=0, played_sample_pos=960, playback_active=False)
    assert record.delivery_status == "speaking"
    for _attempt in range(2):
        if empty_turn:
            await coord.set_model_active(False, final_sample_pos=960)
        else:
            clock.advance(16)
            assert await coord.check_report_timeout()

    assert sink.delivered == ["t1", "t1"]
    assert sink.results == ["t1"]
    assert record.delivery_status == "retained_in_console"
    await coord.set_model_active(True)
    await coord.set_model_active(False, final_sample_pos=2400)
    await coord.handle_playback_ack(stream_epoch=0, played_sample_pos=2400, playback_active=False)
    assert record.delivery_status == "retained_in_console"
    assert record.played_samples == 0


@pytest.mark.parametrize(
    "unconfirmed",
    ["已交給小蝸處理。", "已經交給小蝸了。", "Handed off to the slow brain."],
)
async def test_new_user_utterance_ends_attribution_of_unanswered_report(unconfirmed: str) -> None:
    sink = FakeSink()
    coord = ConversationCoordinator(conversation_id="c1", caller_role="owner", sink=sink)
    await coord.wake()
    record = coord.register_task(task_id="t-1", description="Check status")
    await coord.on_task_failed("t-1", "Query timed out")
    await coord.set_mic_active(True)
    await coord.set_mic_active(False)
    assert record.delivery_status == "pending"
    await coord.set_model_active(True)
    coord.note_output_transcript("現在下午三點。")
    sink.output_sample_pos = 480
    await coord.set_model_active(False, final_sample_pos=480)
    await coord.handle_playback_ack(stream_epoch=0, played_sample_pos=480, playback_active=False)
    assert record.delivery_status == "speaking"
    assert record.played_samples == 0
    assert record.report_start_sample == 480
    assert sink.results == ["t-1"]
    assert sink.delivered == ["t-1", "t-1"]

    # An unrelated handoff acknowledgement is audio too, but cannot close the report.
    await coord.set_model_active(True)
    coord.note_output_transcript(unconfirmed)
    sink.output_sample_pos = 960
    await coord.set_model_active(False, final_sample_pos=960)
    await coord.handle_playback_ack(stream_epoch=0, played_sample_pos=960, playback_active=False)
    assert record.delivery_status == "speaking"
    assert record.played_samples == 0
    assert record.report_start_sample == 960
    # Natural speech without any task ID prefix settles the report cleanly.
    coord.note_output_transcript("剛才的查詢逾時了，請稍後再試。")
    sink.output_sample_pos = 1440
    await coord.set_model_active(False, final_sample_pos=1440)
    await coord.handle_playback_ack(stream_epoch=0, played_sample_pos=1440, playback_active=False)
    assert record.delivery_status == "spoken"
    assert record.played_samples == 480


async def test_natural_report_interrupted_mid_speech_is_not_replayed() -> None:
    sink = FakeSink()
    coord = ConversationCoordinator(conversation_id="c1", caller_role="owner", sink=sink)
    await coord.wake()
    record = coord.register_task(task_id="t-5", description="開啟床頭燈")
    await coord.on_task_completed("t-5", "查到主臥壁燈目前關閉，你指的是主臥壁燈嗎？")
    assert sink.delivered == ["t-5"]

    await coord.set_model_active(True)
    coord.note_output_transcript("剛才查到主臥有一盞主臥壁燈目前是關的，你指的是這盞嗎？")
    sink.output_sample_pos = 4800
    # User jumps in right as audio finishes playing, before model_active clears.
    await coord.handle_barge_in(played_sample_pos=4000)
    assert record.delivery_status == "partially_played"
    assert record.played_samples == 4000

    # After the user's follow-up turn finishes, t-5 MUST NOT be delivered again.
    await coord.set_model_active(True)
    await coord.set_model_active(False, final_sample_pos=5280)
    await coord.handle_playback_ack(
        stream_epoch=coord.stream_epoch, played_sample_pos=5280, playback_active=False
    )
    assert sink.delivered == ["t-5"]


async def test_dismiss_pending_reports_suppresses_queued_and_preserves_running() -> None:
    sink = FakeSink()
    coord = ConversationCoordinator(conversation_id="c1", caller_role="owner", sink=sink)
    await coord.wake()
    r1 = coord.register_task(task_id="t-1", description="Task 1")
    r2 = coord.register_task(task_id="t-2", description="Task 2")
    r3 = coord.register_task(task_id="t-3", description="Task 3 still running")
    await coord.on_task_completed("t-1", "Done 1")
    await coord.on_task_completed("t-2", "Done 2")
    assert r1.delivery_status == "speaking"
    assert r2.delivery_status == "pending"

    dismissed = await coord.dismiss_pending_reports()
    assert dismissed == ["t-1", "t-2"]
    assert r1.delivery_status == "suppressed"
    assert r2.delivery_status == "suppressed"
    assert r3.exec_status == "running"
    assert sink.cancelled_jobs == []
    assert sink.flushes[-1].reason == "dismiss_reports"

    # Going idle must not announce t-1 or t-2 again.
    await coord.set_model_active(True)
    await coord.set_model_active(False, final_sample_pos=480)
    assert sink.delivered == ["t-1"]


async def test_disconnect_flushes_epoch_and_delivery_error_reverts_to_pending() -> None:
    """P1 #3 & P1 #4: Disconnect flushes playout; delivery transport error reverts to pending."""
    clock = FakeClock()
    sink = FakeSink()
    fail_once = True

    async def flaky_deliver(record: TaskRecord) -> None:
        nonlocal fail_once
        if fail_once:
            fail_once = False
            raise ConnectionError("live socket closed")
        sink.delivered.append(record.task_id)

    sink.deliver_task_report = flaky_deliver  # type: ignore[method-assign]

    coord = ConversationCoordinator(
        conversation_id="c1",
        caller_role="owner",
        sink=sink,
        clock=clock,
    )
    await coord.wake()
    coord.register_task(task_id="t1", description="Audit logs", provider_call_id="call-1")

    # Delivery raises ConnectionError -> job MUST remain completed & pending for retry!
    await coord.on_task_completed("t1", "Audit clean")
    rec = coord.ledger.get("c1", "t1")
    assert rec is not None
    assert rec.exec_status == "completed"
    assert rec.delivery_status == "pending"
    assert rec.needs_fresh_context_delivery is True
    assert coord.model_active is False

    # Reconnect reset bumps stream_epoch and sends live_reconnect flush.
    await coord.reset_for_live_disconnect()
    assert coord.stream_epoch == 1
    assert sink.flushes[-1].stream_epoch == 1
    assert sink.flushes[-1].reason == "live_reconnect"

    # Next idle delivery retries and succeeds.
    await coord.try_deliver_idle_reports()
    assert sink.delivered == ["t1"]
    assert rec.delivery_status == "speaking"


@pytest.mark.parametrize("pcm_queued", [False, True])
async def test_pre_playback_barge_in_keeps_result_pending_and_drops_old_acks(
    pcm_queued: bool,
) -> None:
    sink = FakeSink()
    clock = FakeClock()
    coord = ConversationCoordinator(
        conversation_id="c1", caller_role="owner", sink=sink, clock=clock
    )
    await coord.wake()
    report = coord.register_task(task_id="t-1", description="Check the lights")
    await coord.on_task_completed("t-1", "廚房燈亮著。")
    if pcm_queued:
        coord.note_output_transcript("小蝸任務一回報，廚房燈亮著。")
        await coord.set_model_active(True)
        sink.output_sample_pos = 480
    await coord.handle_barge_in(played_sample_pos=0)
    assert report.delivery_status == "pending"
    await coord.handle_playback_ack(stream_epoch=0, played_sample_pos=480, playback_active=False)
    assert report.played_samples == 0
    assert sink.delivered == ["t-1"]
    # No follow-on provider reply: bounded wait still opens a fresh reporting turn.
    clock.advance(16)
    assert await coord.check_report_timeout()
    assert sink.delivered == ["t-1", "t-1"]
    assert report.report_start_sample == sink.output_sample_pos


async def test_followup_deadline_uses_last_playout_ack_and_confirmed_speech() -> None:
    clock = FakeClock()
    coord = ConversationCoordinator(
        conversation_id="room", caller_role="guest", sink=FakeSink(), clock=clock
    )
    await coord.wake()
    await coord.set_model_active(True)
    clock.advance(5)
    await coord.set_model_active(False)
    await coord.handle_playback_ack(stream_epoch=0, played_sample_pos=480, playback_active=True)
    clock.advance(31)
    assert not await coord.check_idle_timeout()
    await coord.handle_playback_ack(stream_epoch=0, played_sample_pos=960, playback_active=False)
    clock.advance(29)
    await coord.set_mic_active(True)
    clock.advance(2)
    assert not await coord.check_idle_timeout()  # speech onset at second 29
    coord.note_user_turn()  # Gemini confirms speech, then the user keeps quiet
    await coord.set_mic_active(False)
    clock.advance(30)
    assert await coord.check_idle_timeout()


async def test_background_noise_only_gets_one_bounded_grace() -> None:
    clock = FakeClock()
    coord = ConversationCoordinator(
        conversation_id="room", caller_role="guest", sink=FakeSink(), clock=clock
    )
    await coord.wake()
    for _ in range(29):
        await coord.set_mic_active(True)
        await coord.set_mic_active(False)
        clock.advance(1)
    await coord.set_mic_active(True)
    clock.advance(2)
    assert not await coord.check_idle_timeout()
    clock.advance(2)
    assert await coord.check_idle_timeout()  # a continuously loud fan
