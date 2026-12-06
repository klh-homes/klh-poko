"""Consult and execution jobs must never borrow each other's process or tools."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

from klh_poko.acp.manager import AcpBrainManager, AcpLauncher, FollowUpSessions, SpawnSpec
from klh_poko.config import McpServerEntry

FAKE_AGENT = Path(__file__).resolve().parents[1] / "fixtures" / "fake_acp_agent.py"


class ScriptedLauncher(AcpLauncher):
    @property
    def adapter_id(self) -> str:
        return "test"

    def build_spawn_spec(self, *, workspace_dir: Path, mcp_servers: dict) -> SpawnSpec:
        return SpawnSpec([sys.executable, str(FAKE_AGENT)], {}, workspace_dir)

    def translate_mcp_servers(self, mcp_servers: dict) -> list[dict[str, Any]]:
        return [
            {"name": name, "url": entry.url, "type": "http"} for name, entry in mcp_servers.items()
        ]


class ScriptedConsultLauncher(ScriptedLauncher):
    def build_consult_spawn_spec(self, *, workspace_dir: Path) -> SpawnSpec:
        return SpawnSpec([sys.executable, str(FAKE_AGENT)], {}, workspace_dir)


async def test_missing_consult_enforcement_rejects_before_session_ready(tmp_path: Path) -> None:
    manager = AcpBrainManager(
        launchers={"test": ScriptedLauncher()}, workspace_dir=tmp_path, mcp_servers={}
    )
    observations: list[bool] = []
    with pytest.raises(RuntimeError, match="Read-only consultation unavailable"):
        await manager.run_job(
            job_id="q",
            adapter="test",
            prompt="facts",
            consult=True,
            on_session_ready=observations.append,
        )
    assert observations == []
    assert manager.active_job_ids == []


async def test_consult_session_reuse_and_tool_boundary(tmp_path: Path) -> None:
    (tmp_path / "AGENTS.md").write_text("Full execution skills.")
    cache = FollowUpSessions()
    manager = AcpBrainManager(
        launchers={"test": ScriptedConsultLauncher()},
        workspace_dir=tmp_path,
        mcp_servers={"household": McpServerEntry(url="http://household.invalid")},
    )
    observations: list[bool] = []

    async def job(key: str, parent: str | None, consult: bool) -> str:
        result = await manager.run_job(
            job_id=key,
            parent_job_id=parent,
            adapter="test",
            prompt="facts",
            consult=consult,
            follow_ups=cache,
            on_session_ready=observations.append,
        )
        return result.text

    try:
        normal = await job("a", None, False)
        assert "mcp=1" in normal and "Follow workspace" in normal
        consult = await job("b", "a", True)
        assert "mcp=0 echo=facts" in consult
        assert "mcp=0 echo=facts" in await job("c", "b", True)
        assert "mcp=1" in await job("d", "c", False)
        assert observations == [False, False, True, False]
    finally:
        await cache.close()


@pytest.mark.parametrize(
    ("consult", "expected"),
    [(True, "Try 26 degrees."), (False, "I will check. Try 26 degrees.")],
)
async def test_consult_returns_final_message_with_all_its_chunks(
    tmp_path: Path, consult: bool, expected: str
) -> None:
    manager = AcpBrainManager(
        launchers={"test": ScriptedConsultLauncher()}, workspace_dir=tmp_path, mcp_servers={}
    )
    result = await manager.run_job(
        job_id="message", adapter="test", consult=consult, prompt="MODE:MESSAGES"
    )
    assert result.text == expected
