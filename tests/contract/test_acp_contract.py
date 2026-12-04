"""L2 Contract tests against a real child process speaking ACP JSON-RPC 2.0."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

import pytest

from klh_poko.acp.agy import AgyAcpLauncher
from klh_poko.acp.codex import CodexAcpLauncher
from klh_poko.acp.manager import AcpBrainManager, AcpLauncher, SpawnSpec
from klh_poko.config import McpServerEntry

FAKE_AGENT_SCRIPT = Path(__file__).resolve().parents[1] / "fixtures" / "fake_acp_agent.py"


class _FakeLauncher(AcpLauncher):
    def __init__(self, adapter_id: str, effort_id: str) -> None:
        self._id = adapter_id
        self._effort_id = effort_id

    @property
    def adapter_id(self) -> str:
        return self._id

    def build_spawn_spec(
        self,
        *,
        workspace_dir: Path,
        mcp_servers: dict[str, McpServerEntry],
    ) -> SpawnSpec:
        return SpawnSpec(
            command=[sys.executable, "-u", str(FAKE_AGENT_SCRIPT), self._effort_id],
            env={"PATH": ""},
            cwd=workspace_dir,
        )

    def translate_mcp_servers(
        self,
        mcp_servers: dict[str, McpServerEntry],
    ) -> list[dict[str, Any]]:
        return [
            {"type": "http", "name": name, "url": entry.url}
            for name, entry in mcp_servers.items()
            if entry.enabled and entry.url
        ]


async def test_acp_dynamic_config_discovery_model_then_effort(tmp_path: Path) -> None:
    """Changing model to gemini-4-hydrogen unlocks xhigh effort; verify model-first flow."""
    mcp = {
        "ha-mcp": McpServerEntry(
            transport="http",
            url="http://ha-mcp.local/mcp",
            enabled=True,
        )
    }
    mgr = AcpBrainManager(
        launchers={
            "agy": _FakeLauncher("agy", "thought_level"),
            "codex": _FakeLauncher("codex", "reasoning_effort"),
        },
        workspace_dir=tmp_path,
        mcp_servers=mcp,
    )

    res_agy = await mgr.run_job(
        job_id="j1",
        adapter="agy",
        prompt="check living room",
        model="gemini-4-hydrogen",
        effort="xhigh",
    )
    assert res_agy.effective_model == "gemini-4-hydrogen"
    assert res_agy.effective_effort == "xhigh"
    assert "model=gemini-4-hydrogen effort=xhigh mcp=1" in res_agy.text

    res_codex = await mgr.run_job(
        job_id="j2",
        adapter="codex",
        prompt="summarize status",
        model="gpt-6.2-astra",
        effort="medium",
    )
    assert res_codex.effective_model == "gpt-6.2-astra"
    assert res_codex.effective_effort == "medium"


async def test_acp_per_job_cancellation_preserves_other_concurrent_job(tmp_path: Path) -> None:
    mgr = AcpBrainManager(
        launchers={"agy": _FakeLauncher("agy", "thought_level")},
        workspace_dir=tmp_path,
        mcp_servers={},
    )

    started_cancel = asyncio.Event()
    started_keep = asyncio.Event()

    t_cancel = asyncio.create_task(
        mgr.run_job(
            job_id="j-cancel",
            adapter="agy",
            prompt="MODE:SLOW task A",
            on_chunk=lambda _: started_cancel.set(),
        )
    )
    t_keep = asyncio.create_task(
        mgr.run_job(
            job_id="j-keep",
            adapter="agy",
            prompt="MODE:SLOW task B",
            on_chunk=lambda _: started_keep.set(),
        )
    )

    # Wait until both prompts are actively streaming mid-turn.
    await asyncio.wait_for(asyncio.gather(started_cancel.wait(), started_keep.wait()), timeout=5.0)

    await mgr.cancel_job("j-cancel")
    res_cancel, res_keep = await asyncio.gather(t_cancel, t_keep)
    assert res_cancel.stop_reason == "cancelled"
    assert res_keep.stop_reason == "end_turn"
    assert "done" in res_keep.text


async def test_acp_unattended_permission_request_auto_denies_cleanly(tmp_path: Path) -> None:
    mgr = AcpBrainManager(
        launchers={"agy": _FakeLauncher("agy", "thought_level")},
        workspace_dir=tmp_path,
        mcp_servers={},
    )
    res = await mgr.run_job(job_id="j-perm", adapter="agy", prompt="MODE:PERMISSION")
    assert res.permission_denials == ["dangerous_shell_command"]
    assert "permission_outcome=selected:reject-1" in res.text


async def test_acp_subprocess_crash_surfaces_cleanly(tmp_path: Path) -> None:
    mgr = AcpBrainManager(
        launchers={"agy": _FakeLauncher("agy", "thought_level")},
        workspace_dir=tmp_path,
        mcp_servers={},
    )
    with pytest.raises(RuntimeError, match="exited unexpectedly"):
        await mgr.run_job(job_id="j-crash", adapter="agy", prompt="MODE:CRASH")
    assert mgr.active_job_ids == []


def test_real_launcher_spawn_specs_isolate_home_and_http_mcp_flag(tmp_path: Path) -> None:
    mcp = {
        "ha-mcp": McpServerEntry(
            transport="http",
            url="http://ha-mcp.local/mcp",
            headers={"Authorization": "Bearer tok"},
            enabled=True,
        )
    }
    agy = AgyAcpLauncher(binary="agy", home_dir=tmp_path / "agy-home")
    spec_agy = agy.build_spawn_spec(workspace_dir=tmp_path / "ws", mcp_servers=mcp)
    assert spec_agy.command == ["agy", "acp", "--process-per-session"]
    assert spec_agy.env["HOME"] == str((tmp_path / "agy-home").resolve())

    codex = CodexAcpLauncher(
        binary="codex-acp",
        home_dir=tmp_path / "codex-home",
        openai_api_key="sk-test",
    )
    spec_codex = codex.build_spawn_spec(workspace_dir=tmp_path / "ws", mcp_servers=mcp)
    assert spec_codex.command == ["codex-acp"]
    assert spec_codex.env["HOME"] == str((tmp_path / "codex-home").resolve())
    assert spec_codex.env["OPENAI_API_KEY"] == "sk-test"
