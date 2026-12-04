"""Async Home Assistant REST client for allowlisted fast tools.

All HTTP round trips are bounded by explicit timeouts and run off the audio loop.
Entity resolution strictly requires ALL supplied constraints (area + target) and a
UNIQUE allowlisted match so ambiguous or cross-room names never actuate the wrong device.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

import httpx

from klh_poko.config import PersonaConfig
from klh_poko.conversation.ledger import CallerRole
from klh_poko.home.tools import is_entity_allowed


class HomeControlExecutor(Protocol):
    async def execute_home_control(
        self,
        args: dict[str, Any],
        *,
        config: PersonaConfig,
        caller_role: CallerRole,
    ) -> dict[str, Any]: ...


@dataclass(frozen=True, slots=True)
class _ServiceMapping:
    service: str
    value_field: str | None = None


@dataclass(frozen=True, slots=True)
class EntityResolution:
    entity_id: str | None
    ambiguous_candidates: tuple[str, ...] = ()


_ACTION_MAP: dict[str, _ServiceMapping] = {
    "turn_on": _ServiceMapping(service="turn_on"),
    "turn_off": _ServiceMapping(service="turn_off"),
    "toggle": _ServiceMapping(service="toggle"),
    "set_brightness": _ServiceMapping(service="turn_on", value_field="brightness_pct"),
    "set_temperature": _ServiceMapping(service="set_temperature", value_field="temperature"),
    "pause": _ServiceMapping(service="media_pause"),
    "play": _ServiceMapping(service="media_play"),
}


def resolve_matching_entity(
    states: list[dict[str, Any]],
    *,
    domain: str,
    area: str | None = None,
    target: str | None = None,
    config: PersonaConfig | None = None,
    caller_role: CallerRole = "owner",
) -> EntityResolution:
    """Resolve a unique HA entity_id in ``domain`` matching ALL supplied constraints.

    - Exact ``domain.slug`` in ``target`` resolves directly (still subject to allowlist).
    - Otherwise, filters to allowlisted entities in ``domain`` (when ``config`` is given),
      requires EVERY supplied constraint (``area`` and ``target``) to match, and returns
      a match ONLY when unambiguous (exactly one candidate).
    """
    domain_prefix = f"{domain}."
    if target and target.startswith(domain_prefix):
        if not area or not area.strip():
            return EntityResolution(entity_id=target)
        # When both an explicit entity_id AND an area constraint are supplied, verify
        # the entity matches the supplied area instead of silently bypassing the room check.
        area_needle = area.strip().lower()
        for item in states:
            eid = str(item.get("entity_id", ""))
            if eid != target:
                continue
            attrs = item.get("attributes") or {}
            friendly = str(attrs.get("friendly_name", "")).lower()
            if area_needle in f"{eid.lower()} {friendly}":
                return EntityResolution(entity_id=target)
            return EntityResolution(entity_id=None)
        return EntityResolution(entity_id=None)

    needles = [n.strip().lower() for n in (area, target) if n and n.strip()]
    matches: list[str] = []

    for item in states:
        eid = str(item.get("entity_id", ""))
        if not eid.startswith(domain_prefix):
            continue
        if config is not None and not is_entity_allowed(
            eid, config=config, caller_role=caller_role
        ):
            continue

        if not needles:
            matches.append(eid)
            continue

        attrs = item.get("attributes") or {}
        friendly = str(attrs.get("friendly_name", "")).lower()
        haystack = f"{eid.lower()} {friendly}"
        if all(needle in haystack for needle in needles):
            matches.append(eid)

    if len(matches) == 1:
        return EntityResolution(entity_id=matches[0])
    if len(matches) > 1:
        return EntityResolution(entity_id=None, ambiguous_candidates=tuple(matches))
    return EntityResolution(entity_id=None)


class HomeAssistantClient:
    """Async REST client for Home Assistant curated fast tools."""

    def __init__(
        self,
        *,
        base_url: str,
        token: str,
        timeout_seconds: float = 5.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }
        self._client = httpx.AsyncClient(
            base_url=self._base_url,
            headers=self._headers,
            timeout=timeout_seconds,
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def execute_home_control(
        self,
        args: dict[str, Any],
        *,
        config: PersonaConfig,
        caller_role: CallerRole,
    ) -> dict[str, Any]:
        domain = str(args.get("domain", "")).strip()
        action = str(args.get("action", "")).strip()
        area = str(args["area"]).strip() if args.get("area") else None
        target = str(args["target"]).strip() if args.get("target") else None
        value = args.get("value")

        mapping = _ACTION_MAP.get(action)
        if mapping is None:
            return {"ok": False, "error": f"Unsupported action: {action}"}

        try:
            if target and target.startswith(f"{domain}.") and not area:
                resolution = EntityResolution(entity_id=target)
            else:
                states_resp = await self._client.get("/api/states")
                states_resp.raise_for_status()
                raw_states = states_resp.json()
                resolution = resolve_matching_entity(
                    raw_states if isinstance(raw_states, list) else [],
                    domain=domain,
                    area=area,
                    target=target,
                    config=config,
                    caller_role=caller_role,
                )
        except httpx.HTTPError as exc:
            return {"ok": False, "error": f"Home Assistant unreachable: {exc}"}

        if resolution.ambiguous_candidates:
            return {
                "ok": False,
                "error": (
                    f"Ambiguous {domain} match for area={area!r} target={target!r}: "
                    f"{list(resolution.ambiguous_candidates)}"
                ),
            }

        entity_id = resolution.entity_id
        if entity_id is None:
            return {
                "ok": False,
                "error": (
                    f"No allowlisted {domain} entity matches all constraints "
                    f"(area={area!r}, target={target!r})"
                ),
            }

        if not is_entity_allowed(entity_id, config=config, caller_role=caller_role):
            return {
                "ok": False,
                "error": f"Entity '{entity_id}' is not allowlisted for role '{caller_role}'",
            }

        service_payload: dict[str, Any] = {"entity_id": entity_id}
        if mapping.value_field is not None and value is not None:
            service_payload[mapping.value_field] = value

        try:
            call_resp = await self._client.post(
                f"/api/services/{domain}/{mapping.service}",
                json=service_payload,
            )
            call_resp.raise_for_status()
        except httpx.HTTPError as exc:
            return {"ok": False, "error": f"Home Assistant service call failed: {exc}"}

        return {
            "ok": True,
            "entity_id": entity_id,
            "service": f"{domain}.{mapping.service}",
        }


class UnconfiguredHomeExecutor:
    """Fallback executor when HA_URL / HA_TOKEN are not configured."""

    async def execute_home_control(
        self,
        args: dict[str, Any],
        *,
        config: PersonaConfig,
        caller_role: CallerRole,
    ) -> dict[str, Any]:
        return {
            "ok": False,
            "error": "Home Assistant is not configured (set HA_URL and HA_TOKEN)",
        }
