"""Async Streamable HTTP MCP client for Home Assistant's native Assist ``/api/mcp`` server.

Exposes Home Assistant's built-in Assist tools (both HA 2026+ namespaced names such as
``homeassistant__GetLiveContext`` / ``intent__HassTurnOn`` and bare Assist names) directly
to Poko's fast Live voice model, while preserving Poko's Owner/Guest role guardrails.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable
from typing import Any, Protocol

import httpx

from klh_poko import __version__
from klh_poko.config import PersonaConfig
from klh_poko.conversation.ledger import CallerRole
from klh_poko.live.base import ToolDeclaration

MCP_PROTOCOL_VERSION = "2025-03-26"

# Reserved Poko orchestration tool names that an upstream MCP server must never shadow.
RESERVED_LIVE_TOOL_NAMES = frozenset(
    {
        "consult_brain",
        "delegate_task",
        "dismiss_pending_reports",
        "cancel_task",
        "check_task_status",
        "home_control",
        "room_timer",
        "sleep_conversation",
    }
)

# Read-only HA Assist MCP canonical tools safe for both Owner and Guest callers.
GUEST_READONLY_ASSIST_TOOLS = frozenset(
    {
        "GetLiveContext",
        "GetDateTime",
        "HassGetState",
        "HassGetCurrentDate",
        "HassGetCurrentTime",
        "HassTimerStatus",
        "HassClimateGetTemperature",
    }
)

# Trusted HA 2026+ Assist API integration namespaces and their exact allowed tool names.
# Mirrors Home Assistant Core's ``LLM_API_ASSIST`` registrations across domain ``llm.py`` modules,
# explicitly excluding admin/Home-Assistant-API tools (e.g. ``homeassistant__call_action``,
# ``homeassistant__render_template``, ``config__*``, ``hassio__*``, ``system_log__*``).
TRUSTED_ASSIST_NAMESPACED_TOOLS: dict[str, frozenset[str]] = {
    "homeassistant": frozenset({"GetLiveContext"}),
    "llm": frozenset({"GetDateTime"}),
    "light": frozenset({"HassLightSet"}),
    "climate": frozenset(
        {
            "HassClimateSetTemperature",
            "HassClimateGetTemperature",
            "HassClimateSetFanMode",
            "HassClimateSetMode",
        }
    ),
    "fan": frozenset({"HassFanSetSpeed"}),
    "humidifier": frozenset({"HassHumidifierSetpoint", "HassHumidifierMode"}),
    "media_player": frozenset(
        {
            "HassMediaNext",
            "HassMediaPause",
            "HassMediaPlayerMute",
            "HassMediaPlayerUnmute",
            "HassMediaPrevious",
            "HassMediaUnpause",
            "HassSetVolume",
            "HassSetVolumeRelative",
            "HassMediaSearchAndPlay",
            "search_media",
            "play_media",
        }
    ),
    "cover": frozenset({"HassOpenCover", "HassCloseCover", "HassSetPosition", "HassStopMoving"}),
    "vacuum": frozenset({"HassVacuumStart", "HassVacuumReturnToBase", "HassVacuumCleanArea"}),
    "lawn_mower": frozenset({"HassLawnMowerStartMowing", "HassLawnMowerDock"}),
    "assist_satellite": frozenset({"HassBroadcast"}),
    "calendar": frozenset({"get_events"}),
    "todo": frozenset(
        {
            "get_items",
            "HassListAddItem",
            "HassListCompleteItem",
            "HassListRemoveItem",
        }
    ),
}

# Owner-only dynamic Assist namespaces (user-exposed HA scripts and intent_scripts).
OWNER_ONLY_DYNAMIC_ASSIST_NAMESPACES = frozenset({"script", "intent_script"})

# Single-domain HA Assist MCP canonical tools allowed for Guests when that domain is allowlisted.
ASSIST_TOOL_IMPLIED_DOMAIN: dict[str, str] = {
    "HassLightSet": "light",
    "HassClimateSetTemperature": "climate",
    "HassClimateSetMode": "climate",
    "HassClimateSetFanMode": "climate",
    "HassMediaPause": "media_player",
    "HassMediaUnpause": "media_player",
    "HassMediaNext": "media_player",
    "HassMediaPrevious": "media_player",
    "HassMediaPlayerMute": "media_player",
    "HassMediaPlayerUnmute": "media_player",
    "HassSetVolume": "media_player",
    "HassSetVolumeRelative": "media_player",
    "HassMediaSearchAndPlay": "media_player",
    "media_player__search_media": "media_player",
    "media_player__play_media": "media_player",
    "HassOpenCover": "cover",
    "HassCloseCover": "cover",
    "HassFanSetSpeed": "fan",
    "HassHumidifierSetpoint": "humidifier",
    "HassHumidifierMode": "humidifier",
    "HassVacuumStart": "vacuum",
    "HassVacuumReturnToBase": "vacuum",
    "HassVacuumCleanArea": "vacuum",
    "HassLawnMowerStartMowing": "lawn_mower",
    "HassLawnMowerDock": "lawn_mower",
}

# Multi-domain Assist canonical tools whose ``domain`` argument must be constrained for Guests.
# ``None`` means any guest-allowlisted domain; a frozenset intersects with guest domains.
MULTI_DOMAIN_ASSIST_TOOL_DOMAINS: dict[str, frozenset[str] | None] = {
    "HassTurnOn": None,
    "HassTurnOff": None,
    "HassToggle": None,
    "HassSetPosition": frozenset({"cover", "valve"}),
    "HassStopMoving": frozenset({"cover", "valve"}),
}

_ALLOWED_SCHEMA_TYPES = frozenset({"object", "string", "number", "integer", "boolean", "array"})


class HomeAssistMcpExecutor(Protocol):
    """Protocol for fast-brain HA native Assist MCP tool discovery and execution."""

    @property
    def last_discovery_error(self) -> str | None: ...

    async def list_tools(
        self,
        *,
        config: PersonaConfig,
        caller_role: CallerRole,
        force_refresh: bool = False,
    ) -> list[ToolDeclaration]: ...

    async def call_tool(
        self,
        name: str,
        args: dict[str, Any],
        *,
        config: PersonaConfig,
        caller_role: CallerRole,
    ) -> dict[str, Any]: ...


def canonical_assist_tool_name(name: str) -> str | None:
    """Map trusted HA native Assist MCP tool names to their canonical Assist name.

    Supports HA 2026+ namespaced names across Assist integration modules
    (``homeassistant__GetLiveContext``, ``llm__GetDateTime``, ``intent__HassTurnOn``,
    ``light__HassLightSet``, ``media_player__HassMediaPause``, ``climate__*``, etc.)
    as well as bare Assist names (``GetLiveContext``, ``HassTurnOn``).
    Rejects reserved Poko names and unknown/admin namespaces so non-Assist tools
    (such as ``homeassistant__call_action`` or ``config__*``) are never exposed on Live.
    """
    cleaned = name.strip()
    if not cleaned or cleaned in RESERVED_LIVE_TOOL_NAMES:
        return None

    if "__" in cleaned:
        namespace, _, local = cleaned.partition("__")
        if not namespace or not local or "__" in local:
            return None
        if namespace == "intent" and local.startswith("Hass"):
            return local
        allowed_locals = TRUSTED_ASSIST_NAMESPACED_TOOLS.get(namespace)
        if allowed_locals is not None and local in allowed_locals:
            if local in ("GetLiveContext", "GetDateTime") or local.startswith("Hass"):
                return local
            return cleaned
        if namespace in OWNER_ONLY_DYNAMIC_ASSIST_NAMESPACES:
            return cleaned
        return None

    if cleaned in ("GetLiveContext", "GetDateTime") or cleaned.startswith("Hass"):
        return cleaned
    return None


def sanitize_mcp_schema_for_live(
    raw_schema: dict[str, Any] | None,
    *,
    defs: dict[str, Any] | None = None,
    depth: int = 0,
) -> dict[str, Any]:
    """Convert an MCP JSON Schema object into a Gemini/OpenAI Live-compatible Schema dict."""
    if not isinstance(raw_schema, dict) or depth > 8:
        return {"type": "object", "properties": {}}

    effective_defs = defs
    if effective_defs is None:
        raw_defs = raw_schema.get("$defs") or raw_schema.get("definitions")
        effective_defs = raw_defs if isinstance(raw_defs, dict) else {}

    schema = raw_schema
    ref = schema.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/"):
        ref_key = ref.rsplit("/", 1)[-1]
        resolved = effective_defs.get(ref_key)
        if isinstance(resolved, dict):
            merged = dict(resolved)
            if "description" in schema and "description" not in merged:
                merged["description"] = schema["description"]
            schema = merged

    for union_key in ("anyOf", "oneOf"):
        variants = schema.get(union_key)
        if isinstance(variants, list):
            nullable = False
            non_null: list[dict[str, Any]] = []
            for item in variants:
                if isinstance(item, dict) and item.get("type") == "null":
                    nullable = True
                elif isinstance(item, dict):
                    non_null.append(item)
            if non_null:
                chosen = dict(non_null[0])
                if "description" in schema and "description" not in chosen:
                    chosen["description"] = schema["description"]
                result = sanitize_mcp_schema_for_live(
                    chosen,
                    defs=effective_defs,
                    depth=depth + 1,
                )
                if nullable:
                    result["nullable"] = True
                return result
            break

    nullable = False
    raw_type = schema.get("type")
    if isinstance(raw_type, list):
        non_null_types = [t for t in raw_type if t != "null"]
        if "null" in raw_type:
            nullable = True
        raw_type = non_null_types[0] if non_null_types else "string"

    schema_type = str(raw_type).lower() if isinstance(raw_type, str) else ""
    if schema_type not in _ALLOWED_SCHEMA_TYPES:
        schema_type = "object" if "properties" in schema else "string"

    out: dict[str, Any] = {"type": schema_type}
    if isinstance(schema.get("description"), str) and schema["description"].strip():
        out["description"] = schema["description"].strip()
    if nullable:
        out["nullable"] = True

    if schema_type == "object":
        raw_props = schema.get("properties")
        props: dict[str, Any] = {}
        if isinstance(raw_props, dict):
            for prop_name, prop_schema in raw_props.items():
                if isinstance(prop_schema, dict):
                    props[str(prop_name)] = sanitize_mcp_schema_for_live(
                        prop_schema,
                        defs=effective_defs,
                        depth=depth + 1,
                    )
        out["properties"] = props
        raw_req = schema.get("required")
        if isinstance(raw_req, list):
            req = [str(r) for r in raw_req if str(r) in props]
            if req:
                out["required"] = req
    elif schema_type == "array":
        raw_items = schema.get("items")
        if isinstance(raw_items, dict):
            out["items"] = sanitize_mcp_schema_for_live(
                raw_items,
                defs=effective_defs,
                depth=depth + 1,
            )
        else:
            out["items"] = {"type": "string"}
    elif schema_type == "string":
        raw_enum = schema.get("enum")
        if isinstance(raw_enum, list):
            str_enum = [str(v) for v in raw_enum if v is not None]
            if str_enum:
                out["enum"] = str_enum
    elif schema_type in ("number", "integer"):
        for bound in ("minimum", "maximum"):
            val = schema.get(bound)
            if isinstance(val, int | float) and not isinstance(val, bool):
                out[bound] = val

    return out


def _effective_guest_domains_for_tool(
    canonical_name: str,
    *,
    config: PersonaConfig,
) -> list[str]:
    guest_domains = list(config.permissions.guest_allowlisted_domains)
    tool_scope = MULTI_DOMAIN_ASSIST_TOOL_DOMAINS.get(canonical_name)
    if tool_scope is None:
        return guest_domains
    return [d for d in guest_domains if d in tool_scope]


def is_assist_mcp_tool_allowed_for_role(
    name: str,
    *,
    config: PersonaConfig,
    caller_role: CallerRole,
) -> bool:
    """Return True if ``caller_role`` may see and invoke HA native Assist MCP tool ``name``."""
    canonical = canonical_assist_tool_name(name)
    if canonical is None:
        return False

    if config.home.allowlisted_entities and canonical not in GUEST_READONLY_ASSIST_TOOLS:
        # HA Assist MCP resolves entities by exposed names/areas and cannot enforce a
        # Poko-side entity_id allowlist; hide mutating Assist tools rather than bypassing it.
        return False

    if caller_role == "owner":
        return True

    if canonical in GUEST_READONLY_ASSIST_TOOLS:
        return True

    if canonical in MULTI_DOMAIN_ASSIST_TOOL_DOMAINS:
        return bool(_effective_guest_domains_for_tool(canonical, config=config))

    implied_domain = ASSIST_TOOL_IMPLIED_DOMAIN.get(canonical)
    if implied_domain is not None:
        return implied_domain in set(config.permissions.guest_allowlisted_domains)

    return False


def guard_assist_mcp_args_for_role(
    name: str,
    args: dict[str, Any],
    *,
    config: PersonaConfig,
    caller_role: CallerRole,
) -> tuple[dict[str, Any] | None, str | None]:
    """Validate and constrain tool arguments for ``caller_role``.

    Returns ``(safe_args, None)`` when allowed, or ``(None, error_message)`` when denied.
    """
    canonical = canonical_assist_tool_name(name)
    if canonical is None:
        return None, f"HA Assist MCP tool '{name}' is not in an allowed Assist namespace"

    if config.home.allowlisted_entities and canonical not in GUEST_READONLY_ASSIST_TOOLS:
        return (
            None,
            "home.allowlisted_entities is configured, which HA Assist MCP cannot enforce; "
            "switch home.mode to 'rest' or clear allowlisted_entities to use HA Assist exposure",
        )

    if not is_assist_mcp_tool_allowed_for_role(name, config=config, caller_role=caller_role):
        return None, f"HA Assist MCP tool '{name}' is not permitted for role '{caller_role}'"

    if caller_role == "owner" or canonical not in MULTI_DOMAIN_ASSIST_TOOL_DOMAINS:
        return dict(args), None

    effective_domains = _effective_guest_domains_for_tool(canonical, config=config)
    effective_domain_set = set(effective_domains)
    safe_args = dict(args)
    raw_domain = safe_args.get("domain")

    if raw_domain is None or raw_domain == "" or raw_domain == []:
        # Constrain HA Assist matching strictly to permitted guest domains for this tool.
        safe_args["domain"] = effective_domains
        return safe_args, None

    requested_domains = (
        [str(d).strip() for d in raw_domain if str(d).strip()]
        if isinstance(raw_domain, list)
        else [str(raw_domain).strip()]
    )
    if not requested_domains:
        safe_args["domain"] = effective_domains
        return safe_args, None

    disallowed = [d for d in requested_domains if d not in effective_domain_set]
    if disallowed:
        return (
            None,
            f"Domain(s) {disallowed} are not allowlisted for role '{caller_role}' on '{name}'",
        )
    return safe_args, None


def _is_matching_rpc_envelope(payload: Any, *, expected_id: int) -> bool:
    if not isinstance(payload, dict):
        return False
    msg_id = payload.get("id")
    if isinstance(msg_id, bool) or not isinstance(msg_id, int) or msg_id != expected_id:
        return False
    has_result = "result" in payload and payload["result"] is not None
    has_error = "error" in payload and payload["error"] is not None
    if has_result == has_error:
        return False
    return not (has_error and not isinstance(payload["error"], dict))


def _parse_mcp_response_body(resp: httpx.Response, *, expected_id: int) -> dict[str, Any]:
    """Parse either ``application/json`` or ``text/event-stream`` Streamable HTTP responses.

    Assembles complete multi-line SSE events and requires an exact matching JSON-RPC ``id``
    carrying a ``result`` or ``error`` envelope.
    """
    content_type = resp.headers.get("content-type", "").lower()
    if "text/event-stream" in content_type:
        data_lines: list[str] = []

        def _try_event(lines: list[str]) -> dict[str, Any] | None:
            if not lines:
                return None
            raw_data = "\n".join(lines).strip()
            if not raw_data or raw_data == "[DONE]":
                return None
            try:
                parsed = json.loads(raw_data)
            except json.JSONDecodeError:
                return None
            if _is_matching_rpc_envelope(parsed, expected_id=expected_id):
                return parsed
            return None

        for line in resp.text.splitlines():
            if line == "":
                matched = _try_event(data_lines)
                data_lines.clear()
                if matched is not None:
                    return matched
                continue
            if line.startswith(":"):
                continue
            if line.startswith("data:"):
                val = line[5:]
                if val.startswith(" "):
                    val = val[1:]
                data_lines.append(val)

        matched = _try_event(data_lines)
        if matched is not None:
            return matched
        raise ValueError(f"No matching JSON-RPC response (id={expected_id}) in SSE stream")

    parsed_json = resp.json()
    if not _is_matching_rpc_envelope(parsed_json, expected_id=expected_id):
        raise ValueError(
            f"Expected JSON-RPC result/error envelope with id={expected_id} from HA MCP server"
        )
    return parsed_json


def _extract_tool_call_result(result: dict[str, Any]) -> Any:
    """Extract compact JSON/text payload from an MCP ``tools/call`` result."""
    content = result.get("content")
    if not isinstance(content, list):
        return result
    texts: list[str] = []
    for item in content:
        if (
            isinstance(item, dict)
            and item.get("type") == "text"
            and isinstance(item.get("text"), str)
        ):
            texts.append(item["text"])
    if not texts:
        return result
    joined = "\n".join(texts).strip()
    try:
        return json.loads(joined)
    except json.JSONDecodeError:
        return joined


class HomeAssistantAssistMcpClient:
    """Async Streamable HTTP client for HA's native Assist ``/api/mcp/assist`` server."""

    def __init__(
        self,
        *,
        base_url: str,
        token: str,
        mcp_path: str = "/api/mcp/assist",
        timeout_seconds: float = 10.0,
        cache_ttl_seconds: float = 300.0,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        cleaned_base = base_url.rstrip("/")
        cleaned_path = mcp_path if mcp_path.startswith("/") else f"/{mcp_path}"
        if cleaned_base.endswith(cleaned_path):
            self._endpoint = cleaned_base
        else:
            self._endpoint = f"{cleaned_base}{cleaned_path}"

        self._headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        self._client = httpx.AsyncClient(
            headers=self._headers,
            timeout=timeout_seconds,
            transport=transport,
        )
        self._cache_ttl_seconds = cache_ttl_seconds
        self._clock = clock

        self._req_id = 0
        self._session_id: str | None = None
        self._initialized = False
        self._init_lock = asyncio.Lock()
        self._refresh_lock = asyncio.Lock()
        self._cached_raw_tools: list[dict[str, Any]] = []
        self._cached_at: float | None = None
        self._last_discovery_error: str | None = None

    @property
    def last_discovery_error(self) -> str | None:
        return self._last_discovery_error

    async def aclose(self) -> None:
        await self._client.aclose()

    def _next_id(self) -> int:
        self._req_id += 1
        return self._req_id

    def _request_headers(self, session_id: str | None) -> dict[str, str]:
        headers = dict(self._headers)
        if session_id:
            headers["Mcp-Session-Id"] = session_id
        return headers

    async def _post_rpc(
        self,
        method: str,
        params: dict[str, Any],
        *,
        allow_reinit: bool = True,
    ) -> dict[str, Any]:
        req_id = self._next_id()
        used_session_id = self._session_id
        payload = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": method,
            "params": params,
        }
        resp = await self._client.post(
            self._endpoint,
            headers=self._request_headers(used_session_id),
            json=payload,
        )
        # Per MCP Streamable HTTP spec, HTTP 404 with a previously issued Mcp-Session-Id
        # indicates an expired session. Never retry arbitrary 400 validation errors.
        if resp.status_code == 404 and used_session_id is not None and allow_reinit:
            async with self._init_lock:
                if self._session_id == used_session_id:
                    self._session_id = None
                    self._initialized = False
            await self._ensure_initialized()
            return await self._post_rpc(method, params, allow_reinit=False)

        resp.raise_for_status()
        new_sid = resp.headers.get("mcp-session-id")
        if new_sid:
            self._session_id = new_sid

        body = _parse_mcp_response_body(resp, expected_id=req_id)
        if "error" in body and body["error"] is not None:
            err = body["error"]
            msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
            raise RuntimeError(f"HA MCP error ({method}): {msg}")
        result = body.get("result")
        return result if isinstance(result, dict) else {}

    async def _ensure_initialized(self) -> None:
        if self._initialized:
            return
        async with self._init_lock:
            if self._initialized:
                return
            # Clear any stale provisional session ID before starting a new handshake.
            self._session_id = None
            try:
                await self._post_rpc(
                    "initialize",
                    {
                        "protocolVersion": MCP_PROTOCOL_VERSION,
                        "capabilities": {},
                        "clientInfo": {"name": "klh-poko", "version": __version__},
                    },
                    allow_reinit=False,
                )
                notif_resp = await self._client.post(
                    self._endpoint,
                    headers=self._request_headers(self._session_id),
                    json={"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
                )
                notif_resp.raise_for_status()
            except Exception:
                self._session_id = None
                self._initialized = False
                raise
            self._initialized = True

    async def _fetch_raw_tools(self, *, force_refresh: bool = False) -> list[dict[str, Any]]:
        now = self._clock()
        if (
            not force_refresh
            and self._cached_at is not None
            and (now - self._cached_at) < self._cache_ttl_seconds
        ):
            return list(self._cached_raw_tools)

        async with self._refresh_lock:
            now = self._clock()
            if (
                not force_refresh
                and self._cached_at is not None
                and (now - self._cached_at) < self._cache_ttl_seconds
            ):
                return list(self._cached_raw_tools)

            await self._ensure_initialized()
            result = await self._post_rpc("tools/list", {})
            raw_tools = result.get("tools")
            parsed = (
                [t for t in raw_tools if isinstance(t, dict)] if isinstance(raw_tools, list) else []
            )
            self._cached_raw_tools = parsed
            self._cached_at = now
            self._last_discovery_error = None
            return list(parsed)

    async def list_tools(
        self,
        *,
        config: PersonaConfig,
        caller_role: CallerRole,
        force_refresh: bool = False,
    ) -> list[ToolDeclaration]:
        """Discover HA native Assist MCP tools, sanitized for Live and filtered by role."""
        try:
            raw_tools = await self._fetch_raw_tools(force_refresh=force_refresh)
        except Exception as exc:
            # Surface failure clearly while keeping Live voice wake operational.
            self._last_discovery_error = f"HA Assist MCP discovery failed: {exc}"
            raw_tools = list(self._cached_raw_tools)

        declarations: list[ToolDeclaration] = []
        for item in raw_tools:
            name = str(item.get("name", "")).strip()
            if not name or not is_assist_mcp_tool_allowed_for_role(
                name,
                config=config,
                caller_role=caller_role,
            ):
                continue
            description = str(item.get("description") or f"Home Assistant Assist tool: {name}")
            raw_schema = item.get("inputSchema")
            schema = sanitize_mcp_schema_for_live(
                raw_schema if isinstance(raw_schema, dict) else None
            )
            declarations.append(
                ToolDeclaration(
                    name=name,
                    description=description,
                    parameters=schema,
                    non_blocking=False,
                )
            )
        return declarations

    async def call_tool(
        self,
        name: str,
        args: dict[str, Any],
        *,
        config: PersonaConfig,
        caller_role: CallerRole,
    ) -> dict[str, Any]:
        """Invoke a Home Assistant native Assist MCP tool with role-scoped guardrails."""
        safe_args, error = guard_assist_mcp_args_for_role(
            name,
            args,
            config=config,
            caller_role=caller_role,
        )
        if error is not None or safe_args is None:
            return {"ok": False, "tool": name, "error": error or "Permission denied"}

        try:
            await self._ensure_initialized()
            result = await self._post_rpc(
                "tools/call",
                {"name": name, "arguments": safe_args},
            )
        except Exception as exc:
            return {"ok": False, "tool": name, "error": f"HA Assist MCP tool call failed: {exc}"}

        is_error = bool(result.get("isError", False))
        extracted = _extract_tool_call_result(result)
        if is_error:
            return {"ok": False, "tool": name, "error": extracted}
        return {"ok": True, "tool": name, "result": extracted}
