"""Exercise inline consultation through normal Live events, client playback and ACP calls."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import create_autospec

from test_live_bridge_contract import (
    REPO_PERSONA,
    ScriptedFakeLiveAdapter,
    _RecordingTransport,
    _wait_for,
)

from klh_poko.acp.manager import AcpBrainManager, AcpSessionResult
from klh_poko.audio.protocol import (
    FRAME_KIND_CLIENT_PCM16K,
    INPUT_FRAME_SAMPLES,
    OUTPUT_FRAME_BYTES,
    AudioFrame,
    RuntimeOverrideMessage,
    decode_audio_frame,
)
from klh_poko.config import load_persona
from klh_poko.conversation.bridge import ConversationBridge
from klh_poko.conversation.ledger import CallerRole, TaskLedger, TaskRecord
from klh_poko.home.ha_client import HomeControlExecutor
from klh_poko.live.base import (
    AudioDeltaEvent,
    ModelIdleEvent,
    ToolCallCancellationEvent,
    ToolCallEvent,
    TranscriptDeltaEvent,
)


class Snail:
    """Let each ACP job finish independently, including a late result after cancellation."""

    def __init__(self) -> None:
        self.manager = create_autospec(AcpBrainManager, instance=True)
        self.manager.run_job.side_effect = self.run
        self.manager.cancel_job.return_value = None
        self.results: list[asyncio.Future[str]] = []

    async def run(self, **kwargs: Any) -> AcpSessionResult:
        result = asyncio.get_running_loop().create_future()
        self.results.append(result)
        if callback := kwargs.get("on_session_ready"):
            callback(kwargs.get("parent_job_id") is not None)
        return AcpSessionResult(text=await result, stop_reason="end_turn")

    async def finish(self, index: int, answer: str) -> None:
        await _wait_for(lambda: len(self.results) > index)
        self.results[index].set_result(answer)


class Room:
    def __init__(
        self,
        snail: Snail,
        ledger: TaskLedger,
        name: str,
        role: CallerRole,
        guest_can_delegate: bool,
    ) -> None:
        self.now = 0.0
        self.adapters: list[ScriptedFakeLiveAdapter] = []
        self.transport = _RecordingTransport()
        self.home = create_autospec(HomeControlExecutor, instance=True)
        self.home.execute_home_control.return_value = {
            "ok": True,
            "entity_id": "climate.bedroom",
            "service": "climate.set_temperature",
        }

        def make_live() -> ScriptedFakeLiveAdapter:
            live = ScriptedFakeLiveAdapter(len(self.adapters))
            self.adapters.append(live)
            return live

        persona = load_persona(REPO_PERSONA, env={})
        persona.config.permissions.guest_can_delegate = guest_can_delegate
        self.bridge = ConversationBridge(
            conversation_id=name,
            caller_role=role,
            persona=persona,
            ledger=ledger,
            live_factory=make_live,
            transport=self.transport,
            brain_manager=snail.manager,
            home_executor=self.home,
            clock=lambda: self.now,
            idle_check_interval_seconds=0.01,
        )

    @property
    def live(self) -> ScriptedFakeLiveAdapter:
        return self.adapters[-1]

    def consult(self, call_id: str, question: str, **args: str) -> None:
        self.live.push(ToolCallEvent(call_id, "consult_snail", {"question": question, **args}))

    async def reply(self, call_id: str) -> dict[str, Any]:
        await _wait_for(lambda: any(r["call_id"] == call_id for r in self.live.tool_responses))
        return next(r for r in self.live.tool_responses if r["call_id"] == call_id)

    async def play(self, record: TaskRecord, text: str) -> None:
        # Output transcription can arrive on either side of its PCM, in several pieces.
        self.live.push(TranscriptDeltaEvent("assistant", text[:5]))
        self.live.push(AudioDeltaEvent(bytes(OUTPUT_FRAME_BYTES)))
        self.live.push(TranscriptDeltaEvent("assistant", text[5:], final=True))
        self.live.push(ModelIdleEvent())
        await _wait_for(lambda: record.report_end_sample is not None)
        frame = decode_audio_frame(self.transport.binaries[-1])
        end = frame.sample_pos + frame.sample_count
        for epoch, pos in [(frame.stream_epoch - 1, end), (frame.stream_epoch, end - 1)]:
            await self.bridge.handle_playback_ack(
                stream_epoch=epoch, played_sample_pos=pos, playback_active=False
            )
            assert record.delivery_status == "speaking"
        await self.bridge.handle_playback_ack(
            stream_epoch=frame.stream_epoch, played_sample_pos=end, playback_active=False
        )
        assert record.delivery_status == "spoken"
        assert record.played_samples == frame.sample_count


@asynccontextmanager
async def awake(
    snail: Snail,
    ledger: TaskLedger,
    name: str = "bedroom",
    role: CallerRole = "owner",
    guest_can_delegate: bool = True,
) -> AsyncIterator[Room]:
    room = Room(snail, ledger, name, role, guest_can_delegate)
    await room.bridge.start()
    try:
        await room.bridge.wake()
        yield room
    finally:
        await room.bridge.close()


async def test_advice_clarification_and_one_explicit_home_command() -> None:
    snail, ledger = Snail(), TaskLedger()
    async with awake(snail, ledger) as room:
        assert room.live.config is not None
        tool = next(t for t in room.live.config.tools if t.name == "consult_snail")
        assert tool.parameters["required"] == ["question"]
        assert {"question", "context", "continue_task_id"} <= tool.parameters["properties"].keys()

        await room.bridge.apply_runtime_override(RuntimeOverrideMessage(brain_effort="medium"))
        question = "怎麼設冷氣比較省電？"
        context = "臥室現在是二十九度。"
        clarification = "你睡覺時容易覺得熱嗎？"
        room.live.push(TranscriptDeltaEvent("user", question, final=True))
        room.consult("ask", question, context=context, effort="high")
        room.consult("ask", question, context=context)  # Same provider call delivered twice.
        await snail.finish(0, clarification)
        first = await room.reply("ask")
        assert first["will_continue"] is False
        assert first["result"]["result"] == clarification
        assert len(room.live.tool_responses) == 1
        first_args = snail.manager.run_job.await_args.kwargs
        assert first_args["consult"] is True and first_args["effort"] == "medium"
        assert question in first_args["prompt"] and context in first_args["prompt"]
        first_record = ledger.get("bedroom", first["result"]["task_id"])
        assert first_record is not None
        await room.play(first_record, clarification)

        preference = "可是我怕熱。"
        answer = "可以先設二十七度，睡前再依體感微調。"
        room.live.push(TranscriptDeltaEvent("user", preference, final=True))
        room.consult("follow", preference, continue_task_id=first_record.task_id)
        await snail.finish(1, answer)
        second = await room.reply("follow")
        assert second["result"]["result"] == answer
        follow = snail.manager.run_job.await_args.kwargs
        assert follow["consult"] is True
        assert follow["parent_job_id"] == first_args["job_id"]
        assert preference in follow["prompt"]
        assert clarification in follow["prompt"]
        second_record = ledger.get("bedroom", second["result"]["task_id"])
        assert second_record is not None
        await room.play(second_record, answer)
        room.home.execute_home_control.assert_not_awaited()

        args = {"area": "臥室", "domain": "climate", "action": "set_temperature", "value": 27}
        room.live.push(TranscriptDeltaEvent("user", "好，就設二十七度。", final=True))
        room.live.push(ToolCallEvent("set", "home_control", args))
        result = await room.reply("set")
        assert result["result"]["ok"]
        room.home.execute_home_control.assert_awaited_once()
        call = room.home.execute_home_control.await_args
        assert call.args == (args,) and call.kwargs["caller_role"] == "owner"
        assert snail.manager.run_job.await_count == 2
        assert len(ledger.list_for_conversation("bedroom")) == 2


async def test_late_input_transcription_does_not_allow_an_action_during_consult() -> None:
    snail, ledger = Snail(), TaskLedger()
    async with awake(snail, ledger) as room:
        pcm = b"\xe8\x03" * INPUT_FRAME_SAMPLES
        await room.bridge.handle_client_audio(AudioFrame(FRAME_KIND_CLIENT_PCM16K, 0, 0, 0, pcm))
        room.live.push(TranscriptDeltaEvent("user", "我想問"))
        room.consult("question", "適合設成幾度？")
        await _wait_for(lambda: len(snail.results) == 1)
        room.live.push(TranscriptDeltaEvent("user", "冷氣的設定。", final=True))
        args = {"area": "臥室", "domain": "climate", "action": "set_temperature", "value": 27}
        room.live.push(ToolCallEvent("premature", "home_control", args))
        assert "read-only" in (await room.reply("premature"))["result"]["error"]
        room.home.execute_home_control.assert_not_awaited()

        await room.bridge.handle_client_audio(
            AudioFrame(FRAME_KIND_CLIENT_PCM16K, 0, 1, INPUT_FRAME_SAMPLES, pcm)
        )
        room.live.push(TranscriptDeltaEvent("user", "好，就設二十七度。", final=True))
        room.live.push(ToolCallEvent("confirmed", "home_control", args))
        room.live.push(ToolCallEvent("confirmed", "home_control", args))
        assert (await room.reply("confirmed"))["result"]["ok"]
        room.home.execute_home_control.assert_awaited_once()


async def test_wait_hint_is_once_and_its_audio_cannot_settle_the_answer() -> None:
    snail, ledger = Snail(), TaskLedger()
    async with awake(snail, ledger) as room:
        room.consult("slow", "怎麼調比較好？")
        await _wait_for(lambda: len(snail.results) == 1)
        room.now = 2.9
        await asyncio.sleep(0.04)  # Let the 10 ms watchdog observe the clock below threshold.
        assert room.live.tool_responses == []
        room.now = 3.1
        await room.bridge.handle_client_audio(
            AudioFrame(FRAME_KIND_CLIENT_PCM16K, 0, 0, 0, b"\xe8\x03" * INPUT_FRAME_SAMPLES)
        )
        await asyncio.sleep(0.04)
        assert room.live.tool_responses == []
        # After the speaker stops, the existing ACP job may prompt once.
        room.now = 4.0
        hint = await room.reply("slow")
        assert hint["will_continue"] and hint["result"]["status"] == "working"
        room.live.push(TranscriptDeltaEvent("assistant", "我正在比對。", final=True))
        room.live.push(AudioDeltaEvent(bytes(OUTPUT_FRAME_BYTES)))
        room.live.push(ModelIdleEvent())
        await _wait_for(lambda: len(room.transport.binaries) == 1)
        hint_frame = decode_audio_frame(room.transport.binaries[0])
        await room.bridge.handle_playback_ack(
            stream_epoch=hint_frame.stream_epoch,
            played_sample_pos=hint_frame.sample_pos + hint_frame.sample_count,
            playback_active=False,
        )
        room.now = 7
        answer = "選低速模式會比較安靜。"
        await snail.finish(0, answer)
        await _wait_for(lambda: len(room.live.tool_responses) == 2)
        final = room.live.tool_responses[-1]
        assert not final["will_continue"] and final["result"]["result"] == answer
        record = ledger.get("bedroom", final["result"]["task_id"])
        assert record is not None
        assert record.delivery_status == "speaking" and record.played_samples == 0
        await room.play(record, answer)
        assert len(room.live.tool_responses) == 2
        snail.manager.run_job.assert_awaited_once()


async def test_acked_prefix_of_inline_answer_does_not_confirm_full_recommendation() -> None:
    snail, ledger = Snail(), TaskLedger()
    async with awake(snail, ledger) as room:
        room.consult("ask", "書房的風速怎麼設？")
        answer = "先用低速。覺得太悶再開窗。"
        await snail.finish(0, answer)
        final = await room.reply("ask")
        record = ledger.get("bedroom", final["result"]["task_id"])
        assert record is not None
        room.live.push(TranscriptDeltaEvent("assistant", "先用低速。", final=True))
        room.live.push(AudioDeltaEvent(bytes(OUTPUT_FRAME_BYTES)))
        room.live.push(ModelIdleEvent())
        await _wait_for(
            lambda: len(room.transport.binaries) == 1 and not room.bridge.coordinator.model_active
        )
        frame = decode_audio_frame(room.transport.binaries[0])
        await room.bridge.handle_playback_ack(
            stream_epoch=frame.stream_epoch,
            played_sample_pos=frame.sample_pos + frame.sample_count,
            playback_active=False,
        )
        assert record.delivery_status != "spoken" and record.played_samples == 0
        assert len(room.live.tool_responses) == 1
        snail.manager.run_job.assert_awaited_once()


async def test_correction_supersedes_late_result_and_retry() -> None:
    snail, ledger = Snail(), TaskLedger()
    async with awake(snail, ledger) as room:
        room.consult("first", "哪台比較快？")
        await _wait_for(lambda: len(snail.results) == 1)
        await room.bridge.handle_barge_in(played_sample_pos=0)
        room.live.push(ToolCallCancellationEvent(["first"]))
        original = ledger.list_for_conversation("bedroom")[0]
        await _wait_for(lambda: original.provider_call_id is None)
        assert original.exec_status == "running"
        correction = "等等，我更在意耗電。"
        room.live.push(TranscriptDeltaEvent("user", correction, final=True))
        room.consult("revision", correction, continue_task_id="latest")
        room.consult("revision", correction, continue_task_id="latest")
        await _wait_for(lambda: len(snail.results) == 2)
        await snail.finish(0, "舊建議是甲。")
        answer = "乙比較省電。"
        await snail.finish(1, answer)
        reply = await room.reply("revision")
        assert reply["result"]["result"] == answer
        record = ledger.get("bedroom", reply["result"]["task_id"])
        assert record is not None
        await room.play(record, answer)
        assert "舊建議是甲" not in str(room.live.tool_responses + room.live.text_contexts)
        assert len(snail.results) == 2


async def test_waiting_room_retains_result_without_cross_room_replay_or_redispatch() -> None:
    snail, ledger = Snail(), TaskLedger()
    async with awake(snail, ledger) as bedroom, awake(snail, ledger, "kitchen") as kitchen:
        bedroom.consult("shared-provider-id", "依臥室條件選哪台？")
        await _wait_for(lambda: len(snail.results) == 1)
        (original,) = ledger.list_for_conversation("bedroom")
        kitchen.consult("shared-provider-id", "剛才的結果？", continue_task_id=original.task_id)
        assert (await kitchen.reply("shared-provider-id"))["result"].get("error")
        await bedroom.bridge.sleep()
        answer = "臥室適合運轉聲較小的乙款。"
        await snail.finish(0, answer)
        await _wait_for(lambda: original.delivery_status == "retained_in_console")
        await bedroom.bridge.wake()
        await _wait_for(lambda: len(bedroom.live.text_contexts) == 1)
        assert answer in bedroom.live.text_contexts[0]
        assert bedroom.live.tool_responses == []
        assert answer not in str(kitchen.transport.texts + kitchen.live.text_contexts)
        await bedroom.play(original, f"{original.report_intros[0]}，{answer}")
        await bedroom.bridge.sleep()
        await bedroom.bridge.wake()
        assert bedroom.live.text_contexts == []
        snail.manager.run_job.assert_awaited_once()


async def test_guest_cannot_use_hidden_tool_or_continue_owner_consult() -> None:
    snail, ledger = Snail(), TaskLedger()
    async with awake(snail, ledger, role="guest", guest_can_delegate=False) as guest:
        assert guest.live.config is not None
        assert "consult_snail" not in {t.name for t in guest.live.config.tools}
        guest.consult("guess", "請給我建議。")
        assert (await guest.reply("guess"))["result"].get("error")
        snail.manager.run_job.assert_not_awaited()

    async with awake(snail, ledger, "study") as room:
        room.consult("owner", "這是主人的書房條件。")
        await _wait_for(lambda: len(snail.results) == 1)
        await room.bridge.apply_runtime_override(RuntimeOverrideMessage(simulated_role="guest"))
        room.consult("guest", "沿用剛才的條件。", continue_task_id="latest")
        assert (await room.reply("guest"))["result"].get("error")
        private_answer = "這是主人的私人建議。"
        await snail.finish(0, private_answer)
        (owner_record,) = ledger.list_for_conversation("study")
        await _wait_for(lambda: owner_record.exec_status != "running")
        assert private_answer not in str(room.live.tool_responses + room.live.text_contexts)
        snail.manager.run_job.assert_awaited_once()


async def test_home_result_finishing_after_role_change_stays_out_of_guest_context() -> None:
    snail, ledger = Snail(), TaskLedger()
    async with awake(snail, ledger) as room:
        started, release, returned = asyncio.Event(), asyncio.Event(), asyncio.Event()
        private_result = "owner-only-bedroom-state"

        async def delayed_result(*args: Any, **kwargs: Any) -> dict[str, Any]:
            started.set()
            await release.wait()
            returned.set()
            return {"ok": True, "state": private_result}

        room.home.execute_home_control.side_effect = delayed_result
        room.live.push(ToolCallEvent("owner-read", "home_control", {"action": "state"}))
        await asyncio.wait_for(started.wait(), 1)
        await room.bridge.apply_runtime_override(RuntimeOverrideMessage(simulated_role="guest"))
        release.set()
        await asyncio.wait_for(returned.wait(), 1)
        room.consult("guest-advice", "有哪些條件可以參考？")
        await snail.finish(0, "請告訴我房間大小。")
        await room.reply("guest-advice")
        assert private_result not in snail.manager.run_job.await_args.kwargs["prompt"]
        assert private_result not in str(room.live.text_contexts + room.live.tool_responses)


async def test_slow_consult_releases_live_call_and_reports_same_job_after_next_request() -> None:
    snail, ledger = Snail(), TaskLedger()
    async with awake(snail, ledger) as room:
        room.live.push(TranscriptDeltaEvent("user", "哪個做法好？", final=True))
        room.consult("ask", "哪個做法好？")
        await _wait_for(lambda: len(snail.results) == 1)
        (record,) = ledger.list_for_conversation("bedroom")
        room.now = 11.9
        assert (await room.reply("ask"))["will_continue"]
        assert not record.consult_deferred
        room.now = 12
        await _wait_for(lambda: len(room.live.tool_responses) == 2)
        notice = room.live.tool_responses[-1]
        assert notice["result"]["status"] == "continuing_in_background"
        assert notice["result"]["task_id"] == record.task_id
        assert not notice["will_continue"] and notice["scheduling"] == "WHEN_IDLE"
        assert record.consult_deferred and record.provider_call_id is None
        assert record.exec_status == "running"
        room.live.push(ModelIdleEvent())
        room.live.push(TranscriptDeltaEvent("user", "順便關燈。", final=True))
        room.live.push(
            ToolCallEvent("off", "home_control", {"domain": "light", "action": "turn_off"})
        )
        assert (await room.reply("off"))["result"]["ok"]
        room.home.execute_home_control.assert_awaited_once()
        answer = "安靜的環境可以選低風速。"
        await snail.finish(0, answer)
        await _wait_for(lambda: record.exec_status == "completed")
        assert room.live.text_contexts == []
        room.live.push(ModelIdleEvent())
        await _wait_for(lambda: len(room.live.text_contexts) == 1)
        assert answer in room.live.text_contexts[0] and not record.inline_answer
        await room.play(record, f"{record.report_intros[0]}，{answer}")
        assert len(room.live.tool_responses) == 3
        snail.manager.run_job.assert_awaited_once()
        assert snail.manager.run_job.await_args.kwargs["consult"] is True


async def test_deadline_during_another_turn_is_silent_and_stays_cancellable() -> None:
    snail, ledger = Snail(), TaskLedger()
    async with awake(snail, ledger) as room:
        room.live.push(TranscriptDeltaEvent("user", "哪個比較好？", final=True))
        room.consult("ask", "哪個比較好？")
        await _wait_for(lambda: len(snail.results) == 1)
        room.live.push(TranscriptDeltaEvent("user", "還有另外一件事。", final=True))
        await _wait_for(
            lambda: any("還有另外一件事" in t.get("text", "") for t in room.transport.texts)
        )
        room.now = 12
        notice = await room.reply("ask")
        assert notice["scheduling"] == "SILENT" and not notice["will_continue"]
        (record,) = ledger.list_for_conversation("bedroom")
        await room.bridge.handle_cancel_task(record.task_id)
        await snail.finish(0, "已取消的舊建議。")
        assert record.exec_status == "cancelled" and record.delivery_status == "suppressed"
        assert len(room.live.tool_responses) == 1 and not room.live.text_contexts
        snail.manager.run_job.assert_awaited_once()
