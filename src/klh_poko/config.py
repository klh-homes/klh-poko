"""Server settings, persona loader, and runtime workspace view builder."""

from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

_ENV_VAR_RE = re.compile(r"\$\{([A-Z0-9_]+)\}")


class OpenAILiveConfig(BaseModel):
    model: str = "gpt-live-1.1"
    voice: str = "marin"


class LiveConfig(BaseModel):
    provider: Literal["gemini", "openai"] = "gemini"
    model: str = "gemini-4-live"
    voice: str = "Aoede"
    thinking_level: Literal["MINIMAL", "LOW", "MEDIUM", "HIGH"] = "MINIMAL"
    idle_timeout_seconds: float = 30.0
    enable_context_compression: bool = True
    enable_session_resumption: bool = True
    openai: OpenAILiveConfig = Field(default_factory=OpenAILiveConfig)


class CodexBrainConfig(BaseModel):
    default_model: str = "gpt-6.1-terra"
    default_effort: str = "medium"


class BrainConfig(BaseModel):
    default_adapter: Literal["agy", "codex"] = "agy"
    default_model: str = "gemini-4-hydrogen"
    default_effort: str = "high"
    permission_timeout_seconds: float = 5.0
    max_concurrent_jobs: int = 4
    consult_inline_wait_seconds: float = Field(default=12.0, gt=0, allow_inf_nan=False)
    codex: CodexBrainConfig = Field(default_factory=CodexBrainConfig)

    def defaults_for(self, adapter: Literal["agy", "codex"]) -> tuple[str, str]:
        defaults = self.codex if adapter == "codex" else self
        return defaults.default_model, defaults.default_effort


class HomeConfig(BaseModel):
    mode: Literal["assist_mcp", "rest"] = "assist_mcp"
    mcp_path: str = "/api/mcp/assist"
    satellite_areas: dict[str, str] = Field(default_factory=dict)
    allowlisted_domains: list[str] = Field(
        default_factory=lambda: ["light", "switch", "scene", "climate", "media_player"]
    )
    allowlisted_entities: list[str] = Field(default_factory=list)


class PermissionsConfig(BaseModel):
    guest_can_delegate: bool = True
    guest_allowlisted_domains: list[str] = Field(
        default_factory=lambda: ["light", "scene", "climate", "media_player"]
    )


class McpServerEntry(BaseModel):
    transport: Literal["http", "stdio"] = "http"
    url: str | None = None
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    headers: dict[str, str] = Field(default_factory=dict)
    env: dict[str, str] = Field(default_factory=dict)
    enabled: bool = True
    required_headers: list[str] = Field(default_factory=list)


class PersonaConfig(BaseModel):
    name: str = "Poko"
    wake_word: str = "Hey Poko"
    language: str = "zh-TW"
    live: LiveConfig = Field(default_factory=LiveConfig)
    brain: BrainConfig = Field(default_factory=BrainConfig)
    home: HomeConfig = Field(default_factory=HomeConfig)
    permissions: PermissionsConfig = Field(default_factory=PermissionsConfig)


class LoadedPersona(BaseModel):
    root_dir: Path
    config: PersonaConfig
    soul_md: str
    agents_md: str
    mcp_servers: dict[str, McpServerEntry] = Field(default_factory=dict)
    skills_dir: Path | None = None

    def build_live_system_instruction(self) -> str:
        """Concise voice instruction for the fast Live model."""
        parts = [
            f"You are {self.config.name} (wake word: {self.config.wake_word}).",
            self.soul_md.strip(),
        ]
        return "\n\n".join(p for p in parts if p)

    def build_brain_preamble(self) -> str:
        """Instructions for the ACP agent executing an assigned task."""
        return self.agents_md.strip()

    def enabled_mcp_servers(self) -> dict[str, McpServerEntry]:
        return {
            name: entry
            for name, entry in self.mcp_servers.items()
            if entry.enabled
            and all(entry.headers.get(key) for key in entry.required_headers)
            and (
                (entry.transport == "http" and bool(entry.url and entry.url.strip()))
                or (entry.transport == "stdio" and bool(entry.command and entry.command.strip()))
            )
        }


class ServerSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    poko_host: str = "0.0.0.0"
    poko_port: int = 8765
    poko_persona_dir: Path = Path("./persona")
    poko_state_dir: Path = Path("./state")
    poko_workspace_runtime_dir: Path | None = None
    poko_web_dir: Path | None = None

    poko_owner_token: str = ""
    poko_satellite_token: str = ""
    poko_satellite_role: Literal["owner", "guest"] = "owner"
    poko_insecure_dev_mode: bool = False
    poko_allowed_origins: list[str] = Field(default_factory=list)
    poko_wake_window_ms: int = Field(default=180, ge=0, le=1000)

    gemini_api_key: str = Field(default="", repr=False)
    gemini_secondary_api_key: str = Field(default="", repr=False)
    openai_api_key: str = ""

    poko_brain_adapter: Literal["agy", "codex"] | None = None
    poko_agy_bin: str = "agy"
    poko_agy_home: Path | None = None
    poko_codex_bin: str = "codex-acp"
    poko_codex_home: Path | None = None

    ha_url: str = ""
    ha_token: str = ""
    ha_mcp_url: str = ""
    ha_mcp_token: str = ""
    hindsight_mcp_url: str = ""
    hindsight_mcp_token: str = Field(default="", repr=False)

    def build_persona_env(self) -> dict[str, str]:
        """Build persona interpolation env using ``ServerSettings`` as the single source."""
        merged = dict(os.environ)
        for key, value in (
            ("HA_URL", self.ha_url),
            ("HA_TOKEN", self.ha_token),
            ("HA_MCP_URL", self.ha_mcp_url),
            ("HA_MCP_TOKEN", self.ha_mcp_token),
            ("HINDSIGHT_MCP_URL", self.hindsight_mcp_url),
            ("HINDSIGHT_MCP_TOKEN", self.hindsight_mcp_token),
        ):
            if value:
                merged[key] = value
            else:
                merged.pop(key, None)
        return merged

    @property
    def resolved_workspace_dir(self) -> Path:
        return self.poko_workspace_runtime_dir or (self.poko_state_dir / "workspace")

    @property
    def resolved_agy_home(self) -> Path:
        return self.poko_agy_home or (self.poko_state_dir / "agy-home")

    @property
    def resolved_codex_home(self) -> Path:
        return self.poko_codex_home or (self.poko_state_dir / "codex-home")


def _interpolate_env(value: Any, env: dict[str, str]) -> Any:
    if isinstance(value, str):
        return _ENV_VAR_RE.sub(lambda m: env.get(m.group(1), ""), value)
    if isinstance(value, list):
        return [_interpolate_env(item, env) for item in value]
    if isinstance(value, dict):
        return {k: _interpolate_env(v, env) for k, v in value.items()}
    return value


def _interpolate_headers(raw_headers: dict[str, Any], env: dict[str, str]) -> dict[str, str]:
    """Interpolate header templates and omit headers whose referenced env vars are empty."""
    resolved: dict[str, str] = {}
    for key, val in raw_headers.items():
        if not isinstance(val, str):
            continue
        referenced = _ENV_VAR_RE.findall(val)
        if referenced and any(not env.get(var, "").strip() for var in referenced):
            continue
        interpolated = _ENV_VAR_RE.sub(lambda m: env.get(m.group(1), ""), val).strip()
        if interpolated:
            resolved[str(key)] = interpolated
    return resolved


def load_persona(
    persona_dir: Path,
    *,
    env: dict[str, str] | None = None,
) -> LoadedPersona:
    """Load persona.yaml, SOUL.md, AGENTS.md, mcp.json, and skills/ from a read-only dir."""
    root = persona_dir.resolve()
    effective_env = dict(os.environ) if env is None else env

    yaml_path = root / "persona.yaml"
    raw_yaml: dict[str, Any] = {}
    if yaml_path.exists():
        loaded = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            raw_yaml = loaded
    config = PersonaConfig.model_validate(raw_yaml)

    soul_path = root / "SOUL.md"
    soul_md = soul_path.read_text(encoding="utf-8") if soul_path.exists() else ""

    agents_path = root / "AGENTS.md"
    agents_md = agents_path.read_text(encoding="utf-8") if agents_path.exists() else ""

    mcp_servers: dict[str, McpServerEntry] = {}
    mcp_path = root / "mcp.json"
    if mcp_path.exists():
        raw_mcp = json.loads(mcp_path.read_text(encoding="utf-8"))
        raw_servers = raw_mcp.get("mcpServers", {})
        if isinstance(raw_servers, dict):
            for name, raw_entry in raw_servers.items():
                if not isinstance(raw_entry, dict):
                    continue
                entry_copy = dict(raw_entry)
                raw_headers = entry_copy.pop("headers", None)
                interpolated = _interpolate_env(entry_copy, effective_env)
                if isinstance(raw_headers, dict):
                    interpolated["headers"] = _interpolate_headers(raw_headers, effective_env)
                mcp_servers[name] = McpServerEntry.model_validate(interpolated)

    skills_candidate = root / "skills"
    skills_dir = skills_candidate if skills_candidate.is_dir() else None

    return LoadedPersona(
        root_dir=root,
        config=config,
        soul_md=soul_md,
        agents_md=agents_md,
        mcp_servers=mcp_servers,
        skills_dir=skills_dir,
    )


def build_workspace_view(persona: LoadedPersona, target_dir: Path) -> Path:
    """Materialize a clean runtime workspace view for ACP CLIs.

    Produces the ACP agent's root ``AGENTS.md`` and ``.agents/skills/``
    without ever writing into the read-only persona source directory.
    """
    workspace = target_dir.resolve()
    workspace.mkdir(parents=True, exist_ok=True)

    effective_agents = persona.build_brain_preamble()
    (workspace / "AGENTS.md").write_text(effective_agents + "\n", encoding="utf-8")

    agents_skills_dir = workspace / ".agents" / "skills"
    if agents_skills_dir.exists() or agents_skills_dir.is_symlink():
        if agents_skills_dir.is_symlink() or agents_skills_dir.is_file():
            agents_skills_dir.unlink()
        else:
            shutil.rmtree(agents_skills_dir)

    if persona.skills_dir is not None:
        agents_skills_dir.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(persona.skills_dir, agents_skills_dir)

    return workspace
