"""L1 Unit tests for persona loader and workspace view synthesis."""

from __future__ import annotations

from pathlib import Path

from klh_poko.config import ServerSettings, build_workspace_view, load_persona
from klh_poko.home.tools import build_live_tool_declarations, is_entity_allowed


def test_server_settings_derive_subpaths_from_state_dir(tmp_path: Path) -> None:
    cfg = ServerSettings(poko_state_dir=tmp_path / "state")
    assert cfg.resolved_workspace_dir == tmp_path / "state" / "workspace"
    assert cfg.resolved_agy_home == tmp_path / "state" / "agy-home"
    assert cfg.resolved_codex_home == tmp_path / "state" / "codex-home"

    override = ServerSettings(
        poko_state_dir=tmp_path / "state",
        poko_agy_home=tmp_path / "custom-agy",
    )
    assert override.resolved_agy_home == tmp_path / "custom-agy"
    assert override.resolved_codex_home == tmp_path / "state" / "codex-home"


def test_env_example_ships_empty_auth_tokens() -> None:
    env_example = Path(__file__).resolve().parents[2] / ".env.example"
    lines = {
        line.split("=", 1)[0].strip(): line.split("=", 1)[1].strip()
        for line in env_example.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#") and "=" in line
    }
    assert lines.get("POKO_OWNER_TOKEN") == ""
    assert lines.get("POKO_SATELLITE_TOKEN") == ""


def test_load_repo_persona_and_build_workspace_view(tmp_path: Path) -> None:
    repo_persona = Path(__file__).resolve().parents[2] / "persona"
    persona = load_persona(
        repo_persona,
        env={
            "HA_MCP_URL": "http://ha-mcp.local:8080/mcp",
            "HA_MCP_TOKEN": "test-tok",
            "HINDSIGHT_MCP_URL": "http://hindsight.local:8888/mcp",
        },
    )

    assert persona.config.name == "Poko"
    assert persona.config.wake_word == "Hey Poko"
    assert persona.config.live.thinking_level == "MINIMAL"
    assert persona.config.live.openai.model == "gpt-live-1.1"
    assert persona.config.brain.default_adapter == "agy"
    assert persona.config.brain.default_model == "gemini-4-hydrogen"
    assert persona.mcp_servers["ha-mcp"].url == "http://ha-mcp.local:8080/mcp"
    # ha-mcp is enabled when HA_MCP_URL is configured, and skipped automatically when unset.
    assert set(persona.enabled_mcp_servers()) == {"ha-mcp"}

    persona_no_env = load_persona(repo_persona, env={})
    assert persona_no_env.enabled_mcp_servers() == {}

    workspace = build_workspace_view(persona, tmp_path / "ws")
    agents_file = workspace / "AGENTS.md"
    assert agents_file.exists()
    combined = agents_file.read_text(encoding="utf-8")
    assert "Poko" in combined
    assert "Slow Brain" in combined
    assert (workspace / ".agents" / "skills").is_dir()


def test_allowlisted_home_tools_and_role_boundary() -> None:
    repo_persona = Path(__file__).resolve().parents[2] / "persona"
    persona = load_persona(repo_persona, env={})

    assert is_entity_allowed("light.living_room", config=persona.config, caller_role="owner")
    assert is_entity_allowed("switch.coffee_maker", config=persona.config, caller_role="owner")
    assert not is_entity_allowed("switch.coffee_maker", config=persona.config, caller_role="guest")
    assert is_entity_allowed("light.living_room", config=persona.config, caller_role="guest")
    assert not is_entity_allowed("lock.front_door", config=persona.config, caller_role="owner")

    owner_tools = {t.name: t for t in build_live_tool_declarations(allow_delegation=True)}
    assert set(owner_tools) == {"home_control", "delegate_task", "cancel_task", "check_task_status"}
    assert owner_tools["delegate_task"].non_blocking is True
    assert owner_tools["home_control"].non_blocking is False

    guest_tools = {t.name for t in build_live_tool_declarations(allow_delegation=False)}
    assert guest_tools == {"home_control"}
