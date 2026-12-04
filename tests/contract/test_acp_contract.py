"""L2 Contract tests against a real child process speaking ACP JSON-RPC 2.0."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

import pytest

from klh_poko.acp.agy import AgyAcpLauncher
from klh_poko.acp.codex import CodexAcpLauncher
from klh_poko.acp.manager import (
    AcpBrainManager,
    AcpLauncher,
    AcpSession,
    FollowUpSessions,
    SpawnSpec,
)
from klh_poko.config import McpServerEntry

FAKE_AGENT_SCRIPT = Path(__file__).resolve().parents[1] / "fixtures" / "fake_acp_agent.py"


class _FakeLauncher(AcpLauncher):
    def __init__(self, adapter_id: str, effort_id: str, behavior: str = "normal") -> None:
        self._id = adapter_id
        self._effort_id = effort_id
        self._behavior = behavior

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
            command=[
                sys.executable,
                "-u",
                str(FAKE_AGENT_SCRIPT),
                self._effort_id,
                self._behavior,
            ],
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


async def test_acp_strict_option_verification_rejects_missing_or_unconfirmed_overrides(
    tmp_path: Path,
) -> None:
    mgr_none = AcpBrainManager(
        launchers={"agy": _FakeLauncher("agy", "thought_level", behavior="no_options")},
        workspace_dir=tmp_path,
        mcp_servers={},
    )
    with pytest.raises(ValueError, match="did not advertise a model option"):
        await mgr_none.run_job(
            job_id="j-no-opt",
            adapter="agy",
            prompt="hello",
            model="gemini-4-hydrogen",
        )

    mgr_ignore = AcpBrainManager(
        launchers={"agy": _FakeLauncher("agy", "thought_level", behavior="ignore_set")},
        workspace_dir=tmp_path,
        mcp_servers={},
    )
    with pytest.raises(RuntimeError, match="failed to confirm requested model"):
        await mgr_ignore.run_job(
            job_id="j-unconfirmed",
            adapter="agy",
            prompt="hello",
            model="gemini-4-hydrogen",
        )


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

    await asyncio.wait_for(asyncio.gather(started_cancel.wait(), started_keep.wait()), timeout=5.0)

    await mgr.cancel_job("j-cancel")
    res_cancel, res_keep = await asyncio.gather(t_cancel, t_keep)
    assert res_cancel.stop_reason == "cancelled"
    assert res_keep.stop_reason == "end_turn"
    assert "done" in res_keep.text


async def test_acp_cancellation_during_spawn_aborts_before_prompt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mgr = AcpBrainManager(
        launchers={"agy": _FakeLauncher("agy", "thought_level")},
        workspace_dir=tmp_path,
        mcp_servers={},
    )

    spawn_entered = asyncio.Event()
    release_spawn = asyncio.Event()
    real_spawn = AcpSession.spawn

    async def slow_spawn(spec: SpawnSpec, **kwargs: Any) -> AcpSession:
        spawn_entered.set()
        await release_spawn.wait()
        return await real_spawn(spec, **kwargs)

    monkeypatch.setattr(
        AcpSession, "spawn", classmethod(lambda cls, spec, **kw: slow_spawn(spec, **kw))
    )

    job_task = asyncio.create_task(
        mgr.run_job(job_id="j-race", adapter="agy", prompt="should never execute")
    )
    await asyncio.wait_for(spawn_entered.wait(), timeout=2.0)

    # Cancel while subprocess is still spawning.
    await mgr.cancel_job("j-race")
    release_spawn.set()

    res = await asyncio.wait_for(job_task, timeout=5.0)
    assert res.stop_reason == "cancelled"
    assert res.text == ""
    assert mgr.active_job_ids == []


async def test_acp_noisy_stderr_and_large_stdout_do_not_deadlock(tmp_path: Path) -> None:
    mgr = AcpBrainManager(
        launchers={"agy": _FakeLauncher("agy", "thought_level")},
        workspace_dir=tmp_path,
        mcp_servers={},
    )
    res_stderr = await asyncio.wait_for(
        mgr.run_job(job_id="j-stderr", adapter="agy", prompt="MODE:NOISY_STDERR"),
        timeout=5.0,
    )
    assert res_stderr.text == "survived-noisy-stderr"

    res_large = await asyncio.wait_for(
        mgr.run_job(job_id="j-large", adapter="agy", prompt="MODE:LARGE_STDOUT"),
        timeout=5.0,
    )
    assert len(res_large.text) == 131_072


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


async def test_acp_request_after_stdout_eof_rejects_immediately(tmp_path: Path) -> None:
    spec = SpawnSpec(
        command=[
            sys.executable,
            "-c",
            "import os, time; os.close(1); time.sleep(5)",
        ],
        env={"PATH": ""},
        cwd=tmp_path,
    )
    session = await AcpSession.spawn(spec)
    try:
        # Wait briefly for reader loop to observe stdout EOF while child still lives.
        for _ in range(100):
            if session._terminal_error is not None:
                break
            await asyncio.sleep(0.01)
        assert session._terminal_error is not None

        with pytest.raises(RuntimeError, match="exited unexpectedly"):
            await asyncio.wait_for(
                session.request("initialize", {"protocolVersion": 1}),
                timeout=1.0,
            )
    finally:
        await session.close()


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


@pytest.mark.parametrize("use_uvloop", [False, True], ids=["asyncio", "uvloop"])
def test_acp_child_trace_is_private_with_permissive_parent_umask(
    tmp_path: Path, use_uvloop: bool
) -> None:
    # Simulate a CLI recording its session/new payload, irrespective of the service's umask.
    import os
    import stat

    trace = tmp_path / "trace"
    spec = SpawnSpec(
        command=[sys.executable, "-c", "from pathlib import Path; Path('trace').write_text('MCP')"],
        env={},
        cwd=tmp_path,
    )

    async def check_trace() -> None:
        session = await AcpSession.spawn(spec)
        try:
            await asyncio.wait_for(session._proc.wait(), timeout=2)
            assert stat.S_IMODE(trace.stat().st_mode) == 0o600
        finally:
            await session.close()

    loop_factory = pytest.importorskip("uvloop").new_event_loop if use_uvloop else None
    original = os.umask(0o022)
    try:
        asyncio.run(check_trace(), loop_factory=loop_factory)
    finally:
        os.umask(original)


async def test_follow_up_session_claim_expiry_and_settings(tmp_path: Path, monkeypatch) -> None:
    now = 0.0
    cache = FollowUpSessions(lambda: now)
    launcher = _FakeLauncher("agy", "thought_level")
    manager = AcpBrainManager(launchers={"agy": launcher}, workspace_dir=tmp_path, mcp_servers={})
    spawned: list[AcpSession] = []
    original = AcpSession.spawn

    async def track_spawn(*args, **kwargs):
        session = await original(*args, **kwargs)
        spawned.append(session)
        return session

    monkeypatch.setattr(AcpSession, "spawn", track_spawn)

    async def job(
        job_id: str, parent: str | None = None, effort: str = "medium", prompt: str = "hello"
    ) -> None:
        await manager.run_job(
            job_id=job_id,
            parent_job_id=parent,
            adapter="agy",
            effort=effort,
            prompt=prompt,
            follow_ups=cache,
        )

    try:
        await job("first")
        await job("related", "first")
        assert len(spawned) == 1
        await job("independent")
        assert len(spawned) == 2 and not spawned[0].reusable
        await job("other-model-settings", "independent", effort="low")
        assert len(spawned) == 3
        now += 121
        await cache.expire()
        assert not spawned[-1].reusable
        await job("expired", "other-model-settings", effort="low")
        assert len(spawned) == 4

        # One caller can take the parent session. Parallel follow-ups never share its IO.
        active = asyncio.create_task(job("active", "expired", effort="low", prompt="MODE:SLOW"))
        await asyncio.sleep(0)
        await job("parallel", "expired", effort="low")
        assert len(spawned) == 5
        await cache.close()
        await active
        assert all(not session.reusable for session in spawned)
    finally:
        await cache.close()
