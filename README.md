# klh-poko

**Poko** (`Hey Poko`) is a standalone, low-latency, full-duplex Live Voice Agent for `klh-homes`.

Poko handles the live conversation. 小蝸 runs background tasks through the Agent Client Protocol (ACP). Kirin and Lesley share the Owner login. Poko uses a name when the speaker identifies themselves.

Poko answers general questions directly, uses Google Search for current public facts and tries HA Assist for simple device requests. When Assist cannot complete an owner's goal, Poko passes the goal, attempted operations and their results to 小蝸. 小蝸 checks uncertain side effects before acting. Ask for progress to hear the current task status, or ask a related follow-up to continue the earlier task.

Poko speaks the concrete result when idle, including partial outcomes and failures. Waking the same conversation resumes any unheard results, one at a time. Household memories are available across new conversations through Hindsight.

For the current release, remaining room tests, and the implementation and acceptance criteria for 3A–3D, see the [Phase 3 handoff (繁體中文)](docs/PHASE_3_HANDOFF.md).

## Architecture at a Glance

- **Fast Brain (Live Voice Adapter)**:
  - Primary: **Gemini 4 Live** (`gemini-4-live`, default `MINIMAL` thinking for ~0.39s TTFA + native `WHEN_IDLE`, with `context_window_compression` & `session_resumption`).
  - An **OpenAI Live** adapter is deferred. Phase 3D uses Gemini Live across two Google Cloud projects.
- **小蝸 (one ACP session per concurrent job)**:
  - Primary: unmodified **`agy acp`** (Antigravity CLI running `gemini-4-hydrogen` / selectable model & effort).
  - Secondary: **`codex-acp`** (Terra with medium effort by default).
  - Dynamically discovers ACP `configOptions` after `session/new` (sets `model`, re-reads choices, sets `thought_level` / `reasoning_effort`, verifies effective value).
- **Persona & Workspace (`persona/`)**:
  - Read-only mounted `persona.yaml`, `SOUL.md`, `AGENTS.md`, `mcp.json`, and `skills/`.
  - Edit **`persona/SOUL.md` for Poko**. It guides the Live conversation, tool selection, and when Poko calls `delegate_task`.
  - Edit **`persona/AGENTS.md` for 小蝸**. It guides how the ACP worker uses skills and MCP tools to complete an assigned task and return its result to Poko.
  - Single persistent state volume (`POKO_STATE_DIR`, `/state` in Docker) housing isolated writable CLI homes (`agy-home/`, `codex-home/`) and the materialized `workspace/` view.
- **Audio & Web Console**:
  - Unified `/ws/audio` LAN WebSocket carrying 20ms PCM frames (`16kHz` in / `24kHz` out) with `stream_epoch`, `seq`, `sample_pos`, and playback ACK.
  - Embedded static Web Debug Console (`/`) using browser `AudioWorklet` + WebRTC AEC, protected by `POKO_OWNER_TOKEN`.
- **Smart Home**:
  - Fast Live voice commands use Home Assistant's native Assist MCP (`/api/mcp/assist`, `home.mode: assist_mcp`) with Owner/Guest role guardrails (legacy REST `home_control` remains available via `home.mode: rest`); full community `ha-mcp` runs behind the ACP slow brain.

See [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) for the full design and rollout phases.

## Household memory and HA skills

Set `HINDSIGHT_MCP_URL` to the Streamable HTTP endpoint already scoped to the `shared-poko` bank, and `HINDSIGHT_MCP_TOKEN` to the household bearer. Both settings enable the optional `hindsight` server for 小蝸. The independent community HA server uses `HA_MCP_URL` and `HA_MCP_TOKEN`.

The persona ships `skills/poko-family-memory/SKILL.md`. The server release image also includes the HA best-practices skill. For a local development image, mount the complete skill directory, including its references, read-only at `/persona/skills/home-assistant-best-practices` before startup. Both adapters use the generated workspace and receive the same enabled MCP servers in ACP `session/new`. ACP children create private files and run with dedicated, owner-accessible HOME directories.

## Quickstart (Local Dev)

```bash
cp .env.example .env
# Set POKO_OWNER_TOKEN (e.g. `openssl rand -hex 32`) in .env before starting,
# or for loopback-only dev set POKO_HOST=127.0.0.1 and POKO_INSECURE_DEV_MODE=true.
uv sync --group dev
uv run pytest
uv run klh-poko
```

## Release images

A published GitHub Release with a `v` tag builds and tests the following images on native runners. Both images receive the same version tag after all three builds pass.

| Image | Linux platforms |
| --- | --- |
| `ghcr.io/klh-homes/klh-poko` | amd64 |
| `ghcr.io/klh-homes/klh-poko-satellite` | amd64, arm64 |

For example, given a published `v0.1.0` release, Homelab can use `image: ghcr.io/klh-homes/klh-poko:v0.1.0` in Compose. Keep the server environment and the existing `poko_state:/state` volume to reuse ACP logins. The image runs as UID 1000 and includes Codex, codex-acp, agy, the packaged persona and its skills. On the satellite, use the matching release's `compose.yaml` and set `POKO_SATELLITE_VERSION` to the same tag.

## Local wake-word satellite

The [klh-poko-satellite Rust client for Linux](satellite/README.md) listens locally for Hey Jarvis and connects to Live on detection. The Web Console also supports manual wake.

## Testing Layers

- **L1 Unit (`tests/unit/`)**: Monotonic-clock state machine, Task Ledger, 20ms PCM framing, HA fast tools, persona loader. `$0`, runs in CI.
- **L2 Protocol Contract (`tests/contract/`)**: Loopback WebSocket auth/framing + scripted Fake Live ↔ real fake ACP child process (NDJSON) testing end-to-end non-blocking delegation, second spoken command during ACP execution, `GoAway` reconnect reconciliation, `WHEN_IDLE` report delivery, 3 cancellation paths, and subprocess I/O resilience. `$0`, runs in CI.
- **L3 Audio Replay (`tests/audio/`)**: Synthetic 16kHz/24kHz PCM replay harness testing speech RMS VAD, `<50ms` local barge-in flush, stale-epoch filtering, and playback ACK accounting. `$0`, runs in CI.
- **L4 Live Probe (`tests/live/`)**: Opt-in real runtime verification (`uv run pytest -m live -o addopts="" -s`). Excluded by default and from CI.
