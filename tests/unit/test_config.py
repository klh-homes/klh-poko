"""L1 Unit tests for persona loader and workspace view synthesis."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from klh_poko.acp.agy import AgyAcpLauncher
from klh_poko.acp.codex import CodexAcpLauncher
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
    assert persona.mcp_servers["ha-mcp"].headers == {"Authorization": "Bearer test-tok"}
    # ha-mcp is enabled when HA_MCP_URL is configured, and omits Authorization when token unset.
    assert set(persona.enabled_mcp_servers()) == {"ha-mcp"}

    persona_no_tok = load_persona(
        repo_persona,
        env={"HA_MCP_URL": "http://ha-mcp.local:8080/mcp"},
    )
    assert persona_no_tok.mcp_servers["ha-mcp"].headers == {}

    persona_no_env = load_persona(repo_persona, env={})
    assert persona_no_env.enabled_mcp_servers() == {}

    # ServerSettings values flow into persona env interpolation even when os.environ differs.
    settings_with_mcp = ServerSettings(ha_mcp_url="http://from-dotenv:9583/mcp")
    persona_from_settings = load_persona(repo_persona, env=settings_with_mcp.build_persona_env())
    assert persona_from_settings.mcp_servers["ha-mcp"].url == "http://from-dotenv:9583/mcp"
    assert set(persona_from_settings.enabled_mcp_servers()) == {"ha-mcp"}

    workspace = tmp_path / "ws"
    workspace.mkdir()
    # Existing deployments can have both roles in the generated instructions.
    (workspace / "AGENTS.md").write_text(persona.soul_md + persona.agents_md, encoding="utf-8")
    build_workspace_view(persona, workspace)
    agents_file = workspace / "AGENTS.md"
    assert agents_file.read_text(encoding="utf-8").strip() == persona.agents_md.strip()
    assert persona.soul_md.strip() in persona.build_live_system_instruction()
    assert (workspace / ".agents" / "skills").is_dir()


def test_dotenv_only_ha_mcp_settings_flow_into_persona(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_persona = Path(__file__).resolve().parents[2] / "persona"
    monkeypatch.delenv("HA_MCP_URL", raising=False)
    monkeypatch.delenv("HA_MCP_TOKEN", raising=False)
    monkeypatch.chdir(tmp_path)

    (tmp_path / ".env").write_text(
        "HA_MCP_URL=http://dotenv-only:9583/mcp\nHA_MCP_TOKEN=dotenv-secret\n",
        encoding="utf-8",
    )
    settings = ServerSettings()
    persona = load_persona(repo_persona, env=settings.build_persona_env())
    assert set(persona.enabled_mcp_servers()) == {"ha-mcp"}
    assert persona.mcp_servers["ha-mcp"].url == "http://dotenv-only:9583/mcp"
    assert persona.mcp_servers["ha-mcp"].headers == {"Authorization": "Bearer dotenv-secret"}


def test_allowlisted_home_tools_and_role_boundary() -> None:
    repo_persona = Path(__file__).resolve().parents[2] / "persona"
    persona = load_persona(repo_persona, env={})

    assert is_entity_allowed("light.living_room", config=persona.config, caller_role="owner")
    assert is_entity_allowed("switch.coffee_maker", config=persona.config, caller_role="owner")
    assert not is_entity_allowed("switch.coffee_maker", config=persona.config, caller_role="guest")
    assert is_entity_allowed("light.living_room", config=persona.config, caller_role="guest")
    assert not is_entity_allowed("lock.front_door", config=persona.config, caller_role="owner")

    owner_tools = {t.name: t for t in build_live_tool_declarations(allow_delegation=True)}
    assert set(owner_tools) == {
        "home_control",
        "consult_brain",
        "delegate_task",
        "dismiss_pending_reports",
        "cancel_task",
        "check_task_status",
    }
    assert owner_tools["delegate_task"].non_blocking is True
    assert owner_tools["home_control"].non_blocking is False

    guest_tools = {t.name for t in build_live_tool_declarations(allow_delegation=False)}
    assert guest_tools == {"home_control"}


def test_family_memory_and_mounted_ha_skill_share_the_acp_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "persona"
    shutil.copytree(Path(__file__).resolve().parents[2] / "persona", source)
    mounted = source / "skills/home-assistant-best-practices"
    (mounted / "references").mkdir(parents=True)
    (mounted / "SKILL.md").write_text("Mounted HA skill")
    (mounted / "references/automation.md").write_text("Mounted reference")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("HINDSIGHT_MCP_URL", raising=False)
    monkeypatch.delenv("HINDSIGHT_MCP_TOKEN", raising=False)
    endpoint = "http://memory.test/mcp/shared-poko"
    token = "fixture-only"
    (tmp_path / ".env").write_text(
        f"HINDSIGHT_MCP_URL={endpoint}\nHINDSIGHT_MCP_TOKEN={token}\nHA_MCP_URL=http://ha.test/mcp\n"
    )
    persona = load_persona(source, env=ServerSettings().build_persona_env())
    workspace = build_workspace_view(persona, tmp_path / "workspace")
    assert set(persona.enabled_mcp_servers()) == {"hindsight", "ha-mcp"}
    for launcher in [
        CodexAcpLauncher(home_dir=tmp_path / "c"),
        AgyAcpLauncher(home_dir=tmp_path / "a"),
    ]:
        servers = launcher.translate_mcp_servers(persona.enabled_mcp_servers())
        memory = next(server for server in servers if server["name"] == "hindsight")
        assert memory == {
            "name": "hindsight",
            "type": "http",
            "url": endpoint,
            "headers": [{"name": "Authorization", "value": f"Bearer {token}"}],
        }
    skills = workspace / ".agents/skills"
    assert (skills / "poko-family-memory/SKILL.md").is_file()
    assert (skills / mounted.name / "references/automation.md").read_text() == "Mounted reference"
    assert all(token not in p.read_text() for p in workspace.rglob("*") if p.is_file())
    assert (
        "hindsight"
        not in load_persona(source, env={"HINDSIGHT_MCP_TOKEN": token}).enabled_mcp_servers()
    )
