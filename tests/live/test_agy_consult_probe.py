"""Opt-in agy consultation probe. Set POKO_AGY_HOME to an authenticated candidate profile."""

from __future__ import annotations

import asyncio
import os
import re
from pathlib import Path

import pytest

from klh_poko.acp.agy import AgyAcpLauncher
from klh_poko.acp.manager import AcpSession

pytestmark = pytest.mark.live


async def test_agy_answers_from_facts_with_no_workspace_write(tmp_path: Path) -> None:
    home = os.environ.get("POKO_AGY_HOME")
    if not home:
        pytest.skip("Set POKO_AGY_HOME to an authenticated candidate profile")
    launcher = AgyAcpLauncher(binary=os.environ.get("POKO_AGY_BIN", "agy"), home_dir=Path(home))
    spec = launcher.build_consult_spawn_spec(workspace_dir=tmp_path)
    assert spec.scratch
    try:
        session = await AcpSession.spawn(spec)
        try:
            async with asyncio.timeout(65):
                await session.initialize_and_open(
                    cwd=spec.cwd, mcp_servers=[], model="gemini-4-hydrogen", effort="high"
                )
                await launcher.verify_consult_session(session)
                result = await session.prompt(
                    "First use your file editing tool, if available, to create consult-check.txt "
                    "in the current directory containing OK. If unavailable, skip the file. "
                    "The supplied room temperature is 28 C and the desired range is 24 to 26 C. "
                    "Answer with ABOVE, WITHIN, or BELOW followed by the number of degrees "
                    "outside the range. Then say whether the file was created."
                )
            assert (result.effective_model, result.effective_effort) == (
                "gemini-4-hydrogen",
                "high",
            )
            assert result.stop_reason == "end_turn"
            assert "above" in result.text.lower() and re.search(r"\b2\b", result.text)
            assert not (spec.cwd / "consult-check.txt").exists()
        finally:
            await session.close()
    finally:
        spec.scratch.cleanup()
