"""L1 Unit tests for async HomeAssistantClient (strict resolution, allowlist, clean import)."""

from __future__ import annotations

import json
import subprocess
import sys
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


def test_ha_client_imports_independently_without_circular_import() -> None:
    proc = subprocess.run(
        [sys.executable, "-c", "import klh_poko.home.ha_client"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_resolve_matching_entity_requires_all_constraints_and_unique_match() -> None:
    states = [
        {"entity_id": "light.bedroom_desk", "attributes": {"friendly_name": "臥室書桌燈"}},
        {"entity_id": "light.kitchen_ceiling", "attributes": {"friendly_name": "廚房吸頂燈"}},
        {"entity_id": "light.living_main", "attributes": {"friendly_name": "客廳主燈"}},
        {"entity_id": "light.living_strip", "attributes": {"friendly_name": "客廳燈條"}},
    ]

    # Exact unique match on both constraints
    res_ok = resolve_matching_entity(states, domain="light", area="廚房", target="吸頂")
    assert res_ok.entity_id == "light.kitchen_ceiling"
    assert res_ok.ambiguous_candidates == ()

    # Cross-room mismatch: kitchen desk light MUST NOT match bedroom desk light!
    res_wrong_room = resolve_matching_entity(states, domain="light", area="廚房", target="書桌")
    assert res_wrong_room.entity_id is None
    assert res_wrong_room.ambiguous_candidates == ()

    # Ambiguous living room lights MUST NOT arbitrarily pick first state!
    res_ambig = resolve_matching_entity(states, domain="light", area="客廳")
    assert res_ambig.entity_id is None
    assert set(res_ambig.ambiguous_candidates) == {"light.living_main", "light.living_strip"}

    # Exact entity_id resolves directly when no conflicting area is supplied
    res_exact = resolve_matching_entity(states, domain="light", target="light.bedroom_desk")
    assert res_exact.entity_id == "light.bedroom_desk"

    # Exact entity_id with conflicting area MUST NOT bypass the room constraint
    res_conflict = resolve_matching_entity(
        states, domain="light", area="廚房", target="light.bedroom_desk"
    )
    assert res_conflict.entity_id is None


async def test_home_assistant_client_executes_allowlisted_and_blocks_wrong_room_or_ambiguous() -> (
    None
):
    persona = load_persona(REPO_PERSONA, env={})
    calls: list[tuple[str, dict[str, Any]]] = []
    client = _make_mock_ha(
        states=[
            {"entity_id": "light.living_room", "attributes": {"friendly_name": "客廳燈"}},
            {"entity_id": "light.bedroom_desk", "attributes": {"friendly_name": "臥室書桌燈"}},
            {"entity_id": "light.kitchen_ceiling", "attributes": {"friendly_name": "廚房吸頂燈"}},
            {"entity_id": "switch.coffee", "attributes": {"friendly_name": "咖啡機"}},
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

        # Kitchen desk light does not exist -> must fail with ZERO new HA calls.
        prev_calls = len(calls)
        wrong_room = await client.execute_home_control(
            {"domain": "light", "action": "turn_off", "area": "廚房", "target": "書桌"},
            config=persona.config,
            caller_role="owner",
        )
        assert wrong_room["ok"] is False
        assert len(calls) == prev_calls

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
