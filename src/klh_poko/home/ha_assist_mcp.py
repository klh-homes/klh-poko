"""Async Streamable HTTP MCP client for Home Assistant's native ``/api/mcp`` Assist server.

Exposes Home Assistant's built-in Assist tools (``GetLiveContext``, ``HassTurnOn``,
``HassLightSet``, ``HassClimateSetTemperature``, etc.) directly to Poko's fast Live
voice model, while preserving Poko's Owner/Guest role guardrails.
"""

from __future__ import annotations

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
    {"delegate_task", "cancel_task", "check_task_status", "home_control"}
)

# Read-only HA Assist MCP tools safe for both Owner and Guest callers.
GUEST_READONLY_ASSIST_TOOLS = frozenset(
    {
        "GetLiveContext",
        "HassGetState",
        "HassGetCurrentDate",
        "HassGetCurrentTime",
        "HassClimateGetTemperature",
    }
)

# Domain-bound HA Assist MCP tools allowed for Guests when that domain is allowlisted.
ASSIST_TOOL_IMPLIED_DOMAIN: dict[str, str] = {
    "HassLightSet": "light",
    "HassClimateSetTemperature": "climate",
    "HassClimateSetMode": "climate",
    "HassMediaPause": "media_player",
    "HassMediaUnpause": "media_player",
    "HassMediaNext": "media_player",
    "HassMediaPrevious": "media_player",
    "HassSetVolume": "media_player",
    "HassMediaSearchAndPlay": "media_player",
    "HassOpenCover": "cover",
    "HassCloseCover": "cover",
    "HassSetPosition": "cover",
    "HassFanSetSpeed": "fan",
}

# Generic multi-domain Assist tools whose ``domain`` argument must be constrained for Guests.
GENERIC_DOMAIN_ASSIST_TOOLS = frozenset({"HassTurnOn", "HassTurnOff", "HassToggle"})

_ALLOWED_SCHEMA_TYPES = frozenset({"object", "string", "number", "integer", "boolean", "array"})


class HomeAssistMcpExecutor(Protocol):
    """Protocol for fast-brain HA native Assist MCP tool discovery and execution."""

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
            schema = resolved

    nullable = False
    for union_key in ("anyOf", "oneOf"):
        variants = schema.get(union_key)
        if isinstance(variants, list):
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
                schema = chosen
            break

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


def is_assist_mcp_tool_allowed_for_role(
    name: str,
    *,
    config: PersonaConfig,
    caller_role: CallerRole,
) -> bool:
    """Return True if ``caller_role`` may see and invoke HA native Assist MCP tool ``name``."""
    if name in RESERVED_LIVE_TOOL_NAMES:
        return False
    if caller_role == "owner":
        return True

    if name in GUEST_READONLY_ASSIST_TOOLS:
        return True

    guest_domains = set(config.permissions.guest_allowlisted_domains)
    if name in GENERIC_DOMAIN_ASSIST_TOOLS:
        return bool(guest_domains)

    implied_domain = ASSIST_TOOL_IMPLIED_DOMAIN.get(name)
    if implied_domain is not None:
        return implied_domain in guest_domains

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
    if not is_assist_mcp_tool_allowed_for_role(name, config=config, caller_role=caller_role):
        return None, f"HA Assist MCP tool '{name}' is not permitted for role '{caller_role}'"

    if caller_role == "owner" or name not in GENERIC_DOMAIN_ASSIST_TOOLS:
        return dict(args), None

    guest_domains = list(config.permissions.guest_allowlisted_domains)
    guest_domain_set = set(guest_domains)
    safe_args = dict(args)
    raw_domain = safe_args.get("domain")

    if raw_domain is None or raw_domain == "" or raw_domain == []:
        # Constrain HA Assist matching strictly to guest-allowlisted domains.
        safe_args["domain"] = guest_domains
        return safe_args, None

    requested_domains = (
        [str(d).strip() for d in raw_domain if str(d).strip()]
        if isinstance(raw_domain, list)
        else [str(raw_domain).strip()]
    )
    if not requested_domains:
        safe_args["domain"] = guest_domains
        return safe_args, None

    disallowed = [d for d in requested_domains if d not in guest_domain_set]
    if disallowed:
        return (
            None,
            f"Domain(s) {disallowed} are not allowlisted for role '{caller_role}'",
        )
    return safe_args, None


def _parse_mcp_response_body(resp: httpx.Response, *, expected_id: int) -> dict[str, Any]:
    """Parse either ``application/json`` or ``text/event-stream`` Streamable HTTP responses."""
    content_type = resp.headers.get("content-type", "").lower()
    if "text/event-stream" in content_type:
        last_payload: dict[str, Any] | None = None
        for line in resp.text.splitlines():
            stripped = line.strip()
            if not stripped.startswith("data:"):
                continue
            raw_data = stripped[5:].strip()
            if not raw_data or raw_data == "[DONE]":
                continue
            try:
                parsed = json.loads(raw_data)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                last_payload = parsed
                if parsed.get("id") == expected_id:
                    return parsed
        if last_payload is not None:
            return last_payload
        raise ValueError("Empty SSE response from HA MCP server")

    parsed_json = resp.json()
    if not isinstance(parsed_json, dict):
        raise ValueError("Expected JSON-RPC object from HA MCP server")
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
    """Async Streamable HTTP client for Home Assistant's native Assist ``/api/mcp`` server."""

    def __init__(
        self,
        *,
        base_url: str,
        token: str,
        mcp_path: str = "/api/mcp",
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
        self._cached_raw_tools: list[dict[str, Any]] = []
        self._cached_at: float | None = None

    async def aclose(self) -> None:
        await self._client.aclose()

    def _next_id(self) -> int:
        self._req_id += 1
        return self._req_id

    def _request_headers(self) -> dict[str, str]:
        headers = dict(self._headers)
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        return headers

    async def _post_rpc(
        self,
        method: str,
        params: dict[str, Any],
        *,
        allow_reinit: bool = True,
    ) -> dict[str, Any]:
        req_id = self._next_id()
        payload = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": method,
            "params": params,
        }
        resp = await self._client.post(
            self._endpoint,
            headers=self._request_headers(),
            json=payload,
        )
        if resp.status_code in (400, 404) and self._session_id is not None and allow_reinit:
            # Stale MCP session on HA restart; re-initialize once and retry.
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
        await self._post_rpc(
            "initialize",
            {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "klh-poko", "version": __version__},
            },
            allow_reinit=False,
        )
        # MCP lifecycle notification (ignore non-fatal status variations across server builds).
        await self._client.post(
            self._endpoint,
            headers=self._request_headers(),
            json={"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
        )
        self._initialized = True

    async def _fetch_raw_tools(self, *, force_refresh: bool = False) -> list[dict[str, Any]]:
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
        return list(parsed)

    async def list_tools(
        self,
        *,
        config: PersonaConfig,
        caller_role: CallerRole,
        force_refresh: bool = False,
    ) -> list[ToolDeclaration]:
        """Discover HA native MCP tools, sanitized for Live and filtered by ``caller_role``."""
        try:
            raw_tools = await self._fetch_raw_tools(force_refresh=force_refresh)
        except Exception:
            # Never break Live voice wake if HA is momentarily unreachable; fall back to cache.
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
        """Invoke a Home Assistant native MCP tool with role-scoped guardrails."""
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
            return {"ok": False, "tool": name, "error": f"HA MCP tool call failed: {exc}"}

        is_error = bool(result.get("isError", False))
        extracted = _extract_tool_call_result(result)
        if is_error:
            return {"ok": False, "tool": name, "error": extracted}
        return {"ok": True, "tool": name, "result": extracted}
