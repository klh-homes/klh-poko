"""L1 Unit tests for Home Assistant native Assist /api/mcp Streamable HTTP client."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
from google.genai import types

from klh_poko.config import load_persona
from klh_poko.home.ha_assist_mcp import (
    HomeAssistantAssistMcpClient,
    canonical_assist_tool_name,
    guard_assist_mcp_args_for_role,
    sanitize_mcp_schema_for_live,
)
from klh_poko.live.base import LiveSessionConfig, ToolDeclaration
from klh_poko.live.gemini import build_gemini_live_connect_config

REPO_PERSONA = Path(__file__).resolve().parents[2] / "persona"

# Mirrors HA Core 2026.11.2 namespaced MCP tool declarations (homeassistant__ / intent__)
# plus non-Assist/reserved tools that must be rejected.
UPSTREAM_HA_2026_MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "homeassistant__GetLiveContext",
        "description": "Provides real-time state of exposed entities.",
        "inputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "intent__HassTurnOn",
        "description": "Turns on/opens/presses a device or entity.",
        "inputSchema": {
            "$defs": {
                "TargetFilter": {
                    "type": "object",
                    "properties": {"floor": {"type": "string"}},
                }
            },
            "type": "object",
            "properties": {
                "name": {"anyOf": [{"type": "string"}, {"type": "null"}], "description": "Name"},
                "area": {"type": "string", "description": "Area name"},
                "domain": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Domains to match",
                },
                "extra": {
                    "anyOf": [{"$ref": "#/$defs/TargetFilter"}, {"type": "null"}],
                    "description": "Optional filter",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "intent__HassLightSet",
        "description": "Sets the brightness or color of a light.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "area": {"type": "string"},
                "brightness": {"type": "integer", "minimum": 0, "maximum": 100},
            },
        },
    },
    {
        "name": "intent__HassSetPosition",
        "description": "Sets the position of a cover or valve.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "area": {"type": "string"},
                "domain": {"type": "array", "items": {"type": "string"}},
                "position": {"type": "integer", "minimum": 0, "maximum": 100},
            },
        },
    },
    {
        "name": "intent__HassListAddItem",
        "description": "Adds an item to a shopping/todo list.",
        "inputSchema": {
            "type": "object",
            "properties": {"item": {"type": "string"}, "name": {"type": "string"}},
            "required": ["item", "name"],
        },
    },
    {
        # Non-Assist admin/custom namespace must NEVER leak onto the Live voice surface.
        "name": "admin__RestartCore",
        "description": "Admin-only unrelated API tool",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        # Must never shadow Poko's reserved slow-brain orchestration tool name.
        "name": "delegate_task",
        "description": "Shadow attempt",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def _make_mock_ha_assist_mcp(
    calls: list[dict[str, Any]],
    *,
    method_counts: dict[str, int] | None = None,
    use_multiline_sse: bool = False,
    expire_once_after_init: bool = False,
    return_400_on_call: bool = False,
    return_notification_only_sse: bool = False,
    fail_initialized_notification: bool = False,
    auth_error_status: int | None = None,
) -> HomeAssistantAssistMcpClient:
    state = {"session_id": "sid-1", "expired_once": False}
    counts = method_counts if method_counts is not None else {}

    def _encode_response(payload: dict[str, Any], *, sid: str | None = None) -> httpx.Response:
        headers = {"Mcp-Session-Id": sid} if sid else {}
        if use_multiline_sse:
            pretty = json.dumps(payload, indent=2)
            # Include a server notification before the real multi-line data response.
            notif = json.dumps({"jsonrpc": "2.0", "method": "notifications/progress", "params": {}})
            data_block = "\n".join(f"data: {line}" for line in pretty.splitlines())
            body = f"event: message\ndata: {notif}\n\nevent: message\n{data_block}\n\n"
            return httpx.Response(
                200,
                text=body,
                headers={"Content-Type": "text/event-stream", **headers},
            )
        return httpx.Response(200, json=payload, headers=headers)

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/mcp/assist"
        assert request.headers.get("authorization") == "Bearer ha-secret"
        if auth_error_status is not None:
            return httpx.Response(auth_error_status, text="Unauthorized")

        req = json.loads(request.content.decode("utf-8"))
        method = str(req.get("method", ""))
        counts[method] = counts.get(method, 0) + 1
        req_id = req.get("id")

        if method == "initialize":
            return _encode_response(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "Home Assistant", "version": "2026.11.2"},
                    },
                },
                sid=state["session_id"],
            )

        if method == "notifications/initialized":
            if fail_initialized_notification:
                return httpx.Response(500, text="init notify failed")
            return httpx.Response(202)

        if expire_once_after_init and not state["expired_once"] and method == "tools/call":
            state["expired_once"] = True
            state["session_id"] = "sid-2"
            return httpx.Response(404, json={"error": "Session expired"})

        if method == "tools/list":
            return _encode_response(
                {"jsonrpc": "2.0", "id": req_id, "result": {"tools": UPSTREAM_HA_2026_MCP_TOOLS}}
            )

        if method == "tools/call":
            params = req.get("params", {})
            calls.append(params)
            if return_400_on_call:
                return httpx.Response(400, json={"error": "Bad arguments"})
            if return_notification_only_sse:
                notif = json.dumps({"jsonrpc": "2.0", "method": "notifications/log", "params": {}})
                return httpx.Response(
                    200,
                    text=f"event: message\ndata: {notif}\n\n",
                    headers={"Content-Type": "text/event-stream"},
                )
            tool_name = params.get("name")
            if tool_name == "homeassistant__GetLiveContext":
                return _encode_response(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [
                                {
                                    "type": "text",
                                    "text": json.dumps(
                                        {"live_context": "Living Room: light.living_main is on"}
                                    ),
                                }
                            ],
                            "isError": False,
                        },
                    }
                )
            return _encode_response(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": f"Executed {tool_name}"}],
                        "isError": False,
                    },
                }
            )

        return httpx.Response(404)

    return HomeAssistantAssistMcpClient(
        base_url="http://ha.local:8123",
        token="ha-secret",
        transport=httpx.MockTransport(handler),
    )


def test_canonical_name_and_recursive_nullable_ref_schema_sanitization() -> None:
    assert canonical_assist_tool_name("homeassistant__GetLiveContext") == "GetLiveContext"
    assert canonical_assist_tool_name("intent__HassTurnOn") == "HassTurnOn"
    assert canonical_assist_tool_name("HassLightSet") == "HassLightSet"
    assert canonical_assist_tool_name("admin__RestartCore") is None
    assert canonical_assist_tool_name("delegate_task") is None

    # P2 #9: Nullable anyOf referencing a $defs object MUST retain its object properties.
    sanitized = sanitize_mcp_schema_for_live(UPSTREAM_HA_2026_MCP_TOOLS[1]["inputSchema"])
    assert "$schema" not in sanitized
    assert "additionalProperties" not in sanitized
    assert sanitized["properties"]["extra"] == {
        "type": "object",
        "description": "Optional filter",
        "properties": {"floor": {"type": "string"}},
        "nullable": True,
    }

    # Ensure google-genai LiveConnectConfig accepts all sanitized upstream HA 2026 tool schemas.
    decls = [
        ToolDeclaration(
            name=t["name"],
            description=t["description"],
            parameters=sanitize_mcp_schema_for_live(t["inputSchema"]),
        )
        for t in UPSTREAM_HA_2026_MCP_TOOLS[:5]
    ]
    cfg_dict = build_gemini_live_connect_config(
        LiveSessionConfig(
            model="gemini-4-live",
            voice="Aoede",
            system_instruction="Poko",
            tools=decls,
        )
    )
    validated = types.LiveConnectConfig.model_validate(cfg_dict)
    assert validated.tools is not None
    first_tool = validated.tools[0]
    assert isinstance(first_tool, types.Tool)
    assert len(first_tool.function_declarations or []) == 5


async def test_ha_assist_mcp_upstream_names_role_guards_and_multiline_sse() -> None:
    """Covers P1 #1 (namespaced HA 2026 names), P1 #3 (namespace filter), P2 #6 (multi-line SSE)."""
    persona = load_persona(REPO_PERSONA, env={})
    calls: list[dict[str, Any]] = []
    client = _make_mock_ha_assist_mcp(calls, use_multiline_sse=True, expire_once_after_init=True)
    try:
        owner_tools = await client.list_tools(config=persona.config, caller_role="owner")
        owner_names = {t.name for t in owner_tools}
        # Reserved delegate_task AND non-Assist admin__RestartCore MUST be filtered out!
        assert owner_names == {
            "homeassistant__GetLiveContext",
            "intent__HassTurnOn",
            "intent__HassLightSet",
            "intent__HassSetPosition",
            "intent__HassListAddItem",
        }

        guest_tools = await client.list_tools(config=persona.config, caller_role="guest")
        guest_names = {t.name for t in guest_tools}
        # Guest sees upstream namespaced GetLiveContext, HassTurnOn, HassLightSet (NOT list/cover).
        assert guest_names == {
            "homeassistant__GetLiveContext",
            "intent__HassTurnOn",
            "intent__HassLightSet",
        }

        # First call hits 404 stale session -> auto re-initializes and succeeds over multi-line SSE.
        ctx_res = await client.call_tool(
            "homeassistant__GetLiveContext",
            {},
            config=persona.config,
            caller_role="guest",
        )
        assert ctx_res["ok"] is True
        assert ctx_res["result"] == {"live_context": "Living Room: light.living_main is on"}

        # Guest calling intent__HassTurnOn preserves exact upstream name & constrains domain!
        guest_on = await client.call_tool(
            "intent__HassTurnOn",
            {"area": "客廳"},
            config=persona.config,
            caller_role="guest",
        )
        assert guest_on["ok"] is True
        assert calls[-1]["name"] == "intent__HassTurnOn"
        assert (
            calls[-1]["arguments"]["domain"] == persona.config.permissions.guest_allowlisted_domains
        )

        # Guest attempting switch domain or list tool -> blocked before hitting HA!
        prev_len = len(calls)
        denied_switch = await client.call_tool(
            "intent__HassTurnOn",
            {"name": "咖啡機", "domain": ["switch"]},
            config=persona.config,
            caller_role="guest",
        )
        assert denied_switch["ok"] is False
        assert "not allowlisted" in denied_switch["error"]

        denied_list = await client.call_tool(
            "intent__HassListAddItem",
            {"item": "milk", "name": "shopping"},
            config=persona.config,
            caller_role="guest",
        )
        assert denied_list["ok"] is False
        assert "not permitted" in denied_list["error"]
        assert len(calls) == prev_len
    finally:
        await client.aclose()


def test_p1_entity_allowlist_and_hass_set_position_valve_guard() -> None:
    """Covers P1 #2 (allowlisted_entities refused in Assist mode) and P1 #4 (HassSetPosition)."""
    persona = load_persona(REPO_PERSONA, env={})

    # P1 #4: Enabling cover for Guest MUST NOT admit valves on intent__HassSetPosition!
    persona.config.permissions.guest_allowlisted_domains = ["light", "cover"]
    safe_cover, err_cover = guard_assist_mcp_args_for_role(
        "intent__HassSetPosition",
        {"area": "客廳", "position": 50},
        config=persona.config,
        caller_role="guest",
    )
    assert err_cover is None
    assert safe_cover is not None
    assert safe_cover["domain"] == ["cover"]

    denied_valve, err_valve = guard_assist_mcp_args_for_role(
        "intent__HassSetPosition",
        {"name": "Water Main", "domain": "valve", "position": 0},
        config=persona.config,
        caller_role="guest",
    )
    assert denied_valve is None
    assert err_valve is not None and "valve" in err_valve

    # P1 #2: Non-empty allowlisted_entities refuses mutating Assist calls instead of bypassing!
    persona.config.home.allowlisted_entities = ["light.living_room_main_light"]
    denied_ent, err_ent = guard_assist_mcp_args_for_role(
        "intent__HassTurnOn",
        {"area": "客廳"},
        config=persona.config,
        caller_role="owner",
    )
    assert denied_ent is None
    assert err_ent is not None and "allowlisted_entities" in err_ent

    # Read-only GetLiveContext still works.
    ok_ctx, err_ctx = guard_assist_mcp_args_for_role(
        "homeassistant__GetLiveContext",
        {},
        config=persona.config,
        caller_role="owner",
    )
    assert err_ctx is None and ok_ctx == {}


async def test_concurrent_cold_init_no_400_retry_notification_only_sse_and_discovery_error() -> (
    None
):
    """Covers P1 #3 (discovery error), P2 #6 (notification-only SSE), P2 #7 (init lock & no 400)."""
    persona = load_persona(REPO_PERSONA, env={})

    # P2 #7: Concurrent cold discoveries initialize & list tools strictly once.
    counts: dict[str, int] = {}
    calls: list[dict[str, Any]] = []
    client = _make_mock_ha_assist_mcp(calls, method_counts=counts)
    try:
        r1, r2 = await asyncio.gather(
            client.list_tools(config=persona.config, caller_role="owner"),
            client.list_tools(config=persona.config, caller_role="guest"),
        )
        assert len(r1) == 5
        assert len(r2) == 3
        assert counts["initialize"] == 1
        assert counts["notifications/initialized"] == 1
        assert counts["tools/list"] == 1
    finally:
        await client.aclose()

    # P2 #7: Failed notifications/initialized MUST NOT mark client initialized.
    fail_notif_counts: dict[str, int] = {}
    fail_notif_client = _make_mock_ha_assist_mcp(
        [], method_counts=fail_notif_counts, fail_initialized_notification=True
    )
    try:
        tools = await fail_notif_client.list_tools(config=persona.config, caller_role="owner")
        assert tools == []
        assert fail_notif_client.last_discovery_error is not None
        assert fail_notif_client._initialized is False
    finally:
        await fail_notif_client.aclose()

    # P2 #7: HTTP 400 validation error MUST NOT retry mutating tool calls!
    bad_calls: list[dict[str, Any]] = []
    bad_client = _make_mock_ha_assist_mcp(bad_calls, return_400_on_call=True)
    try:
        res = await bad_client.call_tool(
            "intent__HassTurnOn",
            {"area": "客廳"},
            config=persona.config,
            caller_role="owner",
        )
        assert res["ok"] is False
        assert len(bad_calls) == 1
    finally:
        await bad_client.aclose()

    # P2 #6: Notification-only SSE stream MUST fail instead of reporting ok=True with {}.
    notif_client = _make_mock_ha_assist_mcp([], return_notification_only_sse=True)
    try:
        res = await notif_client.call_tool(
            "intent__HassTurnOn",
            {"area": "客廳"},
            config=persona.config,
            caller_role="owner",
        )
        assert res["ok"] is False
        assert "No matching JSON-RPC response" in res["error"]
    finally:
        await notif_client.aclose()

    # P1 #3: Auth failure surfaces in last_discovery_error.
    auth_client = _make_mock_ha_assist_mcp([], auth_error_status=401)
    try:
        tools = await auth_client.list_tools(config=persona.config, caller_role="owner")
        assert tools == []
        assert auth_client.last_discovery_error is not None
        assert "401" in auth_client.last_discovery_error
    finally:
        await auth_client.aclose()
