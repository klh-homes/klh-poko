import asyncio
import random

import pytest
from pydantic import ValidationError

from klh_poko.audio.protocol import WakeDetectedMessage
from klh_poko.conversation.rooms import RoomArbiter, same_recording


def detection(confidence: float = 0.8) -> WakeDetectedMessage:
    rng = random.Random(17)
    return WakeDetectedMessage.model_validate(
        {
            "confidence": confidence,
            "signature": [[rng.randrange(64) for _ in range(4)] for _ in range(32)],
        }
    )


async def test_disconnect_before_decision_promotes_remaining_room() -> None:
    arbiter = RoomArbiter(20)
    arbiter.register("a", "upstairs")
    arbiter.register("b", "hall")
    first = arbiter.offer("a", detection(0.99))
    second = arbiter.offer("b", detection())
    assert first is not None and second is not None
    arbiter.withdraw("a")
    assert first.cancelled() and await asyncio.wait_for(second, 1)
    # Standby in a single room incurs no election delay.
    assert arbiter.offer("b", detection()) is None


async def test_tie_honors_room_id_and_sleep_withdraws_only_current_offer() -> None:
    arbiter = RoomArbiter(20)
    arbiter.register("a", "upstairs")
    arbiter.register("b", "hall")
    first = arbiter.offer("a", detection())
    second = arbiter.offer("b", detection())
    assert first is not None and second is not None
    assert await asyncio.gather(first, second) == [False, True]
    pending = arbiter.offer("a", detection())
    arbiter.cancel_offer("a")
    assert pending is not None and pending.cancelled()
    later = arbiter.offer("a", detection())
    assert later is not None and await later


def test_flat_audio_and_legacy_detections_are_not_evidence_of_shared_speech() -> None:
    flat = [(32, 45, 33, 21)] * 32
    assert not same_recording(flat, flat)
    arbiter = RoomArbiter(180)
    arbiter.register("a", "upstairs")
    arbiter.register("b", "hall")
    assert arbiter.offer("a", WakeDetectedMessage()) is None
    assert arbiter.offer("manual-console", detection()) is None
    for invalid in ([[1, 2]] * 32, [[0, 0, 0, 0]] * 500, [[0, 0, 0, 256]] * 32):
        with pytest.raises(ValidationError):
            WakeDetectedMessage.model_validate({"signature": invalid})
