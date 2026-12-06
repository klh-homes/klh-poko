"""Codex ACP (`codex-acp`) launcher using an isolated writable HOME volume."""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from klh_poko.acp.manager import AcpLauncher, AcpSession, SpawnSpec
from klh_poko.config import McpServerEntry

# These settings apply at app-server startup as well as thread creation.
_CONSULT_CONFIG = """\
cli_auth_credentials_store = "file"
sandbox_mode = "read-only"
approval_policy = "never"
web_search = "disabled"
project_doc_max_bytes = 0
project_root_markers = []

[agents]
enabled = false

[skills]
include_instructions = false
bundled.enabled = false

[cloud.skills]
enabled = false

[features]
skip_host_skill_discovery = true
shell_tool = false
view_image = false
image_generation = false
browser_use = false
computer_use = false
code_mode = false
js_repl = false
multi_agent = false
multi_agent_v2 = false
plugins = false
apps = false
hooks = false
plugin_hooks = false
memories = false
memory_tool = false
skill_search = false
standalone_web_search = false
tool_suggest = false
"""

# Limit consultation to the pair verified with zero execution environments. A new
# release can change how the app server selects or defaults to a local executor.
_CONSULT_START = """\
set -eu
[ "$("$CODEX_PATH" --version)" = "codex-cli 0.172.0" ] &&
    [ "$("$1" --version)" = "@agentclientprotocol/codex-acp 2.12.1" ] ||
    { echo 'Unverified Codex consultation runtime' >&2; exit 1; }
exec "$1"
"""

# Managed config can add mandatory tools or hooks above user-level settings.
_SYSTEM_CONFIG_DIRS = (Path("/etc/codex"), Path("/etc/agents"))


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

    def build_consult_spawn_spec(self, *, workspace_dir: Path) -> SpawnSpec:
        """Give Codex its own HOME and remove all model execution environments."""
        auth_file = self._home_dir.resolve() / ".codex" / "auth.json"
        if not auth_file.is_file():
            raise RuntimeError("Read-only consultation requires an existing Codex ChatGPT login")
        if any(path.exists() for path in _SYSTEM_CONFIG_DIRS):
            raise RuntimeError("Read-only consultation requires an isolated Codex system config")
        codex = shutil.which("codex")
        adapter = shutil.which(self._binary)
        if not codex or not adapter:
            raise RuntimeError(
                "Read-only consultation requires the pinned codex and codex-acp CLIs"
            )

        scratch = TemporaryDirectory(prefix="poko-codex-consult-")
        try:
            root = Path(scratch.name)
            home = root / "home"
            codex_home = home / ".codex"
            codex_home.mkdir(mode=0o700, parents=True)
            cwd = root / "workspace"
            cwd.mkdir(mode=0o700)
            # Only the official CLI opens the existing credential. Model tools have
            # no executor. A new session always follows the current login file.
            (codex_home / "auth.json").symlink_to(auth_file)
            (codex_home / "config.toml").write_text(_CONSULT_CONFIG)
            return SpawnSpec(
                command=["/bin/sh", "-c", _CONSULT_START, "poko-codex-consult", adapter],
                cwd=cwd,
                scratch=scratch,
                env={
                    "HOME": str(home),
                    "PATH": os.environ.get("PATH", os.defpath),
                    "LANG": "C.UTF-8",
                    "CODEX_HOME": str(codex_home),
                    "CODEX_PATH": codex,
                    "CODEX_EXEC_SERVER_URL": "none",
                    "INITIAL_AGENT_MODE": "read-only",
                    "CODEX_ACP_PROMPT_SUGGESTIONS": "false",
                    # The normal CLI owns refresh and revocation. An expired login
                    # must fail closed without exchanging its rotating refresh token.
                    "CODEX_REFRESH_TOKEN_URL_OVERRIDE": "disabled://refresh",
                    "CODEX_REVOKE_TOKEN_URL_OVERRIDE": "disabled://revoke",
                },
            )
        except BaseException:
            scratch.cleanup()
            raise

    async def verify_consult_session(self, session: AcpSession) -> None:
        if not any(
            o.id == "mode" and o.current_value == "read-only" for o in session.config_options
        ):
            raise RuntimeError("Codex did not confirm read-only consultation mode")
        status = await session.request("authentication/status", {})
        if status.get("type") != "chat-gpt":
            raise RuntimeError("Read-only consultation requires a Codex ChatGPT account")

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
