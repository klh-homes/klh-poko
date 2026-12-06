from __future__ import annotations

import pytest

from klh_poko.conversation.timing import AcpMode, TimingHistory, TurnTimings


@pytest.mark.parametrize("mode,startup", [("fresh", 400), ("reused", 3)])
def test_consult_result_excludes_hint_even_when_hint_drains_late(
    mode: AcpMode, startup: int
) -> None:
    now = 20.0
    history = TimingHistory()
    timing = TurnTimings(history=history, clock=lambda: now)
    turn = timing.begin(2)
    timing.speech_ended(turn, at=19.8)
    timing.decide(turn, "consult")
    now += 3
    timing.hint(turn)
    timing.pcm(turn, epoch=2, start_pos=0, end_pos=480, useful=False)
    timing.acp(turn, mode=mode, startup_ms=startup, calculation_ms=3500)
    now += 1
    timing.result(turn)
    timing.pcm(turn, epoch=2, start_pos=480, end_pos=720, useful=False)
    timing.ack(epoch=2, played_pos=720)
    row = history.snapshot()[0]
    assert (row["output_source"], row["hint"]) == (None, "playback_ack")
    now += 0.1
    timing.pcm(turn, epoch=2, start_pos=720, end_pos=1200)
    timing.ack(epoch=2, played_pos=720)  # Cursor at the boundary has played only the hint.
    timing.ack(epoch=2, played_pos=1201)  # Unsent position.
    timing.ack(epoch=1, played_pos=1200)
    row = history.snapshot()[0]
    assert row["output_source"] == "server_send"
    assert row["result_to_send_ms"] == 100
    assert row["result_to_ack_ms"] is None
    now += 0.05
    timing.ack(epoch=2, played_pos=721)
    now += 0.2
    timing.ack(epoch=2, played_pos=1200)
    assert history.snapshot()[0] == {
        "turn": 1,
        "route": "consult",
        "decision_ms": 200,
        "acp_mode": mode,
        "startup_ms": startup,
        "calculation_ms": 3500,
        "hint": "playback_ack",
        "output_source": "playback_ack",
        "result_to_send_ms": 100,
        "result_to_ack_ms": 150,
        "speech_to_send_ms": 4300,
        "speech_to_ack_ms": 4350,
    }


def test_direct_late_search_grounding_and_follow_on_tool() -> None:
    now = 0.0
    history = TimingHistory()
    timing = TurnTimings(history=history, clock=lambda: now)
    turn = timing.begin(0)
    timing.speech_ended(turn)
    now = 0.5
    timing.pcm(turn, epoch=0, start_pos=80, end_pos=180)
    assert history.snapshot()[0]["route"] == "direct"
    now = 0.7
    timing.decide(turn, "search")
    row = history.snapshot()[0]
    assert (row["route"], row["decision_ms"], row["speech_to_send_ms"]) == ("search", 700, 500)
    assert row["result_to_send_ms"] is None

    timing.decide(turn, "ha")  # Previous audio was only a preamble to the tool action.
    timing.decide(turn, "search")
    timing.pcm(turn, epoch=0, start_pos=180, end_pos=280)
    timing.ack(epoch=0, played_pos=280)
    row = history.snapshot()[0]
    assert (row["route"], row["output_source"], row["speech_to_ack_ms"]) == ("ha", None, None)
    now = 1.0
    timing.result(turn)
    now = 1.25
    timing.pcm(turn, epoch=0, start_pos=280, end_pos=380)
    row = history.snapshot()[0]
    assert (row["output_source"], row["result_to_send_ms"]) == ("server_send", 250)


def test_superseded_turn_flush_and_connection_scopes_and_bounded_history() -> None:
    history = TimingHistory()
    timing = TurnTimings(history=history)
    other = TurnTimings(history=history)
    old = timing.begin(0)
    timing.decide(old, "delegate")
    timing.result(old)
    timing.pcm(old, epoch=0, start_pos=0, end_pos=100)
    original = history.snapshot()[0]
    new = timing.begin(0)
    remote = other.begin(0)
    for stale in (None, old, remote):
        timing.speech_ended(stale)
        timing.decide(stale, "ha")
        timing.acp(stale, mode="reused", startup_ms=1, calculation_ms=2)
        timing.result(stale)
        timing.hint(stale)
        timing.pcm(stale, epoch=0, start_pos=100, end_pos=101)
    assert all(row["route"] is None for row in history.snapshot()[:2])
    timing.pcm(new, epoch=0, start_pos=100, end_pos=101)
    timing.ack(epoch=0, played_pos=100)
    timing.invalidate()
    timing.ack(epoch=0, played_pos=101)
    timing.acp(new, mode="fresh", startup_ms=40, calculation_ms=50)
    rows = history.snapshot()
    assert rows[-1] == original
    assert rows[1]["output_source"] == "server_send"
    assert rows[1]["acp_mode"] is None
    assert rows[0]["output_source"] is None
    for _ in range(33):
        other.begin(1)
    assert [r["turn"] for r in history.snapshot()] == list(range(36, 4, -1))


def test_provisional_pcm_keeps_original_send_and_ack_times_at_classification() -> None:
    now = 100.0
    history = TimingHistory()
    timing = TurnTimings(history=history, clock=lambda: now)
    turn = timing.begin(0)
    timing.speech_ended(turn)
    timing.decide(turn, "consult")
    timing.hint(turn)
    timing.provisional_pcm(turn, epoch=0, start_pos=0, end_pos=40)
    now += 0.1
    timing.result(turn)
    timing.provisional_pcm(turn, epoch=0, start_pos=40, end_pos=80)
    timing.ack(epoch=0, played_pos=65)
    timing.confirm_pcm(turn, useful=False)
    row = history.snapshot()[0]
    assert (row["hint"], row["output_source"]) == ("playback_ack", None)
    now += 0.5
    timing.provisional_pcm(turn, epoch=0, start_pos=80, end_pos=100)
    now += 0.02
    timing.provisional_pcm(turn, epoch=0, start_pos=100, end_pos=120)
    timing.ack(epoch=1, played_pos=100)
    timing.ack(epoch=0, played_pos=80)
    timing.ack(epoch=0, played_pos=121)
    now += 0.1
    timing.ack(epoch=0, played_pos=81)
    now += 2.0
    assert history.snapshot()[0]["output_source"] is None
    timing.confirm_pcm(turn, useful=True)
    row = history.snapshot()[0]
    assert (row["result_to_send_ms"], row["result_to_ack_ms"]) == (500, 620)
    assert (row["speech_to_ack_ms"], row["hint"]) == (720, "playback_ack")


def test_ambiguous_superseded_and_discarded_provisional_pcm_is_never_attributed() -> None:
    history = TimingHistory()
    timing = TurnTimings(history=history)
    old = timing.begin(3)
    timing.decide(old, "consult")
    timing.provisional_pcm(old, epoch=3, start_pos=0, end_pos=40)
    timing.result(old)
    timing.provisional_pcm(old, epoch=3, start_pos=40, end_pos=80)
    timing.confirm_pcm(old, useful=True)
    assert history.snapshot()[0]["output_source"] is None
    timing.provisional_pcm(old, epoch=3, start_pos=80, end_pos=100)
    new = timing.begin(3)
    timing.confirm_pcm(new, useful=False)
    assert history.snapshot()[0]["hint"] == "none"
    timing.decide(new, "delegate")
    timing.result(new)
    timing.provisional_pcm(new, epoch=2, start_pos=100, end_pos=120)
    timing.confirm_pcm(new, useful=True)
    assert history.snapshot()[0]["output_source"] is None
    timing.provisional_pcm(new, epoch=3, start_pos=100, end_pos=120)
    timing.ack(epoch=3, played_pos=120)
    timing.confirm_pcm(old, useful=False)  # A stale callback must leave the new stage intact.
    timing.discard_pcm()
    timing.confirm_pcm(new, useful=True)
    timing.provisional_pcm(new, epoch=3, start_pos=120, end_pos=140)
    timing.confirm_pcm(new, useful=True)
    assert history.snapshot()[0]["output_source"] == "server_send"
    timing.ack(epoch=3, played_pos=125)
    assert history.snapshot()[0]["output_source"] == "playback_ack"
    assert history.snapshot()[1]["output_source"] is None
