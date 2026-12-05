"""Project affinity and bounded connection recovery for one awake conversation."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable
from contextlib import suppress
from dataclasses import replace
from typing import Literal

from klh_poko.live.base import LiveSessionConfig, LiveVoiceAdapter, UsageEvent
from klh_poko.live.projects import ProjectLedger, ProjectReservation

log = logging.getLogger(__name__)
HANDSHAKE_TIMEOUT_SECONDS = 10.0


def _failure_kind(error: Exception | str) -> Literal["credential", "quota", "handle", "transient"]:
    response = getattr(error, "response", None)
    code = getattr(response, "status_code", None) or getattr(error, "code", None)
    detail = str(error).lower()  # Inspect locally. Provider exceptions can include credentials.
    if code in (401, 403) or re.search(
        r"\b(401|403|unauthenticated|permission_denied|api_key_invalid)\b", detail
    ):
        return "credential"
    if code == 429 or re.search(r"\b(429|resource_exhausted|quota)\b", detail):
        return "quota"
    if code in (400, 404) or "handle" in detail or "resum" in detail:
        return "handle"
    return "transient"


class ProjectRoute:
    """One lease across adapters/reconnects, released at sleep or LAN disconnect."""

    def __init__(self, ledger: ProjectLedger, factory: Callable[[str], LiveVoiceAdapter]) -> None:
        self._ledger = ledger
        self._factory = factory
        self._lease: ProjectReservation | None = None
        self.resumed = False
        self._generation = 0
        self._empty_drops = 0

    def finish(self) -> None:
        self._generation += 1
        if self._lease:
            self._ledger.settle(self._lease)
            self._lease = None
        self.resumed = False
        self._empty_drops = 0

    def record_usage(self, event: UsageEvent) -> None:
        if self._lease:
            self._ledger.record_usage(self._lease, event)

    def received_content(self) -> None:
        self._empty_drops = 0

    def dropped(self, reason: str) -> bool:
        """Return True if this transport lost its handle or project."""
        self._empty_drops += 1
        kind = _failure_kind(reason)
        if self._lease and (kind in ("credential", "quota") or self._empty_drops >= 3):
            self._ledger.mark_unhealthy(self._lease.alias, invalid_key=kind == "credential")
            self.finish()
            return True
        return kind == "handle"

    async def connect(self, config: LiveSessionConfig, *, attempts: int) -> LiveVoiceAdapter:
        generation = self._generation
        handle = config.resumption_handle if self._lease else None
        attempted_projects: set[str] = set()
        while True:
            if self._lease is None:
                self._lease = self._ledger.reserve(exclude=attempted_projects)
            lease = self._lease
            attempted_projects.add(lease.alias)
            kind = "transient"
            for attempt in range(max(1, attempts)):
                adapter = None
                try:
                    adapter = self._factory(lease.alias)
                    async with asyncio.timeout(HANDSHAKE_TIMEOUT_SECONDS):
                        await adapter.connect(replace(config, resumption_handle=handle))
                    if generation != self._generation:
                        raise asyncio.CancelledError
                except asyncio.CancelledError:
                    if adapter is not None:
                        with suppress(Exception):
                            await adapter.close()
                    if self._lease is lease:
                        self.finish()
                    raise
                except Exception as error:
                    kind = _failure_kind(error)
                    if adapter is not None:
                        with suppress(Exception):
                            await adapter.close()
                    if generation != self._generation:
                        raise asyncio.CancelledError from None
                    if kind in ("credential", "quota"):
                        break
                    if kind == "handle" and handle:
                        handle = None
                    elif attempt + 1 < attempts:
                        await asyncio.sleep(0.1 * 2**attempt)
                        if generation != self._generation:
                            raise asyncio.CancelledError from None
                    continue
                self.resumed = handle is not None
                self._ledger.connected(lease, resumed=self.resumed)
                log.info("Gemini Live connected project=%s resumed=%s", lease.alias, self.resumed)
                return adapter

            self._ledger.mark_unhealthy(lease.alias, invalid_key=kind == "credential")
            self._ledger.settle(lease)
            self._lease = None
            self._empty_drops = 0
            handle = None
            log.info("Gemini Live project=%s unavailable reason=%s", lease.alias, kind)
