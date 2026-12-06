# klh-poko

**Poko** is the live voice assistant for `klh-homes`. Talk to it through the Web Console, or say **Hey Jarvis** to the v0.1.0 room satellite. The custom **Hey Poko** wake word is planned for Phase 3B.

Poko is a single unified voice assistant for the household. Behind the scenes it combines a low-latency Live voice session with an Agent Client Protocol (ACP) slow brain for read-only deep analysis (`consult_brain`) and background execution (`delegate_task`), speaking to the caller consistently in first person as Poko. Kirin and Lesley share the Owner login. Poko uses a name when the speaker identifies themselves.

Poko answers general questions directly, uses Google Search for current public facts and tries HA Assist for simple device requests. When Assist cannot complete an owner's goal, Poko continues the work in the background via ACP with the goal, attempted operations and their results, checking uncertain side effects before acting. Ask for progress to hear the current task status, or ask a related follow-up to continue the earlier task.

Poko speaks the concrete result naturally when idle, including partial outcomes and failures. Waking the same conversation resumes any unheard results, one at a time. Household memories are available across new conversations through Hindsight.

The [Phase 0–4 roadmap](docs/ARCHITECTURE.md#rollout-phases) summarizes each milestone. For the room tests and implementation checklists, see the [Phase 3 handoff (繁體中文)](docs/PHASE_3_HANDOFF.md).

## Architecture at a Glance

- **Fast Brain (Live Voice Adapter)**:
  - **Gemini 4 Live** (`gemini-4-live`) uses `MINIMAL` thinking by default, with native `WHEN_IDLE` scheduling, context compression and session resumption. Set `GEMINI_API_KEY` for one project. To balance new wakes by monthly token usage, set `GEMINI_SECONDARY_API_KEY` from a second Google Cloud project. Each awake conversation stays with its selected project while it is healthy. [Routing and recovery](docs/PHASE_3_HANDOFF.md#3d依-token-用量分配兩個-gemini-專案)
- **Slow Brain / Background ACP (one ACP session per concurrent job)**:
  - Homelab sets `POKO_BRAIN_ADAPTER=codex`, which selects **`codex-acp`** with Terra and medium effort. The bundled persona defaults to **`agy acp`** with Hydrogen and high effort when the environment override is absent.
  - Dynamically discovers ACP `configOptions` after `session/new` (sets `model`, re-reads choices, sets `thought_level` / `reasoning_effort`, verifies effective value).
- **Persona & Workspace (`persona/`)**:
  - The release image packages `persona.yaml`, `SOUL.md`, `AGENTS.md`, `mcp.json`, and `skills/` in `/persona`. Local Compose mounts the checkout's persona directory read-only.
  - Edit **`persona/SOUL.md` for Poko's Live voice policy**. It guides the Live conversation, including when Poko uses `consult_brain` for read-only analysis or `delegate_task` for background work.
  - Edit **`persona/AGENTS.md` for Poko's background ACP worker**. Background ACP sessions load these instructions to use skills and MCP tools. Inline consultations run in a private workspace and receive the question, facts and recent context from Poko.
  - Single persistent state volume (`POKO_STATE_DIR`, `/state` in Docker) housing isolated writable CLI homes (`agy-home/`, `codex-home/`) and the materialized `workspace/` view.
- **Audio & Web Console**:
  - Unified `/ws/audio` LAN WebSocket carrying 20ms PCM frames (`16kHz` in / `24kHz` out) with `stream_epoch`, `seq`, `sample_pos`, and playback ACK.
  - Embedded static Web Debug Console (`/`) using browser `AudioWorklet` + WebRTC AEC, protected by `POKO_OWNER_TOKEN`.
- **Smart Home**:
  - Fast Live voice commands use Home Assistant's native Assist MCP (`/api/mcp/assist`, `home.mode: assist_mcp`) with Owner/Guest role guardrails (legacy REST `home_control` remains available via `home.mode: rest`); full community `ha-mcp` runs behind the ACP slow brain.

### 房間衛星的語音權限

聲紋辨識上線前，任何人透過已驗證的衛星說話，都可以用 owner 語音權限操作 HA、使用深度分析或啟動背景任務。Poko 需要區分 Kirin 與 Lesley 的個人偏好時，會詢問說話者。登入 Console 管理功能需要獨立的 owner 憑證。[Phase 4 逐句授權規劃](docs/ARCHITECTURE.md#phase-4-speaker-identification)

在 `persona.yaml` 的 `home.satellite_areas` 將 `POKO_SATELLITE_ID` 對應到 HA 房間 ID。說「開燈」時，Poko 可使用衛星所在房間；說「開餐廳的燈」時，以明說的餐廳為準。目標仍不明確時，Poko 會先問。

## Household memory and HA skills

Set `HINDSIGHT_MCP_URL` to the Streamable HTTP endpoint already scoped to the `shared-poko` bank, and `HINDSIGHT_MCP_TOKEN` to the household bearer. Both settings enable the optional `hindsight` server for Poko's background ACP worker. Its independent community HA server uses `HA_MCP_URL`, plus `HA_MCP_TOKEN` if that endpoint requires a bearer token. Poko's own Assist tools use `HA_URL` and `HA_TOKEN`.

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

### 房間倒數計時器

對支援計時的衛星說「煮麵計時十分鐘」，再說「還剩多久」、「再加兩分鐘」或「取消煮麵計時器」。有多個符合的計時器時，Poko 會詢問名稱。每個裝置可有 16 個計時器，每筆最長 24 小時。兩個房間的計時器各自管理。

Poko 把截止時間存入 state volume 的 SQLite，等裝置確認已排好本地鈴聲才回覆成功。預設 30 秒的閒置休眠照常運作；倒數及到點的三聲提示音都在裝置端處理。已排好的衛星可在網路中斷時響鈴；裝置重啟後重新連線會恢復尚未到期的計時器，關機期間錯過的響鈴不會重播。

Web Console 使用目前分頁的音訊輸出。第一次點 **Start Mic** 會啟用播放；停止麥克風後仍可響鈴。請保持分頁開啟、裝置可播放音訊，瀏覽器或作業系統暫停分頁時可能延遲或錯過提示。舊版衛星不會取得本地計時工具。

### 當場深度分析

Poko 直接回答日常問題，透過 Google Search 查即時公開資料，並用 Assist 執行簡單家電指令。若需要替你權衡多個條件，它會透過唯讀的 `consult_brain` 進行深度分析，再用原本的聲音直接說出建議；對使用者而言全程只有單一助理 Poko。需要長時間調查或呼叫完整 MCP 工具時，Poko 會在背景建立任務。[分工與驗收](docs/CONSULT.md)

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
