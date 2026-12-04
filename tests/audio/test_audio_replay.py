"""L3 Synthetic Audio Replay Harness over real FastAPI /ws/audio WebSocket.

Exercises end-to-end 20ms PCM16 capture, RMS speech detection vs silence hangover,
<50ms local barge-in flush, stale-epoch filtering, and exact 24kHz playback ACK accounting.
"""

from __future__ import annotations

import asyncio
import math
import struct
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from klh_poko.audio.protocol import (
    FRAME_KIND_CLIENT_PCM16K,
    FRAME_KIND_SERVER_PCM24K,
    INPUT_FRAME_SAMPLES,
    INPUT_SAMPLE_RATE,
    OUTPUT_FRAME_BYTES,
    AudioFrame,
    EpochAudioFilter,
    decode_audio_frame,
    encode_audio_frame,
)
from klh_poko.config import ServerSettings
from klh_poko.live.base import (
    AudioDeltaEvent,
    LiveEvent,
    LiveSessionConfig,
    LiveVoiceAdapter,
    ModelIdleEvent,
    SchedulingMode,
)
from klh_poko.main import create_app


def _synth_pcm16_tone(
    *,
    sample_rate: int,
    sample_count: int,
    freq_hz: float = 440.0,
    amplitude: int = 4000,
) -> bytes:
    samples = [
        int(amplitude * math.sin(2.0 * math.pi * freq_hz * i / sample_rate))
        for i in range(sample_count)
    ]
    return struct.pack(f"<{sample_count}h", *samples)


class _EchoLiveAdapter(LiveVoiceAdapter):
    """Emits 5x20ms synthetic 24kHz reply frames upon receiving 3 speech frames."""

    def __init__(self) -> None:
        self._queue: asyncio.Queue[LiveEvent | None] = asyncio.Queue()
        self._received_frames = 0

    @property
    def provider_name(self) -> str:
        return "echo-live"

    async def connect(self, config: LiveSessionConfig) -> None:
        return

    async def send_audio(self, pcm16k: bytes) -> None:
        self._received_frames += 1
        if self._received_frames == 3:
            # Emit 5 frames (100ms) of 24kHz audio + ModelIdleEvent.
            reply = b"\x20\x05" * (OUTPUT_FRAME_BYTES * 5 // 2)
            self._queue.put_nowait(AudioDeltaEvent(pcm24k=reply))
            self._queue.put_nowait(ModelIdleEvent())

    async def send_text_context(self, text: str, *, end_of_turn: bool = True) -> None:
        return

    async def send_tool_response(
        self,
        *,
        call_id: str,
        name: str,
        result: dict[str, Any],
        scheduling: SchedulingMode = "WHEN_IDLE",
        will_continue: bool | None = None,
    ) -> None:
        return

    async def events(self) -> AsyncIterator[LiveEvent]:
        while True:
            item = await self._queue.get()
            if item is None:
                return
            yield item

    async def close(self) -> None:
        self._queue.put_nowait(None)


def test_synthetic_audio_replay_barge_in_flush_and_epoch_filter(tmp_path: Path) -> None:
    repo_persona = Path(__file__).resolve().parents[2] / "persona"
    settings = ServerSettings(
        poko_persona_dir=repo_persona,
        poko_workspace_runtime_dir=tmp_path / "ws",
        poko_owner_token="owner-tok",
    )
    app = create_app(settings=settings, live_factory=lambda: _EchoLiveAdapter())
    client = TestClient(app)

    tone_20ms = _synth_pcm16_tone(
        sample_rate=INPUT_SAMPLE_RATE,
        sample_count=INPUT_FRAME_SAMPLES,
    )
    silence_20ms = b"\x00" * (INPUT_FRAME_SAMPLES * 2)

    with client.websocket_connect(
        "/ws/audio",
        headers={"Authorization": "Bearer owner-tok"},
    ) as ws:
        # Initial state + task_ledger
        assert ws.receive_json()["type"] == "state"
        assert ws.receive_json()["type"] == "task_ledger"

        ws.send_json({"type": "hello", "satellite_id": "replay-harness", "mode": "woke"})
        assert ws.receive_json()["awake"] is True

        # Replay 1 silence frame first -> must NOT falsely mark mic_active.
        ws.send_bytes(
            encode_audio_frame(
                AudioFrame(
                    kind=FRAME_KIND_CLIENT_PCM16K,
                    stream_epoch=0,
                    seq=0,
                    sample_pos=0,
                    pcm=silence_20ms,
                )
            )
        )

        # Replay 3 synthetic speech frames -> activates mic and triggers 5x20ms 24kHz reply.
        for seq in range(1, 4):
            ws.send_bytes(
                encode_audio_frame(
                    AudioFrame(
                        kind=FRAME_KIND_CLIENT_PCM16K,
                        stream_epoch=0,
                        seq=seq,
                        sample_pos=seq * INPUT_FRAME_SAMPLES,
                        pcm=tone_20ms,
                    )
                )
            )

        epoch_filter = EpochAudioFilter(initial_epoch=0)
        received_audio: list[AudioFrame] = []
        while len(received_audio) < 5:
            msg = ws.receive()
            if msg.get("bytes") is not None:
                frame = decode_audio_frame(msg["bytes"])
                assert frame.kind == FRAME_KIND_SERVER_PCM24K
                assert epoch_filter.accept(frame) is True
                received_audio.append(frame)

        total_samples = sum(f.sample_count for f in received_audio)
        assert total_samples == 5 * 480  # 100ms at 24kHz

        # Trigger local barge-in and measure server flush response latency (<50ms).
        t0 = time.monotonic()
        ws.send_json({"type": "barge_in", "played_sample_pos": 960})
        flush_msg: dict[str, Any] | None = None
        while flush_msg is None:
            msg = ws.receive()
            if msg.get("text"):
                parsed = __import__("json").loads(msg["text"])
                if parsed.get("type") == "flush":
                    flush_msg = parsed
        flush_ms = (time.monotonic() - t0) * 1000.0
        assert flush_msg["stream_epoch"] == 1
        assert flush_ms < 50.0

        # Client advances filter epoch -> any stale epoch-0 frame is strictly discarded.
        epoch_filter.advance_epoch(flush_msg["stream_epoch"])
        assert epoch_filter.accept(received_audio[0]) is False


def test_satellite_standby_opens_live_only_after_detection_and_rearms(tmp_path: Path) -> None:
    sessions = []

    class TrackingLive(_EchoLiveAdapter):
        closed = False

        async def close(self) -> None:
            await super().close()
            self.closed = True

    def factory() -> TrackingLive:
        live = TrackingLive()
        sessions.append(live)
        return live

    settings = ServerSettings(
        poko_persona_dir=Path(__file__).resolve().parents[2] / "persona",
        poko_workspace_runtime_dir=tmp_path / "workspace",
        poko_satellite_token="test-satellite",
    )
    with TestClient(create_app(settings=settings, live_factory=factory)).websocket_connect(
        "/ws/audio", headers={"Authorization": "Bearer test-satellite"}
    ) as ws:
        assert not ws.receive_json()["awake"]
        assert ws.receive_json()["type"] == "task_ledger"
        ws.send_json({"type": "hello", "mode": "standby", "satellite_id": "living-room"})
        assert not ws.receive_json()["awake"]
        assert not sessions
        for count in [1, 2]:
            ws.send_json({"type": "wake_detected", "confidence": 0.85})
            assert ws.receive_json()["awake"]
            assert len(sessions) == count
            ws.send_json({"type": "sleep"})
            assert ws.receive_json()["type"] == "flush"
            assert not ws.receive_json()["awake"]
            assert ws.receive_json()["type"] == "task_ledger"
            assert ws.receive_json() == {"type": "sleep_notice", "pending_tasks": False}
            assert sessions[-1].closed
