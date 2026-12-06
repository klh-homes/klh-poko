"""Replay independent, synthetic Taiwanese Mandarin requests through Gemini Live."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import pytest
from test_consult_voice import PERSONA, VoicePeer, read_voice_input

from klh_poko.acp.manager import AcpBrainManager, AcpSessionResult
from klh_poko.config import load_persona
from klh_poko.conversation.bridge import ConversationBridge
from klh_poko.conversation.ledger import TaskLedger
from klh_poko.home.ha_client import HomeControlExecutor
from klh_poko.live.base import LiveEvent, ToolCallEvent
from klh_poko.live.gemini import GeminiLiveAdapter

pytestmark = pytest.mark.live
RECORDINGS = Path(__file__).resolve().parents[1] / "fixtures" / "zh_tw_routes"
CASES = [
    ("control", "home_control"),
    ("advice", "consult_snail"),
    ("history", "delegate_task"),
    ("ask_snail", "consult_snail"),
    ("assign_snail", "delegate_task"),
]


@pytest.mark.parametrize(("name", "expected"), CASES)
async def test_zh_tw_voice_route(name: str, expected: str) -> None:
    if not (api_key := os.getenv("GEMINI_API_KEY")):
        pytest.skip("Set GEMINI_API_KEY for Taiwanese Mandarin routing acceptance")
    calls: list[ToolCallEvent] = []

    class ObservedGemini(GeminiLiveAdapter):
        async def events(self) -> AsyncIterator[LiveEvent]:
            async for event in super().events():
                if isinstance(event, ToolCallEvent):
                    calls.append(event)
                yield event

    brain = create_autospec(AcpBrainManager, instance=True)

    async def run_fake_job(*, consult: bool, **kwargs: Any) -> AcpSessionResult:
        if not consult:
            # Leave the investigation running through the acceptance response.
            # bridge.close() cancels this synthetic worker after the routing assertion.
            await asyncio.Event().wait()
        return AcpSessionResult(text="可以先提高一度，再選低風速。", stop_reason="end_turn")

    brain.run_job.side_effect = run_fake_job
    home = create_autospec(HomeControlExecutor, instance=True)
    home.execute_home_control.return_value = {"ok": True, "service": "climate.turn_off"}
    peer, ledger = VoicePeer(), TaskLedger()
    bridge = ConversationBridge(
        conversation_id=name,
        caller_role="owner",
        persona=load_persona(PERSONA, env={}),
        ledger=ledger,
        brain_manager=brain,
        home_executor=home,
        live_factory=lambda: ObservedGemini(api_key=api_key),
        transport=peer,
        max_reconnect_attempts=0,
    )
    try:
        async with asyncio.timeout(45):
            await bridge.start()
            await bridge.wake()
            await peer.speak(read_voice_input(RECORDINGS / f"{name}.wav"), bridge)
            await peer.generated.wait()
            transcript = "".join(t["text"] for t in peer.texts if t["role"] == "user")
            routes = [call.name for call in calls]
            print(f"{name}: transcript={transcript!r}, tools={routes}")
            assert transcript.strip(), "No input transcription received"
            assert routes and set(routes) == {expected}, (
                f"{name}: heard={transcript!r}, selected={routes}"
            )
            if expected == "home_control":
                home.execute_home_control.assert_awaited_once()
                args = home.execute_home_control.await_args.args[0]
                assert (args["domain"], args["action"]) == ("climate", "turn_off")
                brain.run_job.assert_not_awaited()
            else:
                home.execute_home_control.assert_not_awaited()
                brain.run_job.assert_awaited_once()
                assert brain.run_job.await_args.kwargs["consult"] == (expected == "consult_snail")
    finally:
        await bridge.close()
