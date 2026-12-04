"""Async Home Assistant REST client for allowlisted fast tools.

All HTTP round trips are bounded by explicit timeouts and run off the audio loop.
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
) -> str | None:
    """Resolve an HA entity_id in ``domain`` matching ``target`` and/or ``area``."""
    if target and target.startswith(f"{domain}."):
        return target

    domain_prefix = f"{domain}."
    candidates = [s for s in states if str(s.get("entity_id", "")).startswith(domain_prefix)]
    if not candidates:
        return None

    needles = [n.strip().lower() for n in (target, area) if n and n.strip()]
    if not needles:
        return str(candidates[0]["entity_id"]) if len(candidates) == 1 else None

    best_entity: str | None = None
    best_score = 0
    for item in candidates:
        eid = str(item.get("entity_id", ""))
        attrs = item.get("attributes") or {}
        friendly = str(attrs.get("friendly_name", "")).lower()
        haystack = f"{eid.lower()} {friendly}"
        score = sum(1 for n in needles if n in haystack)
        if score > best_score:
            best_score = score
            best_entity = eid

    return best_entity if best_score > 0 else None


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

    # --- Curated allowlisted home_control tool ---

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
            if target and target.startswith(f"{domain}."):
                entity_id: str | None = target
            else:
                states_resp = await self._client.get("/api/states")
                states_resp.raise_for_status()
                raw_states = states_resp.json()
                entity_id = resolve_matching_entity(
                    raw_states if isinstance(raw_states, list) else [],
                    domain=domain,
                    area=area,
                    target=target,
                )
        except httpx.HTTPError as exc:
            return {"ok": False, "error": f"Home Assistant unreachable: {exc}"}

        if entity_id is None:
            return {
                "ok": False,
                "error": f"Could not resolve a matching {domain} entity for area={area!r} "
                f"target={target!r}",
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
