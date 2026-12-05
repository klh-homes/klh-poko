"""Provider-agnostic Live Voice Adapter interface and normalized event stream."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any, Literal

from klh_poko.audio.protocol import SearchGroundingEvent

SchedulingMode = Literal["WHEN_IDLE", "INTERRUPT", "SILENT"]


@dataclass(frozen=True, slots=True)
class ToolDeclaration:
    name: str
    description: str
    parameters: dict[str, Any]
    non_blocking: bool = False


@dataclass(slots=True)
class LiveSessionConfig:
    model: str
    voice: str
    system_instruction: str
    thinking_level: Literal["MINIMAL", "LOW", "MEDIUM", "HIGH"] = "MINIMAL"
    tools: list[ToolDeclaration] = field(default_factory=list)
    enable_context_compression: bool = True
    enable_session_resumption: bool = True
    resumption_handle: str | None = None
    input_language: str | None = None


@dataclass(frozen=True, slots=True)
class AudioDeltaEvent:
    pcm24k: bytes


@dataclass(frozen=True, slots=True)
class TranscriptDeltaEvent:
    role: Literal["user", "assistant"]
    text: str
    final: bool = False


@dataclass(frozen=True, slots=True)
class InterruptedEvent:
    reason: str = "provider_barge_in"


@dataclass(frozen=True, slots=True)
class ToolCallEvent:
    call_id: str
    name: str
    args: dict[str, Any]


@dataclass(frozen=True, slots=True)
class ToolCallCancellationEvent:
    call_ids: list[str]


@dataclass(frozen=True, slots=True)
class SessionResumptionEvent:
    handle: str | None
    resumable: bool


@dataclass(frozen=True, slots=True)
class GoAwayEvent:
    time_left_seconds: float | None = None


@dataclass(frozen=True, slots=True)
class UsageEvent:
    """A snapshot for one generation request, or its start/completion without a total.

    turn is a zero-based ordinal on this transport. None refers to the last
    known turn before identifiable model content (including after resumption).
    """

    total_tokens: int | None = None
    turn: int | None = None
    turn_complete: bool = False


@dataclass(frozen=True, slots=True)
class ModelIdleEvent:
    pass


@dataclass(frozen=True, slots=True)
class DisconnectedEvent:
    reason: str = "closed"


LiveEvent = (
    AudioDeltaEvent
    | SearchGroundingEvent
    | TranscriptDeltaEvent
    | InterruptedEvent
    | ToolCallEvent
    | ToolCallCancellationEvent
    | SessionResumptionEvent
    | GoAwayEvent
    | UsageEvent
    | ModelIdleEvent
    | DisconnectedEvent
)


class LiveVoiceAdapter(ABC):
    """Unified bidirectional voice session contract (Gemini 4 Live / OpenAI Live)."""

    @property
    @abstractmethod
    def provider_name(self) -> str: ...

    @abstractmethod
    async def connect(self, config: LiveSessionConfig) -> None: ...

    @abstractmethod
    async def send_audio(self, pcm16k: bytes) -> None: ...

    @abstractmethod
    async def send_text_context(self, text: str, *, end_of_turn: bool = True) -> None: ...

    @abstractmethod
    async def send_tool_response(
        self,
        *,
        call_id: str,
        name: str,
        result: dict[str, Any],
        scheduling: SchedulingMode = "WHEN_IDLE",
        will_continue: bool | None = None,
    ) -> None: ...

    @abstractmethod
    def events(self) -> AsyncIterator[LiveEvent]: ...

    @abstractmethod
    async def close(self) -> None: ...
