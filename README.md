# klh-poko

**Poko** is the live voice assistant for `klh-homes`. Talk to it through the Web Console, or say **Hey Jarvis** to the v0.1.0 room satellite. The custom **Hey Poko** wake word is planned for Phase 3B.

Poko handles the live conversation. 小蝸 gives Poko advice during the conversation and runs explicitly delegated work through the Agent Client Protocol (ACP). Kirin and Lesley share the Owner login. Poko uses a name when the speaker identifies themselves.

Poko answers general questions directly, uses Google Search for current public facts and tries HA Assist for simple device requests. When Assist cannot complete an owner's goal, Poko passes the goal, attempted operations and their results to 小蝸. 小蝸 checks uncertain side effects before acting. Ask for progress to hear the current task status, or ask a related follow-up to continue the earlier task.

Poko speaks the concrete result when idle, including partial outcomes and failures. Waking the same conversation resumes any unheard results, one at a time. Household memories are available across new conversations through Hindsight.

The [Phase 0–4 roadmap](docs/ARCHITECTURE.md#rollout-phases) summarizes each milestone. For the room tests and implementation checklists, see the [Phase 3 handoff (繁體中文)](docs/PHASE_3_HANDOFF.md).

## Architecture at a Glance

- **Fast Brain (Live Voice Adapter)**:
  - **Gemini 4 Live** (`gemini-4-live`) uses `MINIMAL` thinking by default, with native `WHEN_IDLE` scheduling, context compression and session resumption. Set `GEMINI_API_KEY` for one project. To balance new wakes by monthly token usage, set `GEMINI_SECONDARY_API_KEY` from a second Google Cloud project. Each awake conversation stays with its selected project while it is healthy. [Routing and recovery](docs/PHASE_3_HANDOFF.md#3d依-token-用量分配兩個-gemini-專案)
- **小蝸 (one ACP session per concurrent job)**:
  - Homelab sets `POKO_BRAIN_ADAPTER=codex`, which selects **`codex-acp`** with Terra and medium effort. The bundled persona defaults to **`agy acp`** with Hydrogen and high effort when the environment override is absent.
  - Dynamically discovers ACP `configOptions` after `session/new` (sets `model`, re-reads choices, sets `thought_level` / `reasoning_effort`, verifies effective value).
- **Persona & Workspace (`persona/`)**:
  - The release image packages `persona.yaml`, `SOUL.md`, `AGENTS.md`, `mcp.json`, and `skills/` in `/persona`. Local Compose mounts the checkout's persona directory read-only.
  - Edit **`persona/SOUL.md` for Poko**. It guides the Live conversation, including when Poko uses `consult_snail` for advice or `delegate_task` for background work.
  - Edit **`persona/AGENTS.md` for 小蝸**. Background ACP sessions load these instructions to use skills and MCP tools. Inline consultations run in a private workspace and receive the question, facts and recent context from Poko.
  - Single persistent state volume (`POKO_STATE_DIR`, `/state` in Docker) housing isolated writable CLI homes (`agy-home/`, `codex-home/`) and the materialized `workspace/` view.
- **Audio & Web Console**:
  - Unified `/ws/audio` LAN WebSocket carrying 20ms PCM frames (`16kHz` in / `24kHz` out) with `stream_epoch`, `seq`, `sample_pos`, and playback ACK.
  - Embedded static Web Debug Console (`/`) using browser `AudioWorklet` + WebRTC AEC, protected by `POKO_OWNER_TOKEN`.
- **Smart Home**:
  - Fast Live voice commands use Home Assistant's native Assist MCP (`/api/mcp/assist`, `home.mode: assist_mcp`) with Owner/Guest role guardrails (legacy REST `home_control` remains available via `home.mode: rest`); full community `ha-mcp` runs behind the ACP slow brain.

### 預約冷氣防霉關機

在 HA 將 `script.ac_schedule_shutdown` 暴露給 Assist 後，Poko 可直接處理「三小時後關主臥冷氣」、「查主臥的關機時間」或「取消主臥冷氣預約」。房間衛星預設取得 owner 語音權限；若將伺服器的 `POKO_SATELLITE_ROLE` 設為 `guest`，該衛星套用 guest 的工具限制。到期由 HA 呼叫冷氣 proxy，Poko 可照常休眠。

在 `persona.yaml` 的 `home.satellite_areas` 將實際 `POKO_SATELLITE_ID` 對應到 HA 房間 ID。使用者指定的房間優先。未指定且裝置無房間資料時，HA 可依唯一運作中的冷氣排程；目標不明時 Poko 會詢問房間。

## Household memory and HA skills

Set `HINDSIGHT_MCP_URL` to the Streamable HTTP endpoint already scoped to the `shared-poko` bank, and `HINDSIGHT_MCP_TOKEN` to the household bearer. Both settings enable the optional `hindsight` server for 小蝸. Its independent community HA server uses `HA_MCP_URL`, plus `HA_MCP_TOKEN` if that endpoint requires a bearer token. Poko's own Assist tools use `HA_URL` and `HA_TOKEN`.

The persona ships `skills/poko-family-memory/SKILL.md`. The server release image also includes the HA best-practices skill. For a local development image, mount the complete skill directory, including its references, read-only at `/persona/skills/home-assistant-best-practices` before startup. For background jobs, both adapters use the generated workspace and receive the same enabled MCP servers in ACP `session/new`. ACP children create private files and run with dedicated, owner-accessible HOME directories.

## Quickstart (Local Dev)

```bash
uv sync --frozen --group dev
uv run pytest
cp .env.example .env
# Set POKO_OWNER_TOKEN (e.g. `openssl rand -hex 32`) in .env before starting,
# or for loopback-only dev set POKO_HOST=127.0.0.1 and POKO_INSECURE_DEV_MODE=true.
# For a spoken reply, set GEMINI_API_KEY in .env.
uv run klh-poko
```

Open `http://localhost:8765/healthz` and check `live_configured` and `console_mounted`. Then open `http://localhost:8765/`, select **Login** with your owner token (skip login in loopback dev mode), select **Start Mic**, allow microphone access and ask a short question. Use HTTPS when opening the Console from another device. An authenticated Console connection wakes Live immediately. **Sleep** closes Live while keeping the conversation open for the next wake. **Stop Mic** releases the browser audio device.

### 當場請教小蝸

Poko 直接回答日常問題，透過 Google Search 查即時公開資料，並用 Assist 執行簡單家電指令。若需要替你權衡多個條件，它會把最新問題、偏好與已查得的事實交給小蝸的唯讀諮詢，原來的聲音接著說出建議。你明確要求長時間調查時，Poko 仍會建立背景任務。[分工與驗收](docs/CONSULT.md)

以 owner 開啟 `/?timings` 可以查看最近 32 輪的延遲。這個頁面可在麥克風關閉時使用。播放 ACK 記錄的是伺服器收到客戶端播放進度的時間，只有伺服器送出音訊的紀錄時會另外標示。

### Gemini project usage

Open `/?usage` directly and log in as owner to see UTC monthly tokens for both projects. Opening the page or choosing **重新整理** reads the local ledger once. This view works with the microphone off and creates no Live session. With a single configured key the page reports that dual-project accounting is disabled.

### Room wake calibration

Open `/?calibration` directly or select **選房校準** in the Console. Sign in with the owner token, including in loopback dev mode. This view uses HTTP only and leaves the microphone idle. Compare repeated same-utterance and simultaneous independent wakes from two standby rooms, then refresh **最近選房** to inspect room confidence, the winning room, matching bands, correlation and signed alignment lag.

| Server setting | Deployment default | Allowed range |
| --- | --- | --- |
| Election window | `POKO_WAKE_WINDOW_MS` (180 ms) | 0–1000 ms, 0 disables arbitration |
| Maximum signature lag | 160 ms | 0–320 ms in 20 ms steps |
| Minimum normalized correlation | 0.94 | 0.5–1 |
| Required matching bands | 3 of 4 | 1–4 |
| Minimum standard deviation per band at both microphones | 3 dB | 0.1–32 dB |

The server atomically saves overrides in `POKO_STATE_DIR/room-arbitration.json`. Each election keeps its starting settings. **還原部署預設值** clears the overrides. The last 32 completed elections are held in memory, with up to 16 candidates and 16 pair comparisons shown per election. For each pair, the score is the correlation of the weakest band needed to qualify at the best alignment. A positive lag compares the first room with later frames in the second room. Direct wakes (single room, legacy client or disabled window) skip elections. Each satellite tunes its own wake-word sensitivity through `POKO_WAKE_THRESHOLD`.


## Release images

A published GitHub Release with a `v` tag builds and tests the following images on native runners. Both images receive the same version tag after all three builds pass.

| Image | Linux platforms |
| --- | --- |
| `ghcr.io/klh-homes/klh-poko` | amd64 |
| `ghcr.io/klh-homes/klh-poko-satellite` | amd64, arm64 |

Homelab deployed `ghcr.io/klh-homes/klh-poko:v0.1.0` with the existing `poko_state:/state` volume to retain ACP logins. The release image runs as UID 1000 and includes Codex, codex-acp, agy, the packaged persona and its skills. On the satellite, use the matching release's `compose.yaml` and set `POKO_SATELLITE_VERSION` to the same tag. For production settings and first-time CLI login, see the [Homelab deployment guide](https://github.com/klh-homes/klh-homelab/tree/main/klh-poko#readme).

## Local wake-word satellite

The [klh-poko-satellite Rust client for Linux](satellite/README.md) listens locally for Hey Jarvis and connects to Live on detection. The Web Console also supports manual wake.

## Testing Layers

- **L1 Unit (`tests/unit/`)**: Monotonic-clock state machine, Task Ledger, 20ms PCM framing, HA fast tools, persona loader. `$0`, runs in CI.
- **L2 Protocol Contract (`tests/contract/`)**: Loopback WebSocket auth/framing + scripted Fake Live ↔ real fake ACP child process (NDJSON) testing end-to-end non-blocking delegation, second spoken command during ACP execution, `GoAway` reconnect reconciliation, `WHEN_IDLE` report delivery, 3 cancellation paths, and subprocess I/O resilience. `$0`, runs in CI.
- **L3 Audio Replay (`tests/audio/`)**: Synthetic 16kHz/24kHz PCM replay harness testing speech RMS VAD, `<50ms` local barge-in flush, stale-epoch filtering, and playback ACK accounting. `$0`, runs in CI.
- **L4 Live probes** check the model and effort options advertised by each real ACP CLI and the time to first audio from Gemini. CI runs offline. To opt in locally, make the relevant CLIs available on `PATH`, set their authenticated `POKO_AGY_HOME` / `POKO_CODEX_HOME` as needed, and export `GEMINI_API_KEY` for the voice probe. Run `uv run pytest -m live -o addopts="" -rs tests/live` to see results and any skip reasons. [Probe definitions](tests/live/test_phase0_probe.py)
