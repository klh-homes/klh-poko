# klh-poko

**Poko** (`Hey Poko`) is a standalone, low-latency, full-duplex Live Voice Agent for `klh-homes`.

It pairs a fast speech-to-speech Live Voice layer with an asynchronous, non-blocking **Agent Client Protocol (ACP)** slow brain so you can keep conversing naturally while complex tasks (MCP tools, skills, multi-step analysis) run in the background and report back when you pause.

## Architecture at a Glance

- **Fast Brain (Live Voice Adapter)**:
  - Primary: **Gemini 4 Live** (`gemini-4-live`, default `MINIMAL` thinking for ~0.39s TTFA + native `WHEN_IDLE`, with `context_window_compression` & `session_resumption`).
  - Secondary (Phase 3): **OpenAI Live** (`gpt-live-1.1` via `/v1/live/sessions`, configurable).
- **Slow Brain (ACP Manager — 1 session per concurrent job)**:
  - Primary: unmodified **`agy acp`** (Antigravity CLI running `gemini-4-hydrogen` / selectable model & effort).
  - Secondary: **`codex-acp`** (OpenAI models & effort).
  - Dynamically discovers ACP `configOptions` after `session/new` (sets `model`, re-reads choices, sets `thought_level` / `reasoning_effort`, verifies effective value).
- **Persona & Workspace (`persona/`)**:
  - Read-only mounted `persona.yaml`, `SOUL.md`, `AGENTS.md`, `mcp.json`, and `skills/`.
  - Single persistent state volume (`POKO_STATE_DIR`, `/state` in Docker) housing isolated writable CLI homes (`agy-home/`, `codex-home/`) and the materialized `workspace/` view.
- **Audio & Web Console**:
  - Unified `/ws/audio` LAN WebSocket carrying 20ms PCM frames (`16kHz` in / `24kHz` out) with `stream_epoch`, `seq`, `sample_pos`, and playback ACK.
  - Embedded static Web Debug Console (`/`) using browser `AudioWorklet` + WebRTC AEC, protected by `POKO_OWNER_TOKEN`.
- **Smart Home**:
  - Fast Live voice commands use Home Assistant's native Assist MCP (`/api/mcp/assist`, `home.mode: assist_mcp`) with Owner/Guest role guardrails (legacy REST `home_control` remains available via `home.mode: rest`); full community `ha-mcp` runs behind the ACP slow brain.

See [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) for the full design and rollout phases.

## Quickstart (Local Dev)

```bash
cp .env.example .env
# Set POKO_OWNER_TOKEN (e.g. `openssl rand -hex 32`) in .env before starting,
# or for loopback-only dev set POKO_HOST=127.0.0.1 and POKO_INSECURE_DEV_MODE=true.
uv sync --group dev
uv run pytest
uv run klh-poko
```

## Testing Layers

- **L1 Unit (`tests/unit/`)**: Monotonic-clock state machine, Task Ledger, 20ms PCM framing, HA fast tools, persona loader. `$0`, runs in CI.
- **L2 Protocol Contract (`tests/contract/`)**: Loopback WebSocket auth/framing + scripted Fake Live ↔ real fake ACP child process (NDJSON) testing end-to-end non-blocking delegation, second spoken command during ACP execution, `GoAway` reconnect reconciliation, `WHEN_IDLE` report delivery, 3 cancellation paths, and subprocess I/O resilience. `$0`, runs in CI.
- **L3 Audio Replay (`tests/audio/`)**: Synthetic 16kHz/24kHz PCM replay harness testing speech RMS VAD, `<50ms` local barge-in flush, stale-epoch filtering, and playback ACK accounting. `$0`, runs in CI.
- **L4 Live Probe (`tests/live/`)**: Opt-in real runtime verification (`uv run pytest -m live -o addopts="" -s`). Excluded by default and from CI.
