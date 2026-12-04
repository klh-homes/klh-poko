"""Codex ACP (`codex-acp`) launcher using an isolated writable HOME volume."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from klh_poko.acp.manager import AcpLauncher, SpawnSpec
from klh_poko.config import McpServerEntry


class CodexAcpLauncher(AcpLauncher):
    """Launches ``codex-acp`` with its own persistent writable HOME directory."""

    def __init__(
        self,
        *,
        binary: str = "codex-acp",
        home_dir: Path,
        openai_api_key: str = "",
        extra_args: list[str] | None = None,
    ) -> None:
        self._binary = binary
        self._home_dir = home_dir
        self._openai_api_key = openai_api_key
        self._extra_args = list(extra_args or [])

    @property
    def adapter_id(self) -> str:
        return "codex"

    def build_spawn_spec(
        self,
        *,
        workspace_dir: Path,
        mcp_servers: dict[str, McpServerEntry],
    ) -> SpawnSpec:
        self._home_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._home_dir.chmod(0o700)
        cmd = [self._binary, *self._extra_args]
        env = {
            "HOME": str(self._home_dir.resolve()),
            "PATH": os.environ.get("PATH", ""),
            "USER": os.environ.get("USER", "node"),
            "LANG": os.environ.get("LANG", "C.UTF-8"),
        }
        if self._openai_api_key:
            env["OPENAI_API_KEY"] = self._openai_api_key
        return SpawnSpec(command=cmd, env=env, cwd=workspace_dir)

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
