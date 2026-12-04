"""L4 Opt-in Phase 0 live runtime probe (excluded from CI; run with `pytest -m live -s`).

Verifies real CLI availability, advertised ACP ``configOptions`` (model & effort IDs),
and bounded-cost Gemini 4 Live connectivity when credentials/binaries are present.
"""

from __future__ import annotations

import os
import shutil
import time
from pathlib import Path

import pytest

from klh_poko.acp.agy import AgyAcpLauncher
from klh_poko.acp.codex import CodexAcpLauncher
from klh_poko.acp.manager import AcpSession
from klh_poko.live.base import LiveSessionConfig
from klh_poko.live.gemini import GeminiLiveAdapter

pytestmark = pytest.mark.live


async def test_probe_agy_acp_config_options(tmp_path: Path) -> None:
    agy_bin = os.environ.get("POKO_AGY_BIN", "agy")
    if shutil.which(agy_bin) is None:
        pytest.skip(f"'{agy_bin}' binary not found on PATH")

    home_dir = Path(os.environ.get("POKO_AGY_HOME", str(tmp_path / "agy-home")))
    launcher = AgyAcpLauncher(binary=agy_bin, home_dir=home_dir)
    spec = launcher.build_spawn_spec(workspace_dir=tmp_path, mcp_servers={})
    session = await AcpSession.spawn(spec)
    try:
        options = await session.initialize_and_open(cwd=tmp_path, mcp_servers=[])
        print("\n[PROBE agy acp] advertised configOptions:", options)
        assert session.session_id
    finally:
        await session.close()


async def test_probe_codex_acp_config_options(tmp_path: Path) -> None:
    codex_bin = os.environ.get("POKO_CODEX_BIN", "codex-acp")
    if shutil.which(codex_bin) is None:
        pytest.skip(f"'{codex_bin}' binary not found on PATH")

    home_dir = Path(os.environ.get("POKO_CODEX_HOME", str(tmp_path / "codex-home")))
    launcher = CodexAcpLauncher(
        binary=codex_bin,
        home_dir=home_dir,
        openai_api_key=os.environ.get("OPENAI_API_KEY", ""),
    )
    spec = launcher.build_spawn_spec(workspace_dir=tmp_path, mcp_servers={})
    session = await AcpSession.spawn(spec)
    try:
        options = await session.initialize_and_open(cwd=tmp_path, mcp_servers=[])
        print("\n[PROBE codex-acp] advertised configOptions:", options)
        assert session.session_id
    finally:
        await session.close()


async def test_probe_gemini_4_live_handshake() -> None:
    api_key = os.environ.get("GEMINI_API_KEY", "")
    if not api_key:
        pytest.skip("GEMINI_API_KEY not set")

    adapter = GeminiLiveAdapter(api_key=api_key)
    t0 = time.monotonic()
    await adapter.connect(
        LiveSessionConfig(
            model="gemini-4-live",
            voice="Aoede",
            system_instruction="You are Poko. Reply in one short sentence.",
            thinking_level="MINIMAL",
        )
    )
    try:
        await adapter.send_text_context("Say hi in three words.")
        first_audio_ms: float | None = None
        async for ev in adapter.events():
            if hasattr(ev, "pcm24k") and first_audio_ms is None:
                first_audio_ms = (time.monotonic() - t0) * 1000.0
                print(f"\n[PROBE gemini-4-live] TTFA = {first_audio_ms:.1f} ms")
                break
        assert first_audio_ms is not None
    finally:
        await adapter.close()
