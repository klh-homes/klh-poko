"""Antigravity consultation uses a new workspace and policy for each ACP session."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
import yaml

from klh_poko.acp.agy import AgyAcpLauncher
from klh_poko.acp.manager import AcpSession


def test_private_profiles_reuse_cli_login_and_exclude_regular_tools(tmp_path: Path) -> None:
    home = tmp_path / "home"
    app_data = home / ".gemini" / "antigravity-cli"
    app_data.mkdir(parents=True)
    regular_settings = app_data / "settings.json"
    regular_settings.write_text('{"toolPermission": "always-proceed"}')
    launcher = AgyAcpLauncher(
        binary="/bin/true", home_dir=home, extra_args=["--dangerously-skip-permissions"]
    )
    one = launcher.build_consult_spawn_spec(workspace_dir=tmp_path)
    two = launcher.build_consult_spawn_spec(workspace_dir=tmp_path)
    assert one.scratch and two.scratch
    try:
        assert one.cwd != two.cwd
        profile = home / one.command[one.command.index("--gemini-dir") + 1]
        assert profile == Path(one.scratch.name)
        data = (profile / one.command[one.command.index("--app-data-dir") + 1]).resolve()
        assert data == app_data
        policy_dir = data / one.command[one.command.index("--cli_dir_name") + 1]
        assert policy_dir == profile and one.cwd.parent == profile
        settings = json.loads((policy_dir / "settings.json").read_text())
        assert settings["toolPermission"] == "strict"
        assert set(settings["permissions"]["deny"]) == {
            "read_file(*)",
            "write_file(*)",
            "command(*)",
            "mcp(*)",
            "read_url(*)",
            "execute_url(*)",
        }
        agent = one.command[one.command.index("--agent") + 1]
        definition = (one.cwd / ".agents" / "agents" / f"{agent}.md").read_text()
        metadata = yaml.safe_load(definition.split("---")[1])
        assert metadata["name"] == agent
        assert metadata["tools"] == ["read_file"] and metadata["commandExecutionPolicy"] == "off"
        assert metadata["subagent"] is False
        assert "--dangerously-skip-permissions" not in one.command
        assert "--include-default-customizations=false" in one.command
        assert one.env["HOME"] == str(home) and set(one.env) == {"HOME", "PATH", "LANG"}
    finally:
        one.scratch.cleanup()
        two.scratch.cleanup()
    assert list(app_data.iterdir()) == [regular_settings]
    assert json.loads(regular_settings.read_text())["toolPermission"] == "always-proceed"


def test_legacy_automatic_import_fails_before_spawning(tmp_path: Path) -> None:
    app_data = tmp_path / ".gemini" / "antigravity-cli"
    app_data.mkdir(parents=True)
    (app_data / "hooks.json").write_text("{}")
    launcher = AgyAcpLauncher(home_dir=tmp_path)
    with pytest.raises(RuntimeError, match="legacy customizations"):
        launcher.build_consult_spawn_spec(workspace_dir=tmp_path)
    assert list(app_data.iterdir()) == [app_data / "hooks.json"]


def test_unverified_runtime_is_rejected_before_acp(tmp_path: Path) -> None:
    (tmp_path / ".gemini" / "antigravity-cli").mkdir(parents=True)
    binary = tmp_path / "another agy"
    binary.write_text('#!/bin/sh\nif [ "$1" = "--version" ]; then echo 9.0; else touch ran; fi\n')
    binary.chmod(0o700)
    spec = AgyAcpLauncher(binary=str(binary), home_dir=tmp_path).build_consult_spawn_spec(
        workspace_dir=tmp_path
    )
    assert spec.scratch
    try:
        process = subprocess.run(spec.command, cwd=spec.cwd, env=spec.env, capture_output=True)
        assert process.returncode != 0
        assert not (spec.cwd / "ran").exists()
    finally:
        spec.scratch.cleanup()


@pytest.mark.parametrize("mode", ["auto", "accept-edits", None])
async def test_rejects_missing_or_permissive_mode(tmp_path: Path, mode: str | None) -> None:
    session = SimpleNamespace(
        config_options=[SimpleNamespace(id="mode", current_value=mode)] if mode else []
    )
    with pytest.raises(RuntimeError, match="permission mode"):
        await AgyAcpLauncher(home_dir=tmp_path).verify_consult_session(cast(AcpSession, session))
