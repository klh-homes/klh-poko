import asyncio
import random

import pytest
from pydantic import ValidationError

from klh_poko.audio.protocol import WakeDetectedMessage
from klh_poko.conversation.calibration import ArbitrationSettings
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


async def test_settings_snapshot_and_recent_matching_and_near_miss_evidence() -> None:
    arbiter = RoomArbiter(10)
    arbiter.register("private-connection-a", "kitchen")
    arbiter.register("private-connection-b", "hall")
    original = detection()
    assert original.signature is not None
    # Three identical bands and an inverted fourth; the second device is 40 ms behind.
    rows = [(a, b, c, 90 - d) for a, b, c, d in original.signature]
    delayed = WakeDetectedMessage(confidence=0.99, signature=rows[-2:] + rows[:-2])

    first = arbiter.offer("private-connection-a", original)
    # An in-flight election still finishes if calibration disables new elections.
    arbiter.settings = ArbitrationSettings(window_ms=0, required_bands=4)
    second = arbiter.offer("private-connection-b", delayed)
    assert first is not None and second is not None
    assert await asyncio.gather(first, second) == [False, True]
    record = arbiter.recent[0]
    (pair,) = record["comparisons"]
    assert (record["winner"], record["settings"]["required_bands"]) == ("hall", 3)
    assert pair["lag_ms"] == 40 and pair["matching_bands"] == 3 and pair["correlation"] == 1
    assert pair["matched"] and pair["rooms"] == ["kitchen", "hall"]

    assert arbiter.offer("private-connection-a", original) is None
    arbiter.settings = ArbitrationSettings(window_ms=10, required_bands=4)
    left = arbiter.offer("private-connection-a", original)
    right = arbiter.offer("private-connection-b", delayed)
    assert left is not None and right is not None
    assert await asyncio.gather(left, right) == [True, True]
    recent = list(arbiter.recent)[:2]
    assert {r["winner"] for r in recent} == {"hall", "kitchen"}
    (pair,) = next(r["comparisons"] for r in recent if r["comparisons"])
    assert not pair["matched"] and pair["matching_bands"] == 3 and pair["lag_ms"] == 40
    assert pair["correlation"] == -1
    assert "private-connection" not in str(recent) and "signature" not in str(recent)

    arbiter.settings = ArbitrationSettings(window_ms=0)
    assert arbiter.offer("private-connection-a", original) is None


def test_lag_variation_and_correlation_controls_change_matches() -> None:
    original = detection().signature
    assert original is not None
    shifted = original[2:] + original[:2]
    assert same_recording(original, shifted, ArbitrationSettings(max_lag_ms=40))
    assert not same_recording(original, shifted, ArbitrationSettings(max_lag_ms=20))
    assert not same_recording(original, original, ArbitrationSettings(min_variation_db=32))
    rng = random.Random(36)
    noisy = [tuple(x + rng.randrange(26) for x in row) for row in original]
    distorted = WakeDetectedMessage.model_validate({"signature": noisy}).signature
    assert distorted is not None
    assert same_recording(original, distorted, ArbitrationSettings(min_correlation=0.85))
    assert not same_recording(original, distorted, ArbitrationSettings(min_correlation=0.98))


async def test_election_history_is_bounded() -> None:
    arbiter = RoomArbiter(1)
    arbiter.register("a", "kitchen")
    arbiter.register("b", "hall")
    pending = [arbiter.offer("a", detection()) for _ in range(35)]
    assert all(await asyncio.gather(*(decision for decision in pending if decision is not None)))
    assert len(arbiter.recent) == 32
