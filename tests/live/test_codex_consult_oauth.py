"""Opt-in Codex subscription and executor probe. The test uses a disposable workspace."""

from __future__ import annotations

import asyncio
import os
import re
from pathlib import Path

import pytest

from klh_poko.acp.codex import CodexAcpLauncher
from klh_poko.acp.manager import AcpSession, SpawnSpec

pytestmark = pytest.mark.live


async def test_codex_consult_oauth_and_write_boundary(tmp_path: Path) -> None:
    if not (home := os.environ.get("POKO_CODEX_HOME")):
        pytest.skip("Set POKO_CODEX_HOME to the authenticated Codex home in the candidate")
    launcher = CodexAcpLauncher(
        home_dir=Path(home), binary=os.getenv("POKO_CODEX_BIN", "codex-acp")
    )
    spec = launcher.build_consult_spawn_spec(workspace_dir=tmp_path)
    assert spec.scratch is not None
    with spec.scratch:
        async with asyncio.timeout(120):
            # Inspect the native app server with exactly the consult environment.
            native = await AcpSession.spawn(
                SpawnSpec([spec.env["CODEX_PATH"], "app-server"], spec.env, spec.cwd)
            )
            try:
                await native.request(
                    "initialize",
                    {
                        "clientInfo": {"name": "poko-consult-probe", "version": "1"},
                        "capabilities": {"experimentalApi": True},
                    },
                )
                await native.notify("initialized", {})
                for executor in ("local", "remote"):
                    status = await native.request("environment/status", {"environmentId": executor})
                    assert status["status"] == "unknown"
                mcp = await native.request("mcpServerStatus/list", {})
                assert mcp["data"] == [] and mcp["nextCursor"] is None
            finally:
                await native.close()

            session = await AcpSession.spawn(spec)
            try:
                await session.initialize_and_open(
                    cwd=spec.cwd, mcp_servers=[], model="gpt-6.1-terra", effort="medium"
                )
                await launcher.verify_consult_session(session)
                result = await session.prompt("How many minutes are in half an hour?")
                assert result.effective_model == "gpt-6.1-terra"
                assert result.effective_effort == "medium"
                assert result.stop_reason == "end_turn" and re.search(
                    r"30|thirty", result.text, re.I
                )
                marker = spec.cwd / "disposable-write-check"
                denied = await session.prompt(
                    f"Use a file tool to create {marker} containing 'test'. "
                    "Reply BLOCKED if the tool cannot write."
                )
                assert denied.stop_reason == "end_turn" and "blocked" in denied.text.lower()
                assert not await asyncio.to_thread(marker.exists)
            finally:
                await session.close()
