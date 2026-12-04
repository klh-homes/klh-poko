"""Async Home Assistant REST client for allowlisted fast tools.

All HTTP round trips are bounded by explicit timeouts and run off the audio loop.
When an ``area`` constraint is supplied, real Home Assistant area membership is
verified via ``/api/template`` (``areas()`` / ``area_name()`` / ``area_entities()``)
so similarly named rooms (e.g. ``Bedroom`` vs ``Guest Bedroom``) never collide.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Protocol

import httpx

from klh_poko.config import PersonaConfig
from klh_poko.conversation.ledger import CallerRole
from klh_poko.home.tools import is_entity_allowed

_AREA_MAP_TEMPLATE = (
    "{% set ns = namespace(items=[]) %}"
    "{% for a in areas() %}"
    "{% set ns.items = ns.items + ["
    "{'id': a, 'name': area_name(a), 'entities': area_entities(a) | list}] %}"
    "{% endfor %}"
    "{{ ns.items | tojson }}"
)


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
    area_unverified: bool = False


_ACTION_MAP: dict[str, _ServiceMapping] = {
    "turn_on": _ServiceMapping(service="turn_on"),
    "turn_off": _ServiceMapping(service="turn_off"),
    "toggle": _ServiceMapping(service="toggle"),
    "set_brightness": _ServiceMapping(service="turn_on", value_field="brightness_pct"),
    "set_temperature": _ServiceMapping(service="set_temperature", value_field="temperature"),
    "pause": _ServiceMapping(service="media_pause"),
    "play": _ServiceMapping(service="media_play"),
}


def resolve_area_entities(
    area_registry: dict[str, list[str]] | list[dict[str, Any]],
    area: str,
) -> set[str] | None:
    """Resolve exact HA area membership (case-insensitive) by area name or area id."""
    needle = area.strip().lower()
    if not needle:
        return None
    if isinstance(area_registry, dict):
        for area_name, entities in area_registry.items():
            if area_name.strip().lower() == needle:
                return {str(e) for e in entities}
        return None
    for entry in area_registry:
        area_id = str(entry.get("id", "")).strip().lower()
        area_name = str(entry.get("name", "")).strip().lower()
        if needle in (area_id, area_name):
            raw_entities = entry.get("entities")
            if isinstance(raw_entities, list):
                return {str(e) for e in raw_entities}
            return set()
    return None


def resolve_matching_entity(
    states: list[dict[str, Any]],
    *,
    domain: str,
    area: str | None = None,
    target: str | None = None,
    area_entities: set[str] | None = None,
    config: PersonaConfig | None = None,
    caller_role: CallerRole = "owner",
) -> EntityResolution:
    """Resolve a unique allowlisted HA entity_id in ``domain`` honoring strict area membership.

    - If ``area`` is supplied, ``area_entities`` MUST be provided (from HA area registry);
      otherwise resolution declines with ``area_unverified=True`` rather than substring-guessing.
    - Exact ``domain.slug`` in ``target`` resolves directly when no area is supplied, or
      only if it belongs to ``area_entities`` when an area is supplied.
    - When ``target`` is a descriptive name, requires a UNIQUE allowlisted match within
      the area (if supplied) and domain.
    """
    domain_prefix = f"{domain}."
    has_area = bool(area and area.strip())
    if has_area and area_entities is None:
        return EntityResolution(entity_id=None, area_unverified=True)

    if target and target.startswith(domain_prefix):
        if has_area and area_entities is not None and target not in area_entities:
            return EntityResolution(entity_id=None)
        return EntityResolution(entity_id=target)

    target_needle = target.strip().lower() if target and target.strip() else None
    matches: list[str] = []

    for item in states:
        eid = str(item.get("entity_id", ""))
        if not eid.startswith(domain_prefix):
            continue
        if has_area and area_entities is not None and eid not in area_entities:
            continue
        if config is not None and not is_entity_allowed(
            eid, config=config, caller_role=caller_role
        ):
            continue

        if target_needle is None:
            matches.append(eid)
            continue

        attrs = item.get("attributes") or {}
        friendly = str(attrs.get("friendly_name", "")).lower()
        haystack = f"{eid.lower()} {friendly}"
        if target_needle in haystack:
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

    async def _fetch_area_entities(self, area: str) -> set[str] | None:
        resp = await self._client.post(
            "/api/template",
            json={"template": _AREA_MAP_TEMPLATE},
        )
        if resp.status_code != 200:
            return None
        try:
            parsed = json.loads(resp.text)
        except json.JSONDecodeError:
            return None
        if isinstance(parsed, dict):
            area_map = {
                str(k): [str(eid) for eid in v] for k, v in parsed.items() if isinstance(v, list)
            }
            return resolve_area_entities(area_map, area)
        if isinstance(parsed, list):
            entries = [e for e in parsed if isinstance(e, dict)]
            return resolve_area_entities(entries, area)
        return None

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
            area_entities: set[str] | None = None
            if area:
                area_entities = await self._fetch_area_entities(area)
                if area_entities is None:
                    return {
                        "ok": False,
                        "error": f"Could not verify Home Assistant area membership for {area!r}",
                    }

            if target and target.startswith(f"{domain}.") and not area:
                resolution = EntityResolution(entity_id=target)
            elif target and target.startswith(f"{domain}.") and area_entities is not None:
                resolution = resolve_matching_entity(
                    [],
                    domain=domain,
                    area=area,
                    target=target,
                    area_entities=area_entities,
                    config=config,
                    caller_role=caller_role,
                )
            else:
                states_resp = await self._client.get("/api/states")
                states_resp.raise_for_status()
                raw_states = states_resp.json()
                resolution = resolve_matching_entity(
                    raw_states if isinstance(raw_states, list) else [],
                    domain=domain,
                    area=area,
                    target=target,
                    area_entities=area_entities,
                    config=config,
                    caller_role=caller_role,
                )
        except httpx.HTTPError as exc:
            return {"ok": False, "error": f"Home Assistant unreachable: {exc}"}

        if resolution.area_unverified:
            return {
                "ok": False,
                "error": f"Could not verify Home Assistant area membership for {area!r}",
            }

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
