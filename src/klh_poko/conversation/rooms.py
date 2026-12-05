"""Short-lived, in-process elections for overlapping room wake detections."""

from __future__ import annotations

import asyncio
import math
from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any

from klh_poko.audio.protocol import FRAME_DURATION_MS, WakeDetectedMessage, WakeSignature
from klh_poko.conversation.calibration import ArbitrationSettings

DEFAULT_SETTINGS = ArbitrationSettings()
HISTORY_LIMIT = 32
DETAIL_LIMIT = 16


@dataclass(frozen=True)
class _Match:
    lag_ms: int
    eligible_bands: int
    matching_bands: int
    # Correlation of the last band needed to meet required_bands, when eligible.
    correlation: float | None

    def rank(self) -> tuple[int, float, int, int]:
        return (
            self.matching_bands,
            self.correlation if self.correlation is not None else -2,
            self.eligible_bands,
            -abs(self.lag_ms),
        )


def _compare(left: WakeSignature, right: WakeSignature, settings: ArbitrationSettings) -> _Match:
    """Choose the strongest alignment, retaining only aggregate evidence."""
    lag = settings.max_lag_ms // FRAME_DURATION_MS
    best: _Match | None = None
    for shift in range(-lag, lag + 1):
        start = max(0, -shift)
        stop = min(len(left), len(right) - shift)
        count = stop - start
        scores = []
        for band in range(4):
            a = [frame[band] for frame in left[start:stop]]
            b = [frame[band] for frame in right[start + shift : stop + shift]]
            mean_a, mean_b = sum(a) / count, sum(b) / count
            var_a = sum((x - mean_a) ** 2 for x in a)
            var_b = sum((y - mean_b) ** 2 for y in b)
            if min(var_a, var_b) < settings.min_variation_db**2 * count:
                continue
            cov = sum((x - mean_a) * (y - mean_b) for x, y in zip(a, b, strict=True))
            scores.append(max(-1.0, min(1.0, cov / math.sqrt(var_a * var_b))))
        scores.sort(reverse=True)
        match = _Match(
            shift * FRAME_DURATION_MS,
            len(scores),
            sum(score >= settings.min_correlation for score in scores),
            scores[settings.required_bands - 1] if len(scores) >= settings.required_bands else None,
        )
        if best is None or match.rank() > best.rank():
            best = match
    assert best is not None
    return best


def same_recording(
    left: WakeSignature, right: WakeSignature, settings: ArbitrationSettings = DEFAULT_SETTINGS
) -> bool:
    return _compare(left, right, settings).matching_bands >= settings.required_bands


@dataclass
class _Candidate:
    connection: str
    room: str
    confidence: float
    signature: WakeSignature
    decision: asyncio.Future[bool]


@dataclass(eq=False)
class _Election:
    settings: ArbitrationSettings
    candidates: list[_Candidate] = field(default_factory=list)
    comparisons: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=DETAIL_LIMIT))
    timer: asyncio.TimerHandle | None = None

    def accepts(self, room: str, signature: WakeSignature) -> bool:
        if any(c.room == room for c in self.candidates):
            return False
        for candidate in self.candidates:
            match = _compare(candidate.signature, signature, self.settings)
            matched = match.matching_bands >= self.settings.required_bands
            self.comparisons.append(
                {
                    "rooms": [candidate.room[:80], room[:80]],
                    "matched": matched,
                    **asdict(match),
                }
            )
            if not matched:
                return False
        return True


class RoomArbiter:
    def __init__(self, window_ms: int) -> None:
        self.settings = ArbitrationSettings(window_ms=window_ms)
        self._rooms: dict[str, str] = {}
        self._elections: list[_Election] = []
        self.recent: deque[dict[str, Any]] = deque(maxlen=HISTORY_LIMIT)

    def register(self, connection: str, room: str) -> None:
        self._rooms[connection] = room

    def withdraw(self, connection: str) -> None:
        self._rooms.pop(connection, None)
        self.cancel_offer(connection)

    def cancel_offer(self, connection: str) -> None:
        """A client that slept, disconnected or re-registered cannot win later."""
        for election in self._elections.copy():
            for candidate in election.candidates.copy():
                if candidate.connection == connection:
                    candidate.decision.cancel()
                    election.candidates.remove(candidate)
            if not election.candidates:
                if election.timer:
                    election.timer.cancel()
                self._elections.remove(election)

    def offer(self, connection: str, wake: WakeDetectedMessage) -> asyncio.Future[bool] | None:
        """None means immediate wake (manual, legacy, single room or disabled)."""
        room = self._rooms.get(connection)
        signature = wake.signature
        if not room or signature is None:
            return None
        if all(registered == room for registered in self._rooms.values()):
            return None
        loop = asyncio.get_running_loop()
        for election in self._elections:
            if election.accepts(room, signature):
                break
        else:
            if not self.settings.window_ms:
                return None
            election = _Election(self.settings)
            self._elections.append(election)
            election.timer = loop.call_later(
                election.settings.window_ms / 1000, self._decide, election
            )
        decision = loop.create_future()
        election.candidates.append(
            _Candidate(connection, room, wake.confidence, signature, decision)
        )
        return decision

    def _decide(self, election: _Election) -> None:
        self._elections.remove(election)
        live = [c for c in election.candidates if not c.decision.done()]
        if live:
            winner = min(live, key=lambda c: (-c.confidence, c.room, c.connection))
            self.recent.appendleft(
                {
                    "time": datetime.now(UTC).isoformat(),
                    "winner": winner.room[:80],
                    "decision": "highest_confidence" if len(live) > 1 else "independent",
                    "candidate_count": len(live),
                    "candidates": [
                        {"room": c.room[:80], "confidence": c.confidence}
                        for c in live[:DETAIL_LIMIT]
                    ],
                    "comparisons": list(election.comparisons),
                    "settings": election.settings.model_dump(),
                }
            )
            for candidate in live:
                candidate.decision.set_result(candidate is winner)
