"""Bounded voice-turn diagnostics. All timestamps use the bridge's monotonic clock."""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from itertools import count
from typing import Literal

type Route = Literal["direct", "search", "ha", "consult", "delegate", "timer"]
type AcpMode = Literal["fresh", "reused"]
type TimingValue = int | str | float | None


def _elapsed_ms(start: float | None, end: float | None) -> int | None:
    if start is None or end is None or end < start:
        return None
    return round((end - start) * 1000)


@dataclass(slots=True)
class _FirstAudio:
    start_pos: int
    sent: float
    after_result: bool
    acknowledged: float | None = None


@dataclass(slots=True)
class _Turn:
    number: int
    epoch: int
    speech_end: float | None = None
    route: Route | None = None
    decision: float | None = None
    acp_mode: AcpMode | None = None
    startup_ms: float | None = None
    calculation_ms: float | None = None
    hint_requested: bool = False
    hint: _FirstAudio | None = None
    result_ready: float | None = None
    answer: _FirstAudio | None = None
    sent_end: int = 0

    def snapshot(self) -> dict[str, TimingValue]:
        hint = "none"
        if self.hint is not None:
            hint = "playback_ack" if self.hint.acknowledged is not None else "server_send"
        elif self.hint_requested:
            hint = "requested"
        sent = self.answer.sent if self.answer is not None else None
        ack = self.answer.acknowledged if self.answer is not None else None
        source = None
        if self.answer is not None:
            source = "playback_ack" if ack is not None else "server_send"
        return {
            "turn": self.number,
            "route": self.route,
            "decision_ms": _elapsed_ms(self.speech_end, self.decision),
            "acp_mode": self.acp_mode,
            "startup_ms": self.startup_ms,
            "calculation_ms": self.calculation_ms,
            "hint": hint,
            "output_source": source,
            "result_to_send_ms": _elapsed_ms(self.result_ready, sent),
            "result_to_ack_ms": _elapsed_ms(self.result_ready, ack),
            "speech_to_send_ms": _elapsed_ms(self.speech_end, sent),
            "speech_to_ack_ms": _elapsed_ms(self.speech_end, ack),
        }


class TimingHistory:
    """Shared by the app's bridges. Rows are anonymous and disappear on restart."""

    def __init__(self) -> None:
        self._turns: deque[_Turn] = deque(maxlen=32)
        self._numbers = count(1)

    def _begin(self, epoch: int) -> _Turn:
        row = _Turn(next(self._numbers), epoch)
        self._turns.appendleft(row)
        return row

    def snapshot(self) -> list[dict[str, TimingValue]]:
        return [row.snapshot() for row in self._turns]


class TurnTimings:
    """One connection's attribution scope; capture the handle before scheduling async work."""

    def __init__(
        self,
        *,
        history: TimingHistory | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._history = history if history is not None else TimingHistory()
        self._clock = clock
        self._active: _Turn | None = None
        self._pending: _FirstAudio | None = None

    @property
    def current(self) -> int | None:
        return self._active.number if self._active is not None else None

    def begin(self, epoch: int) -> int:
        self.discard_pcm()
        self._active = self._history._begin(epoch)
        return self._active.number

    def invalidate(self) -> None:
        self.discard_pcm()
        self._active = None

    def _get(self, turn: int | None) -> _Turn | None:
        row = self._active
        return row if row is not None and row.number == turn else None

    def speech_ended(self, turn: int | None, *, at: float | None = None) -> None:
        if (row := self._get(turn)) is not None and row.speech_end is None:
            row.speech_end = self._clock() if at is None else at

    def decide(self, turn: int | None, route: Route) -> None:
        row = self._get(turn)
        if row is None or row.route == route:
            return
        if row.route is not None and route == "direct":
            return
        if row.route not in (None, "direct") and route == "search":
            return  # Grounding may arrive after a follow-on tool call.
        row.route = route
        row.decision = self._clock()
        if route not in ("direct", "search"):
            # A preamble or a prior tool's audio is no longer the substantive answer.
            row.result_ready = None
            row.answer = None
            self.discard_pcm()

    def acp(
        self,
        turn: int | None,
        *,
        mode: AcpMode,
        startup_ms: float,
        calculation_ms: float,
    ) -> None:
        if (row := self._get(turn)) is not None:
            row.acp_mode = mode
            row.startup_ms = startup_ms
            row.calculation_ms = calculation_ms

    def result(self, turn: int | None) -> None:
        if (row := self._get(turn)) is not None and row.result_ready is None:
            row.result_ready = self._clock()

    def hint(self, turn: int | None) -> None:
        if (row := self._get(turn)) is not None:
            row.hint_requested = True

    def _sent_frame(
        self, turn: int | None, epoch: int, start_pos: int, end_pos: int
    ) -> _Turn | None:
        row = self._get(turn)
        if row is None or row.epoch != epoch or end_pos <= start_pos or start_pos < row.sent_end:
            return None
        row.sent_end = end_pos
        return row

    def pcm(
        self,
        turn: int | None,
        *,
        epoch: int,
        start_pos: int,
        end_pos: int,
        useful: bool = True,
    ) -> None:
        """Record a successfully sent PCM range whose purpose is already known."""
        row = self._sent_frame(turn, epoch, start_pos, end_pos)
        if row is None:
            return
        if not useful:
            if row.hint is None:
                row.hint = _FirstAudio(start_pos, self._clock(), after_result=False)
            return
        if row.answer is not None or (
            row.route not in (None, "direct", "search") and row.result_ready is None
        ):
            return
        self.decide(turn, "direct")
        row.answer = _FirstAudio(
            start_pos, self._clock(), after_result=row.result_ready is not None
        )

    def provisional_pcm(
        self, turn: int | None, *, epoch: int, start_pos: int, end_pos: int
    ) -> None:
        """Keep the first send timestamp until the provider transcript identifies the utterance."""
        row = self._sent_frame(turn, epoch, start_pos, end_pos)
        if row is not None and self._pending is None:
            self._pending = _FirstAudio(
                start_pos, self._clock(), after_result=row.result_ready is not None
            )

    def confirm_pcm(self, turn: int | None, *, useful: bool) -> None:
        row = self._get(turn)
        audio = self._pending
        if row is None or audio is None:
            return
        if useful:
            # An utterance that started before the result could contain a hint.
            # Without word-to-sample alignment, leave its answer latency unmeasured.
            if audio.after_result and row.answer is None:
                row.answer = audio
        elif row.hint is None:
            row.hint = audio
        self.discard_pcm()

    def discard_pcm(self) -> None:
        self._pending = None

    def ack(self, *, epoch: int, played_pos: int) -> None:
        """Timestamp server receipt of cursor progress in this turn's stream coordinates."""
        row = self._active
        if row is None or row.epoch != epoch or played_pos > row.sent_end:
            return
        for audio in (self._pending, row.answer, row.hint):
            if audio is not None and audio.acknowledged is None and played_pos > audio.start_pos:
                audio.acknowledged = self._clock()
