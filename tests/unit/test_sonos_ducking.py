"""L1 Unit tests for lease-based Sonos ducking and manual-change relinquishment."""

from __future__ import annotations

from klh_poko.home.sonos import SonosDuckingManager, SonosSpeakerState


class FakeSonosBackend:
    def __init__(self, speakers: dict[str, SonosSpeakerState]) -> None:
        self.speakers = dict(speakers)
        self.volume_calls: list[tuple[str, float]] = []

    async def get_states(self, entity_ids: list[str]) -> list[SonosSpeakerState]:
        return [self.speakers[eid] for eid in entity_ids if eid in self.speakers]

    async def set_volume(self, entity_id: str, volume_level: float) -> None:
        self.volume_calls.append((entity_id, volume_level))
        cur = self.speakers[entity_id]
        self.speakers[entity_id] = SonosSpeakerState(
            entity_id=cur.entity_id,
            state=cur.state,
            volume_level=volume_level,
            group_members=cur.group_members,
        )


async def test_sonos_ducking_acquires_only_playing_and_restores_on_last_lease() -> None:
    backend = FakeSonosBackend(
        {
            "media_player.living": SonosSpeakerState(
                entity_id="media_player.living",
                state="playing",
                volume_level=0.50,
                group_members=("media_player.living", "media_player.dining"),
            ),
            "media_player.bedroom": SonosSpeakerState(
                entity_id="media_player.bedroom",
                state="paused",
                volume_level=0.40,
            ),
        }
    )
    mgr = SonosDuckingManager(
        backend=backend,
        target_entities=["media_player.living", "media_player.bedroom"],
        duck_volume=0.15,
    )

    ducked = await mgr.acquire_lease("conv-1")
    assert ducked == ["media_player.living"]
    assert backend.volume_calls == [("media_player.living", 0.15)]

    # Second concurrent lease does NOT duck again.
    await mgr.acquire_lease("conv-2")
    assert len(backend.volume_calls) == 1

    # Releasing first lease does NOT restore yet.
    assert await mgr.release_lease("conv-1") == {}
    assert backend.speakers["media_player.living"].volume_level == 0.15

    # Releasing last lease restores original volume.
    outcomes = await mgr.release_lease("conv-2")
    assert outcomes == {"media_player.living": "restored"}
    assert backend.speakers["media_player.living"].volume_level == 0.50


async def test_sonos_relinquishes_ownership_on_manual_volume_or_regroup() -> None:
    backend = FakeSonosBackend(
        {
            "media_player.living": SonosSpeakerState(
                entity_id="media_player.living",
                state="playing",
                volume_level=0.50,
                group_members=("media_player.living",),
            ),
            "media_player.dining": SonosSpeakerState(
                entity_id="media_player.dining",
                state="playing",
                volume_level=0.45,
                group_members=("media_player.dining",),
            ),
        }
    )
    mgr = SonosDuckingManager(
        backend=backend,
        target_entities=["media_player.living", "media_player.dining"],
        duck_volume=0.15,
    )
    await mgr.acquire_lease("conv-1")

    # User manually turns up living room volume -> Poko must NOT overwrite it on release!
    backend.speakers["media_player.living"] = SonosSpeakerState(
        entity_id="media_player.living",
        state="playing",
        volume_level=0.70,
        group_members=("media_player.living",),
    )
    # User regroups dining room -> Poko relinquishes dining room too!
    backend.speakers["media_player.dining"] = SonosSpeakerState(
        entity_id="media_player.dining",
        state="playing",
        volume_level=0.15,
        group_members=("media_player.dining", "media_player.kitchen"),
    )

    outcomes = await mgr.release_lease("conv-1")
    assert outcomes == {
        "media_player.living": "relinquished",
        "media_player.dining": "relinquished",
    }
    assert backend.speakers["media_player.living"].volume_level == 0.70
    assert backend.speakers["media_player.dining"].volume_level == 0.15


async def test_sonos_serializes_concurrent_acquire_release_and_retries_after_error() -> None:
    import asyncio

    read_started = asyncio.Event()
    allow_read_finish = asyncio.Event()
    fail_once = True

    class _FlakyBackend(FakeSonosBackend):
        async def get_states(self, entity_ids: list[str]) -> list[SonosSpeakerState]:
            if not read_started.is_set():
                read_started.set()
                await allow_read_finish.wait()
            return await super().get_states(entity_ids)

        async def set_volume(self, entity_id: str, volume_level: float) -> None:
            nonlocal fail_once
            if volume_level == 0.50 and fail_once:
                fail_once = False
                raise RuntimeError("transient HA timeout")
            await super().set_volume(entity_id, volume_level)

    backend = _FlakyBackend(
        {
            "media_player.living": SonosSpeakerState(
                entity_id="media_player.living",
                state="playing",
                volume_level=0.50,
            )
        }
    )
    mgr = SonosDuckingManager(
        backend=backend,
        target_entities=["media_player.living"],
        duck_volume=0.15,
    )

    acq_task = asyncio.create_task(mgr.acquire_lease("c1"))
    await asyncio.wait_for(read_started.wait(), timeout=2.0)

    # Release starts while acquire is mid-await -> lock serializes them.
    rel_task = asyncio.create_task(mgr.release_lease("c1"))
    allow_read_finish.set()
    await acq_task

    # First release hits transient error -> tracked restoration record MUST stay intact.
    try:
        await rel_task
    except RuntimeError:
        pass
    assert mgr.tracked_entities == ["media_player.living"]
    assert backend.speakers["media_player.living"].volume_level == 0.15

    # Retrying release restores original volume cleanly.
    outcomes = await mgr.release_lease("c1")
    assert outcomes == {"media_player.living": "restored"}
    assert backend.speakers["media_player.living"].volume_level == 0.50
    assert mgr.tracked_entities == []
