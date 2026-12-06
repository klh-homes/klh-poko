"""Opt-in Gemini Live voice acceptance through the candidate bridge and simulated playout.

Set GEMINI_API_KEY and POKO_CONSULT_VOICE_DIR, then run
`uv run pytest -m live -o addopts='' -s tests/live/test_consult_voice.py`.
Provide three mono 16 kHz PCM16 WAV files in that directory, spoken in English:

* advice.wav: Ask for a consultation on an energy-saving bedroom AC setting, advice only.
* followup.wav: Say you get hot easily and ask the same assistant for updated advice.
* command.wav: Explicitly ask to set the bedroom air conditioner to 27 degrees Celsius.

Only Gemini is live. The ACP answers and HA executor are deterministic. The three output
WAVs in pytest's temporary directory can be auditioned after the run.
"""

from __future__ import annotations

import asyncio
import json
import os
import wave
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import pytest

from klh_poko.acp.manager import AcpBrainManager, AcpSessionResult
from klh_poko.audio.protocol import (
    FRAME_KIND_CLIENT_PCM16K,
    INPUT_FRAME_BYTES,
    INPUT_FRAME_SAMPLES,
    INPUT_SAMPLE_RATE,
    OUTPUT_SAMPLE_RATE,
    AudioFrame,
    decode_audio_frame,
)
from klh_poko.config import load_persona
from klh_poko.conversation.bridge import ConversationBridge
from klh_poko.conversation.ledger import TaskLedger
from klh_poko.home.ha_client import HomeControlExecutor
from klh_poko.live.base import LiveEvent, ToolCallEvent
from klh_poko.live.gemini import GeminiLiveAdapter

PERSONA = Path(__file__).resolve().parents[2] / "persona"
pytestmark = pytest.mark.live
ANSWERS = (
    "Do you tend to feel warm at night?",
    "Try a low fan setting and start at 27 degrees Celsius.",
)


def normalize(text: str) -> str:
    return "".join(c for c in text.casefold() if c.isalnum())


class VoicePeer:
    def __init__(self) -> None:
        self.frames: list[AudioFrame] = []
        self.texts: list[dict[str, Any]] = []
        self.generated = asyncio.Event()
        self.model_active = False
        self.next_seq = 0

    async def send_binary(self, data: bytes) -> None:
        self.frames.append(decode_audio_frame(data))

    async def send_text(self, text: str) -> None:
        event = json.loads(text)
        if event["type"] == "transcript":
            self.texts.append(event)
        elif event["type"] == "state":
            if self.model_active and not event["model_active"]:
                self.generated.set()
            self.model_active = event["model_active"]

    async def speak(self, pcm: bytes, bridge: ConversationBridge) -> None:
        # End with a second of silence to drive the real provider's voice activity detection.
        pcm += bytes(INPUT_SAMPLE_RATE * 2)
        for pos in range(0, len(pcm), INPUT_FRAME_BYTES):
            frame = AudioFrame(
                kind=FRAME_KIND_CLIENT_PCM16K,
                stream_epoch=bridge.coordinator.stream_epoch,
                seq=self.next_seq,
                sample_pos=self.next_seq * INPUT_FRAME_SAMPLES,
                pcm=pcm[pos : pos + INPUT_FRAME_BYTES].ljust(INPUT_FRAME_BYTES, b"\0"),
            )
            await bridge.handle_client_audio(frame)
            self.next_seq += 1
            await asyncio.sleep(INPUT_FRAME_SAMPLES / INPUT_SAMPLE_RATE)


def read_voice_input(path: Path) -> bytes:
    with wave.open(str(path), "rb") as source:
        assert (source.getnchannels(), source.getsampwidth(), source.getframerate()) == (
            1,
            2,
            INPUT_SAMPLE_RATE,
        ), f"Expected a mono PCM16 16 kHz WAV at {path}"
        assert 0 < source.getnframes() <= 20 * INPUT_SAMPLE_RATE
        return source.readframes(source.getnframes())


async def test_consult_then_explicit_command(tmp_path: Path) -> None:
    folder = os.environ.get("POKO_CONSULT_VOICE_DIR")
    if not folder or not os.environ.get("GEMINI_API_KEY"):
        pytest.skip("Set POKO_CONSULT_VOICE_DIR and GEMINI_API_KEY for voice acceptance")
    names = ("advice", "followup", "command")
    inputs = [read_voice_input(Path(folder) / f"{name}.wav") for name in names]

    calls: list[ToolCallEvent] = []
    connections = 0

    class ObservedGemini(GeminiLiveAdapter):
        async def events(self) -> AsyncIterator[LiveEvent]:
            async for event in super().events():
                if isinstance(event, ToolCallEvent):
                    calls.append(event)
                yield event

    def connect_once() -> ObservedGemini:
        nonlocal connections
        connections += 1
        if connections != 1:
            raise RuntimeError("Voice acceptance requires one continuous Live session")
        return ObservedGemini(api_key=os.environ["GEMINI_API_KEY"])

    brain = create_autospec(AcpBrainManager, instance=True)
    answers = iter(ANSWERS)

    async def advise(*, consult: bool, on_session_ready: Any, parent_job_id: str | None, **_: Any):
        assert consult, "Gemini sent advice to a background job"
        on_session_ready(parent_job_id is not None)
        return AcpSessionResult(text=next(answers), stop_reason="end_turn")

    brain.run_job.side_effect = advise
    home = create_autospec(HomeControlExecutor, instance=True)
    home.execute_home_control.return_value = {
        "ok": True,
        "entity_id": "climate.bedroom",
        "service": "climate.set_temperature",
        "temperature": 27,
    }
    persona = load_persona(PERSONA, env={})
    persona.config.language = "en-US"
    peer = VoicePeer()
    ledger = TaskLedger()
    bridge = ConversationBridge(
        conversation_id="voice-probe",
        caller_role="owner",
        persona=persona,
        transport=peer,
        ledger=ledger,
        brain_manager=brain,
        home_executor=home,
        live_factory=connect_once,
        max_reconnect_attempts=1,
    )
    await bridge.start()
    try:
        async with asyncio.timeout(110):
            try:
                await bridge.wake()
            except Exception as exc:
                pytest.fail(f"Gemini Live handshake failed ({type(exc).__name__})", pytrace=False)
            for i, (name, pcm) in enumerate(zip(names, inputs, strict=True)):
                peer.generated.clear()
                frame_start, text_start, call_start = len(peer.frames), len(peer.texts), len(calls)
                await peer.speak(pcm, bridge)
                await asyncio.wait_for(peer.generated.wait(), timeout=20)
                frames = peer.frames[frame_start:]
                assert frames, f"No server audio for {name}"
                assert all(f.stream_epoch == bridge.coordinator.stream_epoch for f in frames)
                output = b"".join(f.pcm for f in frames)
                recording = tmp_path / f"{name}-output.wav"
                with wave.open(str(recording), "wb") as wav:
                    wav.setparams((1, 2, OUTPUT_SAMPLE_RATE, 0, "NONE", "not compressed"))
                    wav.writeframes(output)
                heard = "".join(t["text"] for t in peer.texts[text_start:] if t["role"] == "user")
                spoken = "".join(
                    t["text"] for t in peer.texts[text_start:] if t["role"] == "assistant"
                )
                routes = [call.name for call in calls[call_start:]]
                print(f"{name} | input={heard} | tools={routes} | output={spoken} | {recording}")
                assert heard.strip() and spoken.strip() and any(output)
                assert routes == ["consult_brain" if i < len(ANSWERS) else "home_control"]

                # Wait out the recorded duration, then acknowledge this epoch's final sample.
                last = frames[-1]
                await asyncio.sleep(len(output) / (2 * OUTPUT_SAMPLE_RATE))
                await bridge.handle_playback_ack(
                    stream_epoch=last.stream_epoch,
                    played_sample_pos=last.sample_pos + last.sample_count,
                    playback_active=False,
                )
                if i < len(ANSWERS):
                    assert normalize(spoken) == normalize(ANSWERS[i])
                    home.execute_home_control.assert_not_awaited()
                    records = ledger.list_for_conversation("voice-probe")
                    assert len(records) == i + 1
                    assert records[i].result_text == ANSWERS[i]
                    assert records[i].delivery_status == "spoken"
                    assert records[i].played_samples > 0
        assert connections == 1
        assert brain.run_job.await_count == 2
        first, follow = brain.run_job.await_args_list
        assert follow.kwargs["parent_job_id"] == first.kwargs["job_id"]
        home.execute_home_control.assert_awaited_once()
        call = home.execute_home_control.await_args
        args = call.args[0]
        assert call.kwargs["caller_role"] == "owner"
        assert args["domain"] == "climate" and args["action"] == "set_temperature"
        assert args["value"] == 27
        assert "bedroom" in (str(args.get("area", "")) + str(args.get("target", ""))).casefold()
    finally:
        await bridge.close()
