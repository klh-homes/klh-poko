"""Home Assistant fast tools (native /api/mcp Assist proxy and legacy REST client)."""

from klh_poko.home.ha_assist_mcp import (
    HomeAssistantAssistMcpClient,
    HomeAssistMcpExecutor,
    canonical_assist_tool_name,
    guard_assist_mcp_args_for_role,
    is_assist_mcp_tool_allowed_for_role,
    sanitize_mcp_schema_for_live,
)
from klh_poko.home.ha_client import (
    EntityResolution,
    HomeAssistantClient,
    HomeControlExecutor,
    UnconfiguredHomeExecutor,
    resolve_area_entities,
    resolve_matching_entity,
)
from klh_poko.home.tools import build_live_tool_declarations, is_entity_allowed

__all__ = [
    "EntityResolution",
    "HomeAssistMcpExecutor",
    "HomeAssistantAssistMcpClient",
    "HomeAssistantClient",
    "HomeControlExecutor",
    "UnconfiguredHomeExecutor",
    "build_live_tool_declarations",
    "canonical_assist_tool_name",
    "guard_assist_mcp_args_for_role",
    "is_assist_mcp_tool_allowed_for_role",
    "is_entity_allowed",
    "resolve_area_entities",
    "resolve_matching_entity",
    "sanitize_mcp_schema_for_live",
]
