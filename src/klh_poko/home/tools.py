"""Curated, typed allowlisted Live tools so the Live context stays small and fast."""

from __future__ import annotations

from klh_poko.config import PersonaConfig
from klh_poko.conversation.ledger import CallerRole
from klh_poko.live.base import ToolDeclaration


def is_entity_allowed(
    entity_id: str,
    *,
    config: PersonaConfig,
    caller_role: CallerRole,
) -> bool:
    """Check whether ``entity_id`` is allowed for fast Live control under ``caller_role``."""
    if "." not in entity_id:
        return False
    domain = entity_id.split(".", 1)[0]

    allowed_domains = (
        config.home.allowlisted_domains
        if caller_role == "owner"
        else config.permissions.guest_allowlisted_domains
    )
    if domain not in allowed_domains:
        return False
    if config.home.allowlisted_entities:
        return entity_id in config.home.allowlisted_entities
    return True


def build_live_tool_declarations(
    *,
    allow_delegation: bool = True,
    allow_sleep: bool = False,
    home_tools: list[ToolDeclaration] | None = None,
    include_legacy_home_control: bool = True,
) -> list[ToolDeclaration]:
    """Return the compact, curated tool surface exposed directly to the Live voice model.

    When HA native MCP tools are supplied via ``home_tools``, those Assist tool declarations
    replace the legacy single ``home_control`` REST wrapper.
    """
    tools: list[ToolDeclaration] = []
    if home_tools is not None:
        tools.extend(home_tools)
    elif include_legacy_home_control:
        tools.append(
            ToolDeclaration(
                name="home_control",
                description=(
                    "Execute a fast allowlisted smart-home action (lights, switches, scenes, "
                    "climate, media_player). Resolve room/device names server-side."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "area": {"type": "string", "description": "Room or area name, e.g. 客廳"},
                        "domain": {
                            "type": "string",
                            "enum": ["light", "switch", "scene", "climate", "media_player"],
                        },
                        "action": {
                            "type": "string",
                            "enum": [
                                "turn_on",
                                "turn_off",
                                "toggle",
                                "set_brightness",
                                "set_temperature",
                                "pause",
                                "play",
                            ],
                        },
                        "target": {
                            "type": "string",
                            "description": "Optional device or scene name",
                        },
                        "value": {"type": "number", "description": "Optional numeric level"},
                    },
                    "required": ["domain", "action"],
                },
                non_blocking=False,
            )
        )

    if allow_sleep:
        tools.append(
            ToolDeclaration(
                name="sleep_conversation",
                description="End this voice session when explicitly asked to rest or sleep "
                "(Poko，休息). The device plays the farewell locally. Background jobs continue.",
                parameters={"type": "object", "properties": {}},
            )
        )
    if allow_delegation:
        tools.extend(
            [
                ToolDeclaration(
                    name="consult_brain",
                    description=(
                        "Run a read-only deep analysis during this conversation to give a "
                        "recommendation that weighs competing preferences, compares options, "
                        "or answers an explicit request to think through a choice. Supply the "
                        "latest question and relevant known facts, constraints and search "
                        "findings. Wait for the answer; only speak a waiting notice if the tool "
                        "asks. For corrections or related follow-ups set continue_task_id to the "
                        "prior consultation ID or 'latest'. Never use this tool to execute "
                        "actions, and never mention internal tools or a second assistant to the "
                        "caller."
                    ),
                    parameters={
                        "type": "object",
                        "properties": {
                            "question": {"type": "string"},
                            "context": {"type": "string"},
                            "continue_task_id": {"type": "string"},
                        },
                        "required": ["question"],
                    },
                    non_blocking=True,
                ),
                ToolDeclaration(
                    name="delegate_task",
                    description=(
                        "Start a background task (ACP) for household memory, HA history or "
                        "statistics, explicit background requests, or a caller's HA goal beyond "
                        "Assist or left incomplete. Include the goal, attempted tool arguments "
                        "and results. Verify uncertain effects before acting. Respect refusals "
                        "and caller permissions. Do not re-delegate a goal that is already "
                        "running. Confirm in first person once accepted. For progress or results "
                        "call check_task_status."
                    ),
                    parameters={
                        "type": "object",
                        "properties": {
                            "task": {
                                "type": "string",
                                "description": "Clear, self-contained task description.",
                            },
                            "continue_task_id": {
                                "type": "string",
                                "description": (
                                    "For a related follow-up, the prior completed task ID. "
                                    "Omit for independent work. Keep task self-contained."
                                ),
                            },
                            "effort": {
                                "type": "string",
                                "enum": ["low", "medium", "high", "xhigh"],
                                "description": "Optional reasoning effort override.",
                            },
                        },
                        "required": ["task"],
                    },
                    non_blocking=True,
                ),
                ToolDeclaration(
                    name="dismiss_pending_reports",
                    description=(
                        "Stop speaking the current background task report and skip all queued or "
                        "retained unreported results in this conversation. Call immediately when "
                        "the caller asks to stop reporting or skip pending results. Running "
                        "background jobs continue unless explicitly cancelled with cancel_task."
                    ),
                    parameters={"type": "object", "properties": {}},
                    non_blocking=False,
                ),
                ToolDeclaration(
                    name="cancel_task",
                    description="Explicitly cancel a running background task.",
                    parameters={
                        "type": "object",
                        "properties": {
                            "task_id": {
                                "type": "string",
                                "description": "Task ID to cancel (or 'latest').",
                            },
                        },
                        "required": ["task_id"],
                    },
                    non_blocking=False,
                ),
                ToolDeclaration(
                    name="check_task_status",
                    description="Check status or retrieve summary of background tasks.",
                    parameters={
                        "type": "object",
                        "properties": {
                            "task_id": {
                                "type": "string",
                                "description": "Optional task ID; omit to list recent tasks.",
                            }
                        },
                    },
                    non_blocking=False,
                ),
            ]
        )

    return tools
