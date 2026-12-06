# klh-poko Architecture

## Design Goals

1. **Full-duplex, low-latency voice UX**: ~0.4s first-audio response via a Live speech-to-speech model (`gemini-4-live`), with instant local barge-in flush (<50ms client playout cutoff).
2. **Non-blocking dual-brain delegation**: Continue talking while complex tasks execute asynchronously in an ACP slow brain (`agy acp` / `codex-acp`) with full MCP and skills access, reporting back when idle (`WHEN_IDLE`).
3. **Hardware-decoupled transport**: A single LAN WebSocket (`/ws/audio`) serves the embedded Web Debug Console and the Rust room satellite with identical audio framing.
4. **Provider swappability without leaky abstractions**: Strict boundaries between `conversation`, `audio`, `live`, `acp`, and `home`.

## Independent Lifetimes & Task Ledger

Instead of a single linear state machine, `ConversationCoordinator` tracks three independent lifetimes:

- **Microphone activity** (`mic_active`)
- **Model generation** (`model_active`)
- **Local client playback** (`playback_active`, plus `played_sample_pos` from client playback ACKs)

Every delegated background job is recorded in `TaskLedger`, keyed by `(conversation_id, task_id)`, storing `provider_call_id`, `exec_status`, `delivery_status`, and `played_samples`.

### Three Cancellation Paths

1. **Ordinary barge-in / "stop"**: Immediately increments `stream_epoch`, sends `flush` so the client AudioWorklet drops buffered and TCP-queued old-epoch audio, returns an unheard report to the idle queue and marks a confirmed report with acknowledged audio as `partially_played`, and **preserves** unrelated running ACP jobs.
2. **Explicit task cancellation ("cancel that task")**: Sends ACP `session/cancel` to the owning ACP session (1 ACP session per concurrent job), resolves any pending permission request as cancelled, and marks the task `cancelled` / `suppressed`.
3. **Provider `toolCallCancellation`**: Cancels only the listed `provider_call_id`s and suppresses late reports.

### Reconnect & Sleep Continuity

- On Gemini `GoAway` / reconnect, `resumable` may be `false` mid-turn or mid-tool-call. `TaskLedger.reconcile_reconnect()` checks which completed/undelivered tasks lost their original `provider_call_id` and schedules them for fresh-context delivery once idle—never blindly re-dispatching home actions with unknown side effects.
- Sleep closes the provider session and clears its resumption handle. The client WebSocket stays open, so the next wake keeps its `conversation_id` and can deliver unheard results from the in-memory task ledger. Poko delivers each outcome in turn and records its playback acknowledgement. Reloading the Console or reconnecting a satellite's WebSocket creates a new conversation. Household memories stored through Hindsight can be recalled across those conversations.

A user utterance holds report delivery through the reply's idle boundary. Only one report is outstanding at a time, and Poko announces it naturally by topic without reading internal task IDs aloud. The coordinator rejects handoff-acceptance echoes and silent turns, requires the client to acknowledge the final sample of the reporting turn, and gives a silent or unconfirmed response one fresh-context retry before retention in the Console. Calling `dismiss_pending_reports` immediately flushes active playback and suppresses all speaking, queued, and retained reports without cancelling still-running background jobs.

## 20ms LAN Audio Protocol (`/ws/audio`)

Binary frames carry a 17-byte network-endian (`!BIIQ`) header followed by raw PCM16 little-endian mono samples:

| Field | Type | Meaning |
|---|---|---|
| `kind` | `uint8` | `1` = client→server (`16kHz`, 640 bytes/20ms), `2` = server→client (`24kHz`, 960 bytes/20ms) |
| `stream_epoch` | `uint32` | Monotonic generation incremented on every flush/barge-in |
| `seq` | `uint32` | Monotonic sequence number within epoch |
| `sample_pos` | `uint64` | Cumulative sample offset for playback ACK and truncation |

A satellite registers with `hello(mode="standby")` and sends `wake_detected` on local inference. The existing Console hello starts Live immediately. On sleep, the satellite receives `sleep_notice` after Live disconnects and renders its farewell locally.

| Direction | JSON messages |
| --- | --- |
| Client → server | `hello`, `wake_detected`, `barge_in`, `playback_ack`, `cancel_task`, `sleep`, `runtime_override` |
| Server → client | `state`, `flush`, `transcript`, `task_ledger`, `search_grounding`, `sleep_notice` and `wake_suppressed` (standby satellite) |

## Persona & ACP Isolation

- Local Compose mounts `persona/` read-only. The server release packages it in the image and runs as the unprivileged `poko` user.
- **Poko (Live)** receives `persona/SOUL.md` and the caller role in its system instructions. When a request needs background execution, Poko calls `delegate_task` and waits for an accepted response with a task ID before confirming in first person.
- **Background ACP worker** receives the task from Poko. At startup the service writes `persona/AGENTS.md` as the worker's `workspace/AGENTS.md` and copies `persona/skills/` to `workspace/.agents/skills/`. Both Codex and agy use that workspace. The worker returns the final execution result (`last_message_only=True`), and Poko tracks and speaks it naturally in the originating conversation without mentioning internal task IDs or a second assistant.
- `agy` and `codex-acp` each receive their own **isolated writable `HOME` subdirectory** under the single persistent `POKO_STATE_DIR` volume (`/state/agy-home`, `/state/codex-home`, `/state/workspace`) so OAuth credentials survive container replacement without mutating `persona/` or splitting into multiple Docker volumes.
- `AcpSession` discovers `configOptions` from `session/new`, sets `model` first, re-reads choices, then sets effort (`thought_level` / `reasoning_effort` / `effort`) and verifies the effective value.
- Unattended `session/request_permission` calls from background ACP jobs use a bounded auto-deny policy so jobs never hang silently.

## Caller Role & Permissions

Until speaker identification ships, anyone speaking through a satellite authenticated with `POKO_SATELLITE_TOKEN` has the `owner` voice role for Poko's HA tools and background ACP tasks. The role alone gives Poko no basis for attributing personal preferences to Kirin or Lesley. The configured HA area helps Poko resolve room-relative commands.

Console management requires `POKO_OWNER_TOKEN` or its login cookie. An owner can simulate the `guest` voice role in the Console to test the guest HA allowlist and the `permissions.guest_can_delegate` policy.

### Phase 4 speaker identification

Phase 4 is complete only after the installed Raspberry Pi 5 and conference speakerphone can identify Kirin and Lesley and return **unknown** for an unrecognized or uncertain voice. The proposed implementation uses a pretrained sherpa-onnx speaker embedding model on the Pi. Each person enrolls with several short phrases. On each spoken command, the satellite compares the utterance to the enrolled voices. A short, overlapping or ambiguous sample can return unknown. The next speaker in the conversation gets a fresh decision.

Once Phase 4 ships, the server must grant `owner` for an utterance recognized as Kirin or Lesley and `guest` for a visitor, an uncertain match or an unavailable recognizer. Poko's HA tool calls and background ACP tasks must use the originating utterance's role. A new speaker's next command gets its own role, even in the same Live session.

For room acceptance, record correct matches, wrong-person matches and unknown results at the usual speaking distance. Include a visitor, a speaker change during a conversation, TV dialogue and a recording of an enrolled speaker. Verify that a visitor following an owner gets guest tool and delegation permissions. Repeat with recognition unavailable.

## Rollout Phases

| Phase | Scope | Status at v0.1.0 |
| --- | --- | --- |
| 0 | Establish the repository, audio and agent contracts, offline CI and opt-in probes for the real providers. | Delivered. [Test layers](../README.md#testing-layers) |
| 1 | Talk to Gemini Live in the Web Console, use allowlisted HA tools, and continue speaking while an agy job runs. Reconnect and deliver the job result when idle. | Delivered. [Bridge contract tests](../tests/contract/test_live_bridge_contract.py) |
| 2 | Add Codex ACP, model and effort selection, cancellation, HA delegation, skills and shared household memory. Speak each retained result on wake and mark it delivered after its playback acknowledgement. | Delivered. [Production acceptance record](PHASE_3_HANDOFF.md#已交付的基準) |
| 3 | Wake and sleep in one room (3A), train Hey Poko (3B), coordinate multiple rooms (3C), and balance new Live sessions across two Gemini projects by token usage (3D). | 3A software released, room acceptance pending. 3B training and 3C room acceptance pending. 3D routing tested offline, two real projects pending. [Handoff and acceptance criteria](PHASE_3_HANDOFF.md) |
| 4 | Install the Raspberry Pi 5 and USB conference speakerphone permanently, verify audio, resource use and reliability over extended operation, and deliver local speaker identification. HA automations can add speaker ducking at wake if needed. | Planned. Requires [speaker identification and room acceptance](#phase-4-speaker-identification). The released satellite can already be used for the 3A room test. [Satellite setup](../satellite/README.md) |

The OpenAI Live adapter is deferred. Gemini is the voice provider for Phase 3.
