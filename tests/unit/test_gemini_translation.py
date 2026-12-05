"""L1 Unit tests for Gemini Live config builder and server event translator."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

from klh_poko.audio.protocol import SearchGroundingEvent, SearchSource
from klh_poko.live.base import (
    AudioDeltaEvent,
    DisconnectedEvent,
    GoAwayEvent,
    InterruptedEvent,
    LiveSessionConfig,
    ModelIdleEvent,
    SessionResumptionEvent,
    ToolCallCancellationEvent,
    ToolCallEvent,
    ToolDeclaration,
    TranscriptDeltaEvent,
    UsageEvent,
)
from klh_poko.live.gemini import (
    GeminiLiveAdapter,
    build_gemini_function_response,
    build_gemini_live_connect_config,
    translate_gemini_server_message,
)


def test_build_gemini_live_connect_config() -> None:
    cfg = LiveSessionConfig(
        model="gemini-4-live",
        voice="Aoede",
        system_instruction="You are Poko.",
        thinking_level="MINIMAL",
        input_language="zh-TW",
        tools=[
            ToolDeclaration(
                name="delegate_task",
                description="Run complex task",
                parameters={"type": "object"},
                non_blocking=True,
            )
        ],
        resumption_handle="handle-abc",
    )
    built = build_gemini_live_connect_config(cfg)
    assert built["input_audio_transcription"] == {"language_codes": ["zh-TW"]}
    assert built["response_modalities"] == ["AUDIO"]
    assert built["thinking_config"] == {"thinking_level": "MINIMAL"}
    assert built["context_window_compression"] == {"sliding_window": {}}
    assert built["session_resumption"] == {"handle": "handle-abc"}
    assert {"google_search": {}} in built["tools"]
    decls = built["tools"][0]["function_declarations"]
    assert decls[0]["behavior"] == "NON_BLOCKING"

    # Validate directly against installed google-genai Pydantic schema.
    from google.genai import types

    validated = types.LiveConnectConfig.model_validate(built)
    assert validated.thinking_config is not None
    assert str(validated.thinking_config.thinking_level).endswith("MINIMAL")


def test_translate_gemini_server_messages() -> None:
    msg = SimpleNamespace(
        session_resumption_update=SimpleNamespace(new_handle="h2", resumable=True),
        go_away=SimpleNamespace(time_left="45s"),
        tool_call=SimpleNamespace(
            function_calls=[
                SimpleNamespace(id="c1", name="delegate_task", args={"task": "check logs"})
            ]
        ),
        tool_call_cancellation=SimpleNamespace(ids=["c0"]),
        server_content=SimpleNamespace(
            interrupted=True,
            input_transcription=SimpleNamespace(text="hello poko", finished=True),
            output_transcription=SimpleNamespace(text="hi there", finished=False),
            model_turn=SimpleNamespace(
                parts=[SimpleNamespace(inline_data=SimpleNamespace(data=b"\x01\x02"))]
            ),
            turn_complete=True,
        ),
    )

    events = translate_gemini_server_message(msg)
    assert events == [
        UsageEvent(turn_complete=True),
        SessionResumptionEvent(handle="h2", resumable=True),
        ToolCallEvent(call_id="c1", name="delegate_task", args={"task": "check logs"}),
        ToolCallCancellationEvent(call_ids=["c0"]),
        InterruptedEvent(),
        TranscriptDeltaEvent(role="user", text="hello poko", final=True),
        TranscriptDeltaEvent(role="assistant", text="hi there", final=False),
        AudioDeltaEvent(pcm24k=b"\x01\x02"),
        ModelIdleEvent(),
        GoAwayEvent(time_left_seconds=45.0),
    ]


def test_interaction_status_overrides_turn_complete_for_model_idle() -> None:
    from google.genai import types

    in_progress = SimpleNamespace(
        server_content=SimpleNamespace(
            turn_complete=True,
            interaction_status=types.InteractionStatus.IN_PROGRESS,
        )
    )
    assert translate_gemini_server_message(in_progress) == [UsageEvent(turn_complete=True)]

    idle = SimpleNamespace(
        server_content=SimpleNamespace(
            turn_complete=True,
            interaction_status=types.InteractionStatus.IDLE,
        )
    )
    assert translate_gemini_server_message(idle) == [
        UsageEvent(turn_complete=True),
        ModelIdleEvent(),
    ]


async def test_live_adapter_connects_on_v1beta() -> None:
    from google.genai import types

    adapter = GeminiLiveAdapter(api_key="test-key")
    config = LiveSessionConfig(model="gemini-4-live", voice="Aoede", system_instruction="Test.")
    with patch("google.genai.Client") as client:
        await adapter.connect(config)
        client.assert_called_once_with(
            api_key="test-key", http_options=types.HttpOptions(api_version="v1beta")
        )
        await adapter.close()


async def test_gemini_live_adapter_reads_multiple_turns_before_eof() -> None:
    """google-genai AsyncSession.receive() exits per turn; adapter must keep reading."""
    from google.genai import types

    turns = [
        [
            SimpleNamespace(
                server_content=SimpleNamespace(
                    model_turn=SimpleNamespace(parts=[]),
                    output_transcription=SimpleNamespace(text="turn 1", finished=True),
                    turn_complete=True,
                    interaction_status=types.InteractionStatus.IDLE,
                )
            )
        ],
        [
            SimpleNamespace(
                server_content=SimpleNamespace(
                    model_turn=SimpleNamespace(parts=[]),
                    output_transcription=SimpleNamespace(text="turn 2", finished=True),
                    turn_complete=True,
                    interaction_status=types.InteractionStatus.IDLE,
                )
            )
        ],
        [],  # True EOF on third receive() call
    ]

    class _FakeMultiTurnSession:
        def __init__(self) -> None:
            self._idx = 0

        async def receive(self):
            batch = turns[self._idx]
            self._idx += 1
            for item in batch:
                yield item

    adapter = GeminiLiveAdapter(api_key="test-key")
    adapter._session = _FakeMultiTurnSession()

    collected = [ev async for ev in adapter.events()]
    assert collected == [
        UsageEvent(turn=0, turn_complete=True),
        TranscriptDeltaEvent(role="assistant", text="turn 1", final=True),
        ModelIdleEvent(),
        UsageEvent(turn=1, turn_complete=True),
        TranscriptDeltaEvent(role="assistant", text="turn 2", final=True),
        ModelIdleEvent(),
        DisconnectedEvent(reason="eof"),
    ]


def test_build_gemini_function_response_sets_typed_scheduling_field() -> None:
    from google.genai import types

    fn_silent = build_gemini_function_response(
        call_id="c1",
        name="delegate_task",
        result={"status": "accepted", "task_id": "t-1"},
        scheduling="SILENT",
        will_continue=True,
    )
    assert fn_silent.scheduling == types.FunctionResponseScheduling.SILENT
    assert fn_silent.will_continue is True
    assert "scheduling" not in (fn_silent.response or {})

    fn_idle = build_gemini_function_response(
        call_id="c1",
        name="delegate_task",
        result={"status": "completed", "result": "ok"},
        scheduling="WHEN_IDLE",
        will_continue=False,
    )
    assert fn_idle.scheduling == types.FunctionResponseScheduling.WHEN_IDLE
    assert fn_idle.will_continue is False


def test_search_queries_and_sources_are_forwarded_without_audio() -> None:
    from google.genai import types

    message = types.LiveServerMessage.model_validate(
        {
            "serverContent": {
                "groundingMetadata": {
                    "webSearchQueries": ["Taipei weather"],
                    "groundingChunks": [
                        {"web": {"title": "Weather", "uri": "https://example.com"}}
                    ],
                    "searchEntryPoint": {"renderedContent": "<div>suggestions</div>"},
                }
            }
        }
    )
    assert translate_gemini_server_message(message) == [
        SearchGroundingEvent(
            queries=["Taipei weather"],
            sources=[SearchSource(title="Weather", uri="https://example.com")],
            suggestions_html="<div>suggestions</div>",
        )
    ]


def test_search_activity_with_no_individual_source_urls() -> None:
    from google.genai import types

    message = types.LiveServerMessage.model_validate(
        {"serverContent": {"groundingMetadata": {"webSearchQueries": ["Taipei weather"]}}}
    )
    assert translate_gemini_server_message(message) == [
        SearchGroundingEvent(queries=["Taipei weather"], sources=[])
    ]


def test_usage_total_excludes_overlapping_breakdowns_and_preserves_control() -> None:
    from google.genai import types

    message = types.LiveServerMessage.model_validate(
        {
            "usageMetadata": {
                "totalTokenCount": 17,
                "promptTokenCount": 10,
                "responseTokenCount": 7,
                "cachedContentTokenCount": 8,
                "promptTokensDetails": [{"modality": "AUDIO", "tokenCount": 10}],
            },
            "sessionResumptionUpdate": {"resumable": True, "newHandle": "fake"},
            "serverContent": {"interrupted": True, "turnComplete": True},
            "goAway": {"timeLeft": "5s"},
        }
    )
    events = translate_gemini_server_message(message, turn=3)
    assert events[:-1] == [
        UsageEvent(17, 3, turn_complete=True),
        SessionResumptionEvent("fake", True),
        InterruptedEvent(),
        ModelIdleEvent(),
    ]
    assert isinstance(events[-1], GoAwayEvent)


def test_usage_with_zero_full_components_and_incomplete_reports() -> None:
    from google.genai import types

    for fields, expected in (
        ({"totalTokenCount": 0}, 0),
        ({"promptTokenCount": 10, "cachedContentTokenCount": 5}, None),
        (
            {
                "promptTokenCount": 8,
                "responseTokenCount": 6,
                "toolUsePromptTokenCount": 3,
                "thoughtsTokenCount": 2,
                "cachedContentTokenCount": 4,
            },
            19,
        ),
    ):
        message = types.LiveServerMessage.model_validate({"usageMetadata": fields})
        assert translate_gemini_server_message(message) == [UsageEvent(expected)]


async def test_standalone_usage_and_late_replays_keep_the_generation_turn() -> None:
    from google.genai import types

    batches = iter(
        [
            [
                {"usageMetadata": {"totalTokenCount": 2}},
                {"serverContent": {"modelTurn": {"parts": []}}},
                {"serverContent": {"turnComplete": True}, "usageMetadata": {"totalTokenCount": 7}},
            ],
            [
                {"usageMetadata": {"totalTokenCount": 7}},
                {"serverContent": {"modelTurn": {"parts": []}}},
                {"serverContent": {"turnComplete": True}, "usageMetadata": {"totalTokenCount": 7}},
            ],
            [],
        ]
    )

    class Session:
        async def receive(self):
            for raw in next(batches):
                yield types.LiveServerMessage.model_validate(raw)

    adapter = GeminiLiveAdapter(api_key="fake")
    adapter._session = Session()
    reports = [event async for event in adapter.events() if isinstance(event, UsageEvent)]
    assert reports == [
        UsageEvent(2),
        UsageEvent(turn=0),
        UsageEvent(7, 0, True),
        UsageEvent(7, 0),
        UsageEvent(turn=1),
        UsageEvent(7, 1, True),
    ]


async def test_duplicated_terminal_frame_and_distinct_outputless_turn() -> None:
    from google.genai import types

    final = {
        "serverContent": {"modelTurn": {"parts": []}, "turnComplete": True},
        "usageMetadata": {"totalTokenCount": 20},
    }
    silent = {"serverContent": {"turnComplete": True}, "usageMetadata": {"totalTokenCount": 7}}
    batches = iter([[final], [final], [silent], [silent], []])

    class Session:
        async def receive(self):
            for raw in next(batches):
                yield types.LiveServerMessage.model_validate(raw)

    adapter = GeminiLiveAdapter(api_key="fake")
    adapter._session = Session()
    assert [event async for event in adapter.events() if isinstance(event, UsageEvent)] == [
        UsageEvent(20, 0, True),
        UsageEvent(20, 0, True),
        UsageEvent(7, 1, True),
        UsageEvent(7, 1, True),
    ]
