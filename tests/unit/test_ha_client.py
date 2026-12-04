"""L1 Unit tests for async HomeAssistantClient (allowlisted fast tools & Sonos backend)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx

from klh_poko.config import load_persona
from klh_poko.home.ha_client import HomeAssistantClient, resolve_matching_entity

REPO_PERSONA = Path(__file__).resolve().parents[2] / "persona"


def _make_mock_ha(
    states: list[dict[str, Any]],
    calls: list[tuple[str, dict[str, Any]]],
) -> HomeAssistantClient:
    by_id = {s["entity_id"]: s for s in states}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/api/states":
            return httpx.Response(200, json=states)
        if request.method == "GET" and request.url.path.startswith("/api/states/"):
            eid = request.url.path.removeprefix("/api/states/")
            if eid in by_id:
                return httpx.Response(200, json=by_id[eid])
            return httpx.Response(404, json={"message": "Not found"})
        if request.method == "POST" and request.url.path.startswith("/api/services/"):
            svc = request.url.path.removeprefix("/api/services/")
            body = json.loads(request.content.decode("utf-8"))
            calls.append((svc, body))
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    return HomeAssistantClient(
        base_url="http://ha.local:8123",
        token="ha-secret",
        transport=httpx.MockTransport(handler),
    )


def test_resolve_matching_entity_by_area_and_target() -> None:
    states = [
        {"entity_id": "light.living_room_main", "attributes": {"friendly_name": "客廳主燈"}},
        {"entity_id": "light.bedroom_lamp", "attributes": {"friendly_name": "臥室檯燈"}},
    ]
    assert resolve_matching_entity(states, domain="light", area="客廳") == "light.living_room_main"
    assert (
        resolve_matching_entity(states, domain="light", target="light.bedroom_lamp")
        == "light.bedroom_lamp"
    )
    assert resolve_matching_entity(states, domain="light", area="陽台") is None


async def test_home_assistant_client_executes_allowlisted_and_blocks_disallowed() -> None:
    persona = load_persona(REPO_PERSONA, env={})
    calls: list[tuple[str, dict[str, Any]]] = []
    client = _make_mock_ha(
        states=[
            {"entity_id": "light.living_room", "attributes": {"friendly_name": "客廳燈"}},
            {"entity_id": "switch.coffee", "attributes": {"friendly_name": "咖啡機"}},
            {
                "entity_id": "media_player.sonos_living",
                "state": "playing",
                "attributes": {
                    "volume_level": 0.45,
                    "group_members": ["media_player.sonos_living"],
                },
            },
        ],
        calls=calls,
    )
    try:
        ok = await client.execute_home_control(
            {"domain": "light", "action": "set_brightness", "area": "客廳", "value": 60},
            config=persona.config,
            caller_role="guest",
        )
        assert ok == {
            "ok": True,
            "entity_id": "light.living_room",
            "service": "light.turn_on",
        }
        assert calls[-1] == (
            "light/turn_on",
            {"entity_id": "light.living_room", "brightness_pct": 60},
        )

        # Guest cannot toggle switch domain.
        denied = await client.execute_home_control(
            {"domain": "switch", "action": "turn_off", "target": "switch.coffee"},
            config=persona.config,
            caller_role="guest",
        )
        assert denied["ok"] is False
        assert "not allowlisted" in denied["error"]
    finally:
        await client.aclose()
