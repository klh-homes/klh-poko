"""Antigravity (`agy acp`) launcher using an isolated writable HOME volume."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from klh_poko.acp.manager import AcpLauncher, AcpSession, SpawnSpec
from klh_poko.config import McpServerEntry

# agy reads these rules from its CLI settings directory. The explicit tool
# allowlist avoids the CLI's default tool set; its one tool is denied as well.
_CONSULT_AGENT = """\
---
name: poko-consult
description: Answer a household question from the facts Poko supplies.
mainAgent: true
subagent: false
tools: [read_file]
commandExecutionPolicy: "off"
---
Give a concise answer using the supplied facts. Ask for a missing fact when necessary.
"""
_CONSULT_SETTINGS = {
    "toolPermission": "strict",
    "permissions": {
        "deny": [
            "read_file(*)",
            "write_file(*)",
            "command(*)",
            "mcp(*)",
            "read_url(*)",
            "execute_url(*)",
        ],
    },
}
# On its first launch agy imports these pre-migration customizations from
# application data into a new global config. They belong to regular jobs.
_LEGACY_CUSTOMIZATIONS = (
    "rules",
    "skills",
    "agents",
    "plugins",
    "workflows",
    "rules.json",
    "skills.json",
    "agents.json",
    "plugins.json",
    "hooks.json",
    "mcp_config.json",
)
_CONSULT_START = """\
set -eu
[ "$("$1" --version)" = "1.5.24" ] ||
    { echo 'Unverified Antigravity consultation runtime' >&2; exit 1; }
exec "$@"
"""


class AgyAcpLauncher(AcpLauncher):
    """Launches the official unmodified ``agy`` CLI in ACP mode.

    Passes ``--process-per-session`` when client-supplied HTTP MCP servers are enabled
    per Antigravity ACP documentation.
    """

    def __init__(
        self,
        *,
        binary: str = "agy",
        home_dir: Path,
        extra_args: list[str] | None = None,
    ) -> None:
        self._binary = binary
        self._home_dir = home_dir
        self._extra_args = list(extra_args or [])

    @property
    def adapter_id(self) -> str:
        return "agy"

    def build_spawn_spec(
        self,
        *,
        workspace_dir: Path,
        mcp_servers: dict[str, McpServerEntry],
    ) -> SpawnSpec:
        self._home_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._home_dir.chmod(0o700)
        cmd = [self._binary, "acp"]
        has_http_mcp = any(
            entry.enabled and entry.transport == "http" and entry.url
            for entry in mcp_servers.values()
        )
        if has_http_mcp:
            cmd.append("--process-per-session")
        cmd.extend(self._extra_args)

        env = {
            "HOME": str(self._home_dir.resolve()),
            "PATH": os.environ.get("PATH", ""),
            "USER": os.environ.get("USER", "node"),
            "LANG": os.environ.get("LANG", "C.UTF-8"),
        }
        return SpawnSpec(command=cmd, env=env, cwd=workspace_dir)

    def build_consult_spawn_spec(self, *, workspace_dir: Path) -> SpawnSpec:
        """Start a private agent with native deny rules, using agy's own cached login."""
        home = self._home_dir.resolve()
        app_data = home / ".gemini" / "antigravity-cli"
        if not app_data.is_dir():
            raise RuntimeError("Antigravity consultation requires an existing agy login")
        if any((app_data / name).exists() for name in _LEGACY_CUSTOMIZATIONS):
            raise RuntimeError("Antigravity consultation unavailable with legacy customizations")
        binary = shutil.which(self._binary)
        if not binary:
            raise RuntimeError("Antigravity consultation requires the pinned agy CLI")

        scratch = TemporaryDirectory(dir=app_data, prefix="poko-consult-")
        try:
            profile = Path(scratch.name)
            cwd = profile / "workspace"
            agents = cwd / ".agents" / "agents"
            agents.mkdir(parents=True)
            (agents / "poko-consult.md").write_text(_CONSULT_AGENT)
            (profile / "settings.json").write_text(json.dumps(_CONSULT_SETTINGS))

            # --gemini-dir selects a fresh global customization tree. The parent
            # application-data directory keeps OAuth under agy's ownership. The
            # named CLI subdirectory selects only this session's settings and logs.
            return SpawnSpec(
                command=[
                    "/bin/sh",
                    "-c",
                    _CONSULT_START,
                    "poko-agy-consult",
                    binary,
                    "acp",
                    "--gemini-dir",
                    str(profile.relative_to(home)),
                    "--app-data-dir",
                    "..",
                    "--cli_dir_name",
                    profile.name,
                    "--include-default-customizations=false",
                    "--agent",
                    "poko-consult",
                ],
                env={
                    "HOME": str(home),
                    "PATH": os.environ.get("PATH", os.defpath),
                    "LANG": "C.UTF-8",
                },
                cwd=cwd,
                scratch=scratch,
            )
        except BaseException:
            scratch.cleanup()
            raise

    async def verify_consult_session(self, session: AcpSession) -> None:
        if not any(
            opt.id == "mode" and opt.current_value == "default" for opt in session.config_options
        ):
            raise RuntimeError("Antigravity did not confirm default permission mode")

    def translate_mcp_servers(
        self,
        mcp_servers: dict[str, McpServerEntry],
    ) -> list[dict[str, Any]]:
        translated: list[dict[str, Any]] = []
        for name, entry in mcp_servers.items():
            if not entry.enabled:
                continue
            if entry.transport == "http" and entry.url:
                headers = [{"name": k, "value": v} for k, v in entry.headers.items() if v]
                translated.append(
                    {
                        "type": "http",
                        "name": name,
                        "url": entry.url,
                        "headers": headers,
                    }
                )
            elif entry.transport == "stdio" and entry.command:
                env_list = [{"name": k, "value": v} for k, v in entry.env.items()]
                translated.append(
                    {
                        "name": name,
                        "command": entry.command,
                        "args": list(entry.args),
                        "env": env_list,
                    }
                )
        return translated
