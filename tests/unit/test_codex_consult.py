"""Codex consultations isolate the executor, configuration, and credential lifecycle."""

from __future__ import annotations

import os
import subprocess
import tomllib
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from klh_poko.acp import codex
from klh_poko.acp.manager import AcpConfigOption, AcpSession


@pytest.fixture
def launcher(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> codex.CodexAcpLauncher:
    profile = tmp_path / "usual-home/.codex"
    profile.mkdir(parents=True)
    (profile / "auth.json").write_text("disposable fixture")
    (profile / "config.toml").write_text('[mcp_servers.household]\ncommand = "fixture"')
    binaries = tmp_path / "bin"
    binaries.mkdir()
    for binary, version in (
        ("codex", "codex-cli 0.172.0"),
        ("codex-acp", "@agentclientprotocol/codex-acp 2.12.1"),
    ):
        shim = binaries / binary
        shim.write_text(f'#!/bin/sh\nif [ "$1" = --version ]; then echo "{version}"; fi\n')
        shim.chmod(0o700)
    monkeypatch.setenv("PATH", str(binaries))
    monkeypatch.setenv("OPENAI_API_KEY", "unused fixture")
    monkeypatch.setenv("CODEX_CONFIG", '{"model_provider":"untrusted"}')
    monkeypatch.setattr(codex, "_SYSTEM_CONFIG_DIRS", (tmp_path / "system",))
    return codex.CodexAcpLauncher(home_dir=profile.parent, openai_api_key="normal fixture")


def test_isolated_codex_profile(tmp_path: Path, launcher: codex.CodexAcpLauncher) -> None:
    normal = launcher.build_spawn_spec(workspace_dir=tmp_path, mcp_servers={})
    spec = launcher.build_consult_spawn_spec(workspace_dir=tmp_path)
    assert spec.scratch is not None
    with spec.scratch:
        source = Path(normal.env["HOME"]) / ".codex"
        profile = Path(spec.env["CODEX_HOME"])
        assert spec.env["CODEX_EXEC_SERVER_URL"] == "none"
        assert spec.env["INITIAL_AGENT_MODE"] == "read-only"
        assert spec.env["CODEX_REFRESH_TOKEN_URL_OVERRIDE"].startswith("disabled://")
        assert spec.env["CODEX_REVOKE_TOKEN_URL_OVERRIDE"].startswith("disabled://")
        assert normal.env["OPENAI_API_KEY"] == "normal fixture"
        assert "OPENAI_API_KEY" not in spec.env and "CODEX_CONFIG" not in spec.env
        assert {p.name for p in profile.iterdir()} == {"config.toml", "auth.json"}
        assert (profile / "auth.json").readlink() == source / "auth.json"
        assert not list(spec.cwd.iterdir())
        assert spec.cwd != normal.cwd and not spec.cwd.is_relative_to(source)
        config = tomllib.loads((profile / "config.toml").read_text())
        assert config["sandbox_mode"] == "read-only" and config["web_search"] == "disabled"
        assert "mcp_servers" not in config
        assert config["skills"]["bundled"]["enabled"] is False
        for feature in ("shell_tool", "plugins", "apps", "hooks", "memories", "code_mode"):
            assert config["features"][feature] is False
    assert not spec.cwd.exists()
    assert (source / "auth.json").is_file()


def test_missing_login_or_host_customization_fails_closed(
    tmp_path: Path, launcher: codex.CodexAcpLauncher
) -> None:
    system = tmp_path / "system"
    system.mkdir()
    with pytest.raises(RuntimeError, match="isolated Codex system config"):
        launcher.build_consult_spawn_spec(workspace_dir=tmp_path)
    system.rmdir()
    (tmp_path / "usual-home/.codex/auth.json").unlink()
    with pytest.raises(RuntimeError, match="existing Codex ChatGPT login"):
        launcher.build_consult_spawn_spec(workspace_dir=tmp_path)


@pytest.mark.parametrize("supported", [True, False])
def test_native_version_gate(
    tmp_path: Path, launcher: codex.CodexAcpLauncher, supported: bool
) -> None:
    spec = launcher.build_consult_spawn_spec(workspace_dir=tmp_path)
    assert spec.scratch is not None
    with spec.scratch:
        if not supported:
            Path(spec.env["CODEX_PATH"]).write_text("#!/bin/sh\necho 'another runtime'\n")
        proc = subprocess.run(spec.command, cwd=spec.cwd, env=spec.env, capture_output=True)
        assert (proc.returncode == os.EX_OK) is supported


@pytest.mark.parametrize(
    ("mode", "auth", "accepted"),
    [
        ("read-only", "chat-gpt", True),
        ("agent", "chat-gpt", False),
        ("read-only", "api-key", False),
    ],
)
async def test_native_mode_and_billing_readback(
    launcher: codex.CodexAcpLauncher, mode: str, auth: str, accepted: bool
) -> None:
    session = AsyncMock(spec=AcpSession)
    session.config_options = [AcpConfigOption("mode", "mode", mode)]
    session.request.return_value = {"type": auth}
    if accepted:
        await launcher.verify_consult_session(session)
    else:
        with pytest.raises(RuntimeError):
            await launcher.verify_consult_session(session)
