"""Short-lived, in-process elections for overlapping room wake detections."""

from __future__ import annotations

import asyncio
import math
from dataclasses import dataclass, field

from klh_poko.audio.protocol import WakeDetectedMessage, WakeSignature


def same_recording(left: WakeSignature, right: WakeSignature) -> bool:
    """Compare time-varying band levels across microphones with different gain."""
    # The detector evaluates every 80 ms. Allow up to two detection hops of skew.
    for shift in range(-8, 9):
        start = max(0, -shift)
        stop = min(len(left), len(right) - shift)
        count = stop - start
        matches = 0
        for band in range(4):
            a = [frame[band] for frame in left[start:stop]]
            b = [frame[band] for frame in right[start + shift : stop + shift]]
            mean_a, mean_b = sum(a) / count, sum(b) / count
            var_a = sum((x - mean_a) ** 2 for x in a)
            var_b = sum((y - mean_b) ** 2 for y in b)
            # Steady background levels provide no evidence of shared speech.
            if min(var_a, var_b) < 9 * count:
                continue
            cov = sum((x - mean_a) * (y - mean_b) for x, y in zip(a, b, strict=True))
            if cov >= 0.94 * math.sqrt(var_a * var_b):
                matches += 1
        if matches >= 3:
            return True
    return False


@dataclass
class _Candidate:
    connection: str
    room: str
    confidence: float
    signature: WakeSignature
    decision: asyncio.Future[bool]


@dataclass(eq=False)
class _Election:
    candidates: list[_Candidate] = field(default_factory=list)
    timer: asyncio.TimerHandle | None = None


class RoomArbiter:
    def __init__(self, window_ms: int) -> None:
        self._window = window_ms / 1000
        self._rooms: dict[str, str] = {}
        self._elections: list[_Election] = []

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
        if not self._window or not room or signature is None or len(self._rooms) < 2:
            return None
        loop = asyncio.get_running_loop()
        for election in self._elections:
            if all(
                c.room != room and same_recording(c.signature, signature)
                for c in election.candidates
            ):
                break
        else:
            election = _Election()
            self._elections.append(election)
            election.timer = loop.call_later(self._window, self._decide, election)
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
            for candidate in live:
                candidate.decision.set_result(candidate is winner)
