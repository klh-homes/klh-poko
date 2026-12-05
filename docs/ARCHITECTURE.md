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
- If a conversation sleeps before a background task completes, the result is retained in the Console Task Ledger (`retained_in_console`) and requeued on the next wake of the same conversation. Poko delivers the actual outcome of each task in turn. Once playback is acknowledged, subsequent wakes skip that task.

A user utterance holds report delivery through the reply's idle boundary. Gemini PCM frames have no task ID. Only one report is outstanding, and the bridge asks Poko to introduce that report with its task ID, for example “小蝸任務一回報” for `t-1`. The coordinator checks the output transcription for that introduction and requires the client to acknowledge the final sample of the same turn. An unrelated answer or acceptance acknowledgement leaves the task unheard. A silent or unconfirmed response gets one fresh-context retry before retention in the Console.

## 20ms LAN Audio Protocol (`/ws/audio`)

Binary frames carry a 17-byte network-endian (`!BIIQ`) header followed by raw PCM16 little-endian mono samples:

| Field | Type | Meaning |
|---|---|---|
| `kind` | `uint8` | `1` = client→server (`16kHz`, 640 bytes/20ms), `2` = server→client (`24kHz`, 960 bytes/20ms) |
| `stream_epoch` | `uint32` | Monotonic generation incremented on every flush/barge-in |
| `seq` | `uint32` | Monotonic sequence number within epoch |
| `sample_pos` | `uint64` | Cumulative sample offset for playback ACK and truncation |

A satellite registers with `hello(mode="standby")` and sends `wake_detected` on local inference. The existing Console hello starts Live immediately. On sleep, the satellite receives `sleep_notice` after Live disconnects and renders its farewell locally.

JSON text frames carry control signals: `hello`, `wake_detected`, `barge_in`, `playback_ack`, `flush`, `state`, `transcript`, `task_ledger`, `sleep`, and `runtime_override`.

## Persona & ACP Isolation

- `persona/` is mounted **read-only** in Docker.
- **Poko (Live)** receives `persona/SOUL.md` and the caller role in its system instructions. When a request needs 小蝸, Poko calls `delegate_task` and waits for an accepted response with a task ID before confirming the handoff.
- **小蝸 (ACP)** receives the task from Poko. At startup the service writes `persona/AGENTS.md` as the worker's `workspace/AGENTS.md` and copies `persona/skills/` to `workspace/.agents/skills/`. Both Codex and agy use that workspace. 小蝸 returns the execution result, and Poko tracks and speaks it in the originating conversation.
- `agy` and `codex-acp` each receive their own **isolated writable `HOME` subdirectory** under the single persistent `POKO_STATE_DIR` volume (`/state/agy-home`, `/state/codex-home`, `/state/workspace`) so OAuth credentials survive container replacement without mutating `persona/` or splitting into multiple Docker volumes.
- `AcpSession` discovers `configOptions` from `session/new`, sets `model` first, re-reads choices, then sets effort (`thought_level` / `reasoning_effort` / `effort`) and verifies the effective value.
- Unattended `session/request_permission` calls from background ACP jobs use a bounded auto-deny policy so jobs never hang silently.

## Caller Role & Permissions

Every audio connection carries `caller_role` (`owner` | `guest`):
- Authenticated Web Console (`POKO_OWNER_TOKEN` → HttpOnly Cookie) runs as `owner`.
- Shared-room satellites authenticate with a guest token and use the guest HA allowlist. Optional local speaker verification for owner access is a Phase 4 proposal.

## Rollout Phases

- **Phase 0**: Repo skeleton, core contracts, CI (L1/L2), and opt-in L4 runtime probe.
- **Phase 1**: End-to-end Gemini 4 Live + `agy acp` loop with Web Console (second spoken command during running ACP job + Live reconnect survival + idle report delivery), curated allowlisted HA REST tools, and L3 synthetic audio replay. (Wake-time Sonos ducking is intentionally kept out of Poko Core; if needed in Phase 4, HA automations can react to Poko wake/sleep state events.)
- **Phase 2**: Full `codex-acp` support, dynamic model/effort switching, three cancellation paths, sequential wake delivery of sleep-retained results, full `mcp.json` & `skills/` wiring.
- **Phase 3** covers single-room wake and sleep (3A, software released), the custom Hey Poko wake word (3B), multiroom wake arbitration (3C), and token-based routing across two Gemini projects with session continuity (3D). The [Phase 3 handoff](PHASE_3_HANDOFF.md) tracks the remaining work and acceptance criteria. An OpenAI Live adapter is deferred.
- **Phase 4** covers permanent Raspberry Pi 5 and conference speakerphone installation, extended room testing, and optional speaker verification.
