"""Lease-based Sonos ducking manager.

Design invariants:
- Acquires a ducking lease ONLY for targets currently in ``playing`` state.
- Restores volume ONLY after the last active lease ends AND ONLY while the
  speaker's volume, playback state, and group members still match Poko's
  expected state. Any manual user adjustment relinquishes ownership.
"""

from __future__ import annotations

import asyncio
import math
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True, slots=True)
class SonosSpeakerState:
    entity_id: str
    state: str  # "playing" | "paused" | "idle" | ...
    volume_level: float
    group_members: tuple[str, ...] = ()


class SonosBackend(Protocol):
    async def get_states(self, entity_ids: list[str]) -> list[SonosSpeakerState]: ...

    async def set_volume(self, entity_id: str, volume_level: float) -> None: ...


@dataclass(slots=True)
class _TrackedDuck:
    entity_id: str
    original_volume: float
    expected_ducked_volume: float
    original_group: tuple[str, ...]
    relinquished: bool = False


class SonosDuckingManager:
    """Reference-counted Sonos ducking controller with ownership relinquishment."""

    def __init__(
        self,
        *,
        backend: SonosBackend,
        target_entities: list[str],
        duck_volume: float = 0.15,
        volume_tolerance: float = 0.02,
    ) -> None:
        self._backend = backend
        self._targets = list(target_entities)
        self._duck_volume = duck_volume
        self._tol = volume_tolerance
        self._leases: set[str] = set()
        self._tracked: dict[str, _TrackedDuck] = {}
        self._lock = asyncio.Lock()

    @property
    def active_leases(self) -> set[str]:
        return set(self._leases)

    @property
    def tracked_entities(self) -> list[str]:
        return list(self._tracked.keys())

    async def acquire_lease(self, lease_id: str) -> list[str]:
        """Acquire a ducking lease; ducks playing targets on first lease only."""
        async with self._lock:
            already_active = bool(self._leases)
            self._leases.add(lease_id)
            if already_active or not self._targets:
                return list(self._tracked.keys())

            states = await self._backend.get_states(self._targets)
            ducked: list[str] = []
            for sp in states:
                if sp.state != "playing":
                    continue
                if sp.volume_level <= self._duck_volume + self._tol:
                    continue
                await self._backend.set_volume(sp.entity_id, self._duck_volume)
                self._tracked[sp.entity_id] = _TrackedDuck(
                    entity_id=sp.entity_id,
                    original_volume=sp.volume_level,
                    expected_ducked_volume=self._duck_volume,
                    original_group=sp.group_members,
                )
                ducked.append(sp.entity_id)
            return ducked

    async def release_lease(self, lease_id: str) -> dict[str, str]:
        """Release a lease; restores targets on last lease unless user took ownership.

        Preserves tracked entries across transient backend errors so restoration can be retried.
        """
        async with self._lock:
            self._leases.discard(lease_id)
            if self._leases or not self._tracked:
                return {}

            entity_ids = list(self._tracked.keys())
            current_states = {sp.entity_id: sp for sp in await self._backend.get_states(entity_ids)}

            outcomes: dict[str, str] = {}
            for entity_id in entity_ids:
                entry = self._tracked[entity_id]
                cur = current_states.get(entity_id)
                if cur is None:
                    self._tracked.pop(entity_id, None)
                    outcomes[entity_id] = "missing"
                    continue

                volume_matches = math.isclose(
                    cur.volume_level,
                    entry.expected_ducked_volume,
                    abs_tol=self._tol,
                )
                group_matches = cur.group_members == entry.original_group
                state_matches = cur.state == "playing"

                if not (volume_matches and group_matches and state_matches):
                    entry.relinquished = True
                    self._tracked.pop(entity_id, None)
                    outcomes[entity_id] = "relinquished"
                    continue

                await self._backend.set_volume(entity_id, entry.original_volume)
                self._tracked.pop(entity_id, None)
                outcomes[entity_id] = "restored"
            return outcomes
