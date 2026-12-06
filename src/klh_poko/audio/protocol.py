"""20ms LAN WebSocket PCM framing and JSON control messages."""

from __future__ import annotations

import array
import math
import struct
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field

FRAME_HEADER_STRUCT = struct.Struct("!BIIQ")
HEADER_SIZE = FRAME_HEADER_STRUCT.size  # 17 bytes

FRAME_KIND_CLIENT_PCM16K = 1
FRAME_KIND_SERVER_PCM24K = 2

INPUT_SAMPLE_RATE = 16_000
OUTPUT_SAMPLE_RATE = 24_000
FRAME_DURATION_MS = 20
BYTES_PER_SAMPLE = 2  # PCM16LE mono

INPUT_FRAME_SAMPLES = INPUT_SAMPLE_RATE * FRAME_DURATION_MS // 1000  # 320 samples
INPUT_FRAME_BYTES = INPUT_FRAME_SAMPLES * BYTES_PER_SAMPLE  # 640 bytes

OUTPUT_FRAME_SAMPLES = OUTPUT_SAMPLE_RATE * FRAME_DURATION_MS // 1000  # 480 samples
OUTPUT_FRAME_BYTES = OUTPUT_FRAME_SAMPLES * BYTES_PER_SAMPLE  # 960 bytes


@dataclass(frozen=True, slots=True)
class AudioFrame:
    kind: int
    stream_epoch: int
    seq: int
    sample_pos: int
    pcm: bytes

    @property
    def sample_count(self) -> int:
        return len(self.pcm) // BYTES_PER_SAMPLE


def encode_audio_frame(frame: AudioFrame) -> bytes:
    """Encode an ``AudioFrame`` to network-endian binary payload."""
    if frame.kind not in (FRAME_KIND_CLIENT_PCM16K, FRAME_KIND_SERVER_PCM24K):
        raise ValueError(f"Unsupported frame kind: {frame.kind}")
    if len(frame.pcm) % BYTES_PER_SAMPLE != 0:
        raise ValueError("PCM16 payload length must be even")
    header = FRAME_HEADER_STRUCT.pack(
        frame.kind,
        frame.stream_epoch,
        frame.seq,
        frame.sample_pos,
    )
    return header + frame.pcm


def decode_audio_frame(data: bytes) -> AudioFrame:
    """Decode a binary WebSocket audio frame."""
    if len(data) < HEADER_SIZE:
        raise ValueError(f"Audio frame too short: {len(data)} < {HEADER_SIZE}")
    kind, stream_epoch, seq, sample_pos = FRAME_HEADER_STRUCT.unpack_from(data, 0)
    if kind not in (FRAME_KIND_CLIENT_PCM16K, FRAME_KIND_SERVER_PCM24K):
        raise ValueError(f"Unsupported frame kind: {kind}")
    pcm = data[HEADER_SIZE:]
    if len(pcm) % BYTES_PER_SAMPLE != 0:
        raise ValueError("PCM16 payload length must be even")
    return AudioFrame(
        kind=kind,
        stream_epoch=stream_epoch,
        seq=seq,
        sample_pos=sample_pos,
        pcm=pcm,
    )


def decode_client_audio_frame(data: bytes) -> AudioFrame:
    """Decode and strictly validate an inbound 20ms client microphone frame (16kHz PCM16)."""
    frame = decode_audio_frame(data)
    if frame.kind != FRAME_KIND_CLIENT_PCM16K:
        raise ValueError(
            f"Invalid inbound frame kind: expected {FRAME_KIND_CLIENT_PCM16K}, got {frame.kind}"
        )
    if len(frame.pcm) != INPUT_FRAME_BYTES:
        raise ValueError(
            f"Invalid inbound PCM frame size: expected {INPUT_FRAME_BYTES} bytes, "
            f"got {len(frame.pcm)}"
        )
    return frame


class EpochAudioFilter:
    """Discards late frames belonging to an older ``stream_epoch`` after a flush."""

    def __init__(self, initial_epoch: int = 0) -> None:
        self._current_epoch = initial_epoch

    @property
    def current_epoch(self) -> int:
        return self._current_epoch

    def advance_epoch(self, new_epoch: int | None = None) -> int:
        if new_epoch is None:
            self._current_epoch += 1
        elif new_epoch > self._current_epoch:
            self._current_epoch = new_epoch
        return self._current_epoch

    def accept(self, frame: AudioFrame) -> bool:
        return frame.stream_epoch == self._current_epoch


class PcmAggregator:
    """Aggregates 20ms PCM frames into fixed-size inference windows (e.g. 80ms for openWakeWord)."""

    def __init__(self, target_bytes: int) -> None:
        if target_bytes <= 0 or target_bytes % BYTES_PER_SAMPLE != 0:
            raise ValueError("target_bytes must be a positive even integer")
        self._target_bytes = target_bytes
        self._buf = bytearray()

    def push(self, pcm: bytes) -> list[bytes]:
        self._buf.extend(pcm)
        chunks: list[bytes] = []
        while len(self._buf) >= self._target_bytes:
            chunks.append(bytes(self._buf[: self._target_bytes]))
            del self._buf[: self._target_bytes]
        return chunks

    def flush_remainder(self) -> bytes:
        rem = bytes(self._buf)
        self._buf.clear()
        return rem

    def reset(self) -> None:
        self._buf.clear()


def pcm16_rms(pcm: bytes) -> float:
    """Compute root-mean-square amplitude of PCM16LE mono audio (0.0 to 32768.0)."""
    if not pcm:
        return 0.0
    if len(pcm) % BYTES_PER_SAMPLE != 0:
        raise ValueError("PCM16 payload length must be even")
    samples = array.array("h")
    samples.frombytes(pcm)
    if not samples:
        return 0.0
    mean_sq = sum(s * s for s in samples) / len(samples)
    return math.sqrt(mean_sq)


# --- JSON control messages ---


class HelloMessage(BaseModel):
    type: Literal["hello"] = "hello"
    satellite_id: str = "web-console"
    local_timers: bool = False
    mode: Literal["raw", "woke", "standby"] = "woke"


type BandLevel = Annotated[int, Field(strict=True, ge=0, le=255)]
type WakeSignature = Annotated[
    list[tuple[BandLevel, BandLevel, BandLevel, BandLevel]], Field(min_length=32, max_length=32)
]


class TimerAckMessage(BaseModel):
    type: Literal["timer_ack"]
    token: str = Field(max_length=32)
    armed: bool = Field(strict=True)


class WakeDetectedMessage(BaseModel):
    type: Literal["wake_detected"] = "wake_detected"
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    signature: WakeSignature | None = None


class BargeInMessage(BaseModel):
    type: Literal["barge_in"] = "barge_in"
    played_sample_pos: int = Field(default=0, ge=0)


class PlaybackAckMessage(BaseModel):
    type: Literal["playback_ack"] = "playback_ack"
    stream_epoch: int = Field(ge=0)
    played_sample_pos: int = Field(ge=0)
    playback_active: bool = True


class CancelTaskMessage(BaseModel):
    type: Literal["cancel_task"] = "cancel_task"
    task_id: str


class SleepRequestMessage(BaseModel):
    type: Literal["sleep"] = "sleep"


class RuntimeOverrideMessage(BaseModel):
    type: Literal["runtime_override"] = "runtime_override"
    live_provider: Literal["gemini", "openai"] | None = None
    live_thinking_level: Literal["MINIMAL", "LOW", "MEDIUM", "HIGH"] | None = None
    brain_adapter: Literal["agy", "codex"] | None = None
    brain_model: str | None = None
    brain_effort: str | None = None
    simulated_role: Literal["owner", "guest"] | None = None


class FlushCommand(BaseModel):
    type: Literal["flush"] = "flush"
    stream_epoch: int
    reason: str = "barge_in"


class StateEvent(BaseModel):
    type: Literal["state"] = "state"
    brain_model: str | None = None
    live_thinking_level: str | None = None
    brain_adapter: Literal["agy", "codex"] | None = None
    brain_effort: str | None = None
    conversation_id: str
    caller_role: Literal["owner", "guest"]
    awake: bool
    mic_active: bool
    model_active: bool
    playback_active: bool
    stream_epoch: int
    played_sample_pos: int


class SearchSource(BaseModel):
    title: str
    uri: str


class SearchGroundingEvent(BaseModel):
    type: Literal["search_grounding"] = "search_grounding"
    queries: list[str]
    sources: list[SearchSource]
    suggestions_html: str = ""


class TranscriptEvent(BaseModel):
    type: Literal["transcript"] = "transcript"
    role: Literal["user", "assistant", "system"]
    text: str
    final: bool = True


class TaskLedgerEvent(BaseModel):
    type: Literal["task_ledger"] = "task_ledger"
    tasks: list[dict[str, Any]]
