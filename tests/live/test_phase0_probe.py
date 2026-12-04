"""L4 Opt-in Phase 0 live runtime probe (excluded by default; run with `-m live -o addopts=''`).

Verifies real CLI availability, advertised ACP ``configOptions`` (model & effort IDs),
and bounded-cost Gemini 4 Live connectivity with strict deadlines and cleanup.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import time
from pathlib import Path

import pytest

from klh_poko.acp.agy import AgyAcpLauncher
from klh_poko.acp.codex import CodexAcpLauncher
from klh_poko.acp.manager import (
    EFFORT_OPTION_IDS,
    MODEL_OPTION_IDS,
    AcpSession,
    find_config_option,
)
from klh_poko.live.base import AudioDeltaEvent, LiveSessionConfig
from klh_poko.live.gemini import GeminiLiveAdapter

pytestmark = pytest.mark.live
PROBE_TIMEOUT_SECONDS = 20.0


async def test_probe_agy_acp_config_options(tmp_path: Path) -> None:
    agy_bin = os.environ.get("POKO_AGY_BIN", "agy")
    if shutil.which(agy_bin) is None:
        pytest.skip(f"'{agy_bin}' binary not found on PATH")

    home_dir = Path(os.environ.get("POKO_AGY_HOME", str(tmp_path / "agy-home")))
    launcher = AgyAcpLauncher(binary=agy_bin, home_dir=home_dir)
    spec = launcher.build_spawn_spec(workspace_dir=tmp_path, mcp_servers={})
    session = await asyncio.wait_for(AcpSession.spawn(spec), timeout=PROBE_TIMEOUT_SECONDS)
    try:
        options = await asyncio.wait_for(
            session.initialize_and_open(cwd=tmp_path, mcp_servers=[]),
            timeout=PROBE_TIMEOUT_SECONDS,
        )
        print("\n[PROBE agy acp] advertised configOptions:", options)
        assert session.session_id
        model_opt = find_config_option(
            options, preferred_ids=MODEL_OPTION_IDS, categories=("model",)
        )
        effort_opt = find_config_option(
            options,
            preferred_ids=EFFORT_OPTION_IDS,
            categories=("thought_level", "reasoning_effort", "effort"),
        )
        assert model_opt is not None, f"agy acp advertised no model option: {options}"
        assert effort_opt is not None, f"agy acp advertised no effort option: {options}"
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
    session = await asyncio.wait_for(AcpSession.spawn(spec), timeout=PROBE_TIMEOUT_SECONDS)
    try:
        options = await asyncio.wait_for(
            session.initialize_and_open(cwd=tmp_path, mcp_servers=[]),
            timeout=PROBE_TIMEOUT_SECONDS,
        )
        print("\n[PROBE codex-acp] advertised configOptions:", options)
        assert session.session_id
        model_opt = find_config_option(
            options, preferred_ids=MODEL_OPTION_IDS, categories=("model",)
        )
        effort_opt = find_config_option(
            options,
            preferred_ids=EFFORT_OPTION_IDS,
            categories=("thought_level", "reasoning_effort", "effort"),
        )
        assert model_opt is not None, f"codex-acp advertised no model option: {options}"
        assert effort_opt is not None, f"codex-acp advertised no effort option: {options}"
    finally:
        await session.close()


async def test_probe_gemini_4_live_handshake() -> None:
    api_key = os.environ.get("GEMINI_API_KEY", "")
    if not api_key:
        pytest.skip("GEMINI_API_KEY not set")

    adapter = GeminiLiveAdapter(api_key=api_key)
    t0 = time.monotonic()
    await asyncio.wait_for(
        adapter.connect(
            LiveSessionConfig(
                model="gemini-4-live",
                voice="Aoede",
                system_instruction="You are Poko. Reply in one short sentence.",
                thinking_level="MINIMAL",
            )
        ),
        timeout=PROBE_TIMEOUT_SECONDS,
    )
    try:
        await asyncio.wait_for(
            adapter.send_text_context("Say hi in three words."),
            timeout=PROBE_TIMEOUT_SECONDS,
        )

        async def _wait_first_audio() -> float:
            async for ev in adapter.events():
                if isinstance(ev, AudioDeltaEvent):
                    return (time.monotonic() - t0) * 1000.0
            raise AssertionError("Gemini Live stream closed before yielding audio")

        first_audio_ms = await asyncio.wait_for(_wait_first_audio(), timeout=PROBE_TIMEOUT_SECONDS)
        print(f"\n[PROBE gemini-4-live] TTFA = {first_audio_ms:.1f} ms")
        assert first_audio_ms > 0.0
    finally:
        await adapter.close()
