"""Gemini 4 Live adapter built on google-genai Live API.

Supports ``MINIMAL`` thinking (native ``WHEN_IDLE`` scheduling), context window
compression, session resumption handles, and non-blocking tool declarations.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager
from typing import Any

from klh_poko.audio.protocol import SearchGroundingEvent, SearchSource
from klh_poko.live.base import (
    AudioDeltaEvent,
    DisconnectedEvent,
    GoAwayEvent,
    InterruptedEvent,
    LiveEvent,
    LiveSessionConfig,
    LiveVoiceAdapter,
    ModelIdleEvent,
    SchedulingMode,
    SessionResumptionEvent,
    ToolCallCancellationEvent,
    ToolCallEvent,
    TranscriptDeltaEvent,
    UsageEvent,
)


def build_gemini_live_connect_config(config: LiveSessionConfig) -> dict[str, Any]:
    """Translate ``LiveSessionConfig`` into a ``google.genai`` live connect config dict."""
    function_declarations: list[dict[str, Any]] = []
    for tool in config.tools:
        decl: dict[str, Any] = {
            "name": tool.name,
            "description": tool.description,
            "parameters": tool.parameters,
        }
        if tool.non_blocking:
            decl["behavior"] = "NON_BLOCKING"
        function_declarations.append(decl)

    payload: dict[str, Any] = {
        "response_modalities": ["AUDIO"],
        "system_instruction": config.system_instruction,
        "thinking_config": {"thinking_level": config.thinking_level},
        "speech_config": {
            "voice_config": {
                "prebuilt_voice_config": {
                    "voice_name": config.voice,
                }
            }
        },
        "input_audio_transcription": (
            {"language_codes": [config.input_language]} if config.input_language else {}
        ),
        "output_audio_transcription": {},
    }

    tools: list[dict[str, Any]] = []
    if function_declarations:
        tools.append({"function_declarations": function_declarations})
    tools.append({"google_search": {}})
    payload["tools"] = tools

    if config.enable_context_compression:
        payload["context_window_compression"] = {"sliding_window": {}}

    if config.enable_session_resumption:
        resumption: dict[str, Any] = {}
        if config.resumption_handle:
            resumption["handle"] = config.resumption_handle
        payload["session_resumption"] = resumption

    return payload


def translate_gemini_server_message(
    msg: Any, *, turn: int | None = None, turn_started: bool = False
) -> list[LiveEvent]:
    """Convert a raw ``google.genai`` Live server message into normalized ``LiveEvent``s."""
    events: list[LiveEvent] = []

    content = getattr(msg, "server_content", None)
    completed = bool(getattr(content, "turn_complete", False))
    usage = getattr(msg, "usage_metadata", None)
    if usage is not None or completed or turn_started:
        # The SDK defines this as a generation-request total. Cached tokens
        # and modality breakdowns overlap it. An incomplete report leaves the
        # configured estimate in place until the provider supplies a total.
        total = getattr(usage, "total_token_count", None)
        if total is None and usage is not None:
            subtotal = 0
            for field in (
                "prompt_token_count",
                "response_token_count",
                "tool_use_prompt_token_count",
                "thoughts_token_count",
            ):
                value = getattr(usage, field, None)
                if type(value) is not int or value < 0:
                    break
                subtotal += value
            else:
                total = subtotal
        # Before connection-control events: a consumer may act on GoAway immediately.
        events.append(
            UsageEvent(total if type(total) is int and total >= 0 else None, turn, completed)
        )

    resumption = getattr(msg, "session_resumption_update", None)
    if resumption is not None:
        events.append(
            SessionResumptionEvent(
                handle=getattr(resumption, "new_handle", None),
                resumable=bool(getattr(resumption, "resumable", False)),
            )
        )

    tool_call = getattr(msg, "tool_call", None)
    if tool_call is not None:
        for fn in getattr(tool_call, "function_calls", None) or []:
            events.append(
                ToolCallEvent(
                    call_id=str(getattr(fn, "id", None) or ""),
                    name=str(getattr(fn, "name", "")),
                    args=dict(getattr(fn, "args", None) or {}),
                )
            )

    tool_cancel = getattr(msg, "tool_call_cancellation", None)
    if tool_cancel is not None:
        ids = [str(i) for i in (getattr(tool_cancel, "ids", None) or [])]
        if ids:
            events.append(ToolCallCancellationEvent(call_ids=ids))

    if content is not None:
        if getattr(content, "interrupted", False):
            events.append(InterruptedEvent())

        grounding = getattr(content, "grounding_metadata", None)
        if grounding:
            queries = grounding.web_search_queries or []
            sources = [
                SearchSource(title=chunk.web.title or chunk.web.uri, uri=chunk.web.uri)
                for chunk in grounding.grounding_chunks or []
                if chunk.web and chunk.web.uri
            ]
            entry = grounding.search_entry_point
            suggestions = entry.rendered_content if entry else ""
            if queries or sources or suggestions:
                events.append(
                    SearchGroundingEvent(
                        queries=queries, sources=sources, suggestions_html=suggestions or ""
                    )
                )

        input_tx = getattr(content, "input_transcription", None)
        if input_tx is not None and getattr(input_tx, "text", None):
            events.append(
                TranscriptDeltaEvent(
                    role="user",
                    text=str(input_tx.text),
                    final=bool(getattr(input_tx, "finished", False)),
                )
            )

        output_tx = getattr(content, "output_transcription", None)
        if output_tx is not None and getattr(output_tx, "text", None):
            events.append(
                TranscriptDeltaEvent(
                    role="assistant",
                    text=str(output_tx.text),
                    final=bool(getattr(output_tx, "finished", False)),
                )
            )

        model_turn = getattr(content, "model_turn", None)
        if model_turn is not None:
            for part in getattr(model_turn, "parts", None) or []:
                inline_data = getattr(part, "inline_data", None)
                if inline_data is not None and getattr(inline_data, "data", None):
                    data = inline_data.data
                    if isinstance(data, bytes):
                        events.append(AudioDeltaEvent(pcm24k=data))

        interaction_status = getattr(content, "interaction_status", None)
        status_value = (
            str(getattr(interaction_status, "value", interaction_status))
            if interaction_status is not None
            else None
        )
        if status_value is not None and status_value != "INTERACTION_STATUS_UNSPECIFIED":
            if status_value == "IDLE":
                events.append(ModelIdleEvent())
        elif getattr(content, "turn_complete", False):
            events.append(ModelIdleEvent())

    go_away = getattr(msg, "go_away", None)
    if go_away is not None:
        time_left_raw = getattr(go_away, "time_left", None)
        time_left: float | None = None
        if isinstance(time_left_raw, int | float):
            time_left = float(time_left_raw)
        elif isinstance(time_left_raw, str) and time_left_raw.endswith("s"):
            try:
                time_left = float(time_left_raw[:-1])
            except ValueError:
                time_left = None
        events.append(GoAwayEvent(time_left_seconds=time_left))

    return events


def build_gemini_function_response(
    *,
    call_id: str,
    name: str,
    result: dict[str, Any],
    scheduling: SchedulingMode | None = "WHEN_IDLE",
    will_continue: bool | None = None,
) -> Any:
    """Build a ``google.genai.types.FunctionResponse`` with typed scheduling."""
    from google.genai import types

    sched_enum = types.FunctionResponseScheduling(scheduling) if scheduling is not None else None
    return types.FunctionResponse(
        id=call_id or None,
        name=name,
        response=dict(result),
        scheduling=sched_enum,
        will_continue=will_continue,
    )


class GeminiLiveAdapter(LiveVoiceAdapter):
    """Live voice adapter for Google Gemini 4 Live via ``google-genai``."""

    def __init__(self, *, api_key: str) -> None:
        self._api_key = api_key
        self._ctx: AbstractAsyncContextManager[Any] | None = None
        self._session: Any = None
        self._config: LiveSessionConfig | None = None

    @property
    def provider_name(self) -> str:
        return "gemini"

    async def connect(self, config: LiveSessionConfig) -> None:
        from google import genai  # lazy import so unit tests never require network/SDK init
        from google.genai import types

        self._config = config
        # BidiGenerateContent is served on v1beta. The SDK defaults to v1.
        client = genai.Client(
            api_key=self._api_key, http_options=types.HttpOptions(api_version="v1beta")
        )
        connect_cfg = types.LiveConnectConfig.model_validate(
            build_gemini_live_connect_config(config)
        )
        self._ctx = client.aio.live.connect(model=config.model, config=connect_cfg)
        self._session = await self._ctx.__aenter__()

    async def send_audio(self, pcm16k: bytes) -> None:
        if self._session is None:
            raise RuntimeError("GeminiLiveAdapter is not connected")
        from google.genai import types

        await self._session.send_realtime_input(
            audio=types.Blob(data=pcm16k, mime_type="audio/pcm;rate=16000")
        )

    async def send_text_context(self, text: str, *, end_of_turn: bool = True) -> None:
        if self._session is None:
            raise RuntimeError("GeminiLiveAdapter is not connected")
        if end_of_turn:
            # The microphone stays on during an announcement. Use the same realtime input stream.
            await self._session.send_realtime_input(text=text)
            return
        await self._session.send_client_content(
            turns={"role": "user", "parts": [{"text": text}]},
            turn_complete=end_of_turn,
        )

    async def send_tool_response(
        self,
        *,
        call_id: str,
        name: str,
        result: dict[str, Any],
        scheduling: SchedulingMode = "WHEN_IDLE",
        will_continue: bool | None = None,
    ) -> None:
        if self._session is None:
            raise RuntimeError("GeminiLiveAdapter is not connected")

        # Native Gemini response scheduling works at default / MINIMAL thinking.
        effective_scheduling: SchedulingMode | None = (
            scheduling
            if (self._config is None or self._config.thinking_level == "MINIMAL")
            else None
        )
        fn_resp = build_gemini_function_response(
            call_id=call_id,
            name=name,
            result=result,
            scheduling=effective_scheduling,
            will_continue=will_continue,
        )
        await self._session.send_tool_response(function_responses=[fn_resp])

    async def events(self) -> AsyncIterator[LiveEvent]:
        if self._session is None:
            raise RuntimeError("GeminiLiveAdapter is not connected")
        # turn_complete can occur inside an interaction. receive() and model
        # idle are therefore not themselves generation-request identifiers.
        turn: int | None = None
        awaiting_turn = True
        last_boundary: tuple[Any, Any] | None = None
        try:
            # google-genai's AsyncSession.receive() exits after each completed
            # interaction boundary; keep re-entering until the stream truly ends.
            while self._session is not None:
                got_any = False
                async for msg in self._session.receive():
                    got_any = True
                    content = getattr(msg, "server_content", None)
                    boundary = (
                        (content, getattr(msg, "usage_metadata", None))
                        if getattr(content, "turn_complete", False)
                        else None
                    )
                    # Some turns only produce a terminal message. An exact
                    # repeat of that boundary without intervening generation
                    # is ambiguous; conservatively keep it on the same turn.
                    generated = (
                        getattr(content, "model_turn", None) is not None
                        or getattr(msg, "tool_call", None) is not None
                        or (boundary is not None and last_boundary is not None)
                    )
                    repeated_boundary = boundary is not None and boundary == last_boundary
                    started = awaiting_turn and generated and not repeated_boundary
                    if started:
                        turn = 0 if turn is None else turn + 1
                        awaiting_turn = False
                        last_boundary = None
                    if boundary is not None:
                        awaiting_turn = True
                        last_boundary = boundary
                    for event in translate_gemini_server_message(
                        msg, turn=turn, turn_started=started
                    ):
                        yield event
                if not got_any:
                    break
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            yield DisconnectedEvent(reason=str(exc))
            return
        yield DisconnectedEvent(reason="eof")

    async def close(self) -> None:
        ctx = self._ctx
        self._ctx = None
        self._session = None
        if ctx is not None:
            await ctx.__aexit__(None, None, None)
