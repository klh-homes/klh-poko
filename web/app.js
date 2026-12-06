import { applyTimerSchedule, enableTimerAudio, timerDevice } from "./timers.js";
import { openCalibration } from "./calibration.js";
import { openTimings } from "./timings.js";
import { openUsage } from "./usage.js";

const query = new URLSearchParams(location.search);
const ownerViews = { usage: openUsage, calibration: openCalibration, timings: openTimings };
const view = Object.keys(ownerViews).find((key) => query.has(key)) ?? "voice";
const HEADER_SIZE = 17;
const FRAME_KIND_CLIENT_PCM16K = 1;
const FRAME_KIND_SERVER_PCM24K = 2;

const els = {
  connDot: document.getElementById("connDot"),
  rolePill: document.getElementById("rolePill"),
  loginBtn: document.getElementById("loginBtn"),
  wakeBtn: document.getElementById("wakeBtn"),
  sleepBtn: document.getElementById("sleepBtn"),
  toggleMicBtn: document.getElementById("toggleMicBtn"),
  interruptBtn: document.getElementById("interruptBtn"),
  transcriptLog: document.getElementById("transcriptLog"),
  taskList: document.getElementById("taskList"),
  mEpoch: document.getElementById("mEpoch"),
  mPlayed: document.getElementById("mPlayed"),
  mFlush: document.getElementById("mFlush"),
  mState: document.getElementById("mState"),
  liveThinking: document.getElementById("liveThinking"),
  brainAdapter: document.getElementById("brainAdapter"),
  brainEffort: document.getElementById("brainEffort"),
  brainModel: document.getElementById("brainModel"),
  simRole: document.getElementById("simRole"),
  loginDialog: document.getElementById("loginDialog"),
  loginForm: document.getElementById("loginForm"),
  tokenInput: document.getElementById("tokenInput"),
  cancelLoginBtn: document.getElementById("cancelLoginBtn"),
};

let ws = null;
let audioCtx = null;
let workletNode = null;
let mediaStream = null;
let micStarting = false;
let streamEpoch = 0;
let outSeq = 0;
let captureSamplePos = 0;
let playedSamplePos = 0;
let isAwake = false;
let flushStartMs = null;
let captureCarry = new Int16Array(0);

function logLine(role, text) {
  const div = document.createElement("div");
  div.className = `log-item ${role}`;
  div.textContent = `[${role === "assistant" ? "Poko" : role}] ${text}`;
  els.transcriptLog.appendChild(div);
  els.transcriptLog.scrollTop = els.transcriptLog.scrollHeight;
}

function showSearchGrounding(msg) {
  const item = document.createElement("div");
  item.className = "log-item system";
  item.textContent = ["Google Search", ...msg.queries].join(" · ");
  for (const source of msg.sources) {
    if (!/^https?:\/\//i.test(source.uri)) continue;
    const link = document.createElement("a");
    link.href = source.uri;
    link.textContent = source.title;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    item.append(document.createTextNode(" · "), link);
  }
  if (msg.suggestions_html) {
    const suggestions = document.createElement("iframe");
    suggestions.title = "Google Search suggestions";
    suggestions.setAttribute("sandbox", "allow-popups allow-popups-to-escape-sandbox");
    suggestions.referrerPolicy = "no-referrer";
    suggestions.srcdoc = msg.suggestions_html;
    item.append(suggestions);
  }
  els.transcriptLog.appendChild(item);
  els.transcriptLog.scrollTop = els.transcriptLog.scrollHeight;
}

function renderTasks(tasks) {
  els.taskList.replaceChildren();
  if (!tasks.length) {
    const empty = document.createElement("p");
    empty.className = "muted";
    empty.textContent = "目前沒有背景任務。";
    els.taskList.appendChild(empty);
    return;
  }
  for (const t of tasks) {
    const card = document.createElement("div");
    card.className = "task-card";

    const header = document.createElement("header");
    const title = document.createElement("strong");
    const state = t.consult_deferred && t.exec_status === "running" ? "分析中，稍後回報" : t.exec_status;
    title.textContent = `#${t.task_id} (${state})`;
    const statusPill = document.createElement("span");
    statusPill.className = "pill";
    statusPill.textContent = String(t.delivery_status ?? "");
    header.append(title, statusPill);
    card.appendChild(header);

    const desc = document.createElement("div");
    desc.textContent = String(t.description ?? "");
    card.appendChild(desc);

    if (t.model) {
      const settings = document.createElement("div");
      settings.className = "muted";
      settings.textContent = [t.model, t.effort].filter(Boolean).join(" · ");
      card.appendChild(settings);
    }

    if (t.result_text) {
      const res = document.createElement("div");
      res.className = "muted";
      res.textContent = String(t.result_text);
      card.appendChild(res);
    }

    if (t.exec_status === "running") {
      const btn = document.createElement("button");
      btn.className = "btn secondary";
      btn.textContent = "Cancel";
      btn.onclick = () => sendJson({ type: "cancel_task", task_id: t.task_id });
      card.appendChild(btn);
    }
    els.taskList.appendChild(card);
  }
}

// Console presets from the ACP config options of the deployed providers.
// The job runner verifies the selected model and its effort with ACP on every job.
const agyEfforts = ["low", "medium", "high", "xhigh"];
const lunaEfforts = [...agyEfforts, "max"];
const codexEfforts = [...lunaEfforts, "ultra"];
const brainPresets = {
  codex: {
    "gpt-6.2-astra": codexEfforts,
    "gpt-6.2-sol": codexEfforts,
    "gpt-6.1-terra": codexEfforts,
    "gpt-6-luna": lunaEfforts,
    "gpt-5.6-luna": lunaEfforts,
  },
  agy: {
    "gemini-4-neon": agyEfforts,
    "gemini-4-hydrogen": agyEfforts,
  },
};

function showChoices(select, choices, value) {
  // Preserve custom persona defaults and avoid rebuilding an open dropdown on audio state updates.
  const values = choices.includes(value) ? choices : [...choices, value];
  if (select.length !== values.length || values.some((v, i) => select.options[i].value !== v)) {
    select.replaceChildren(...values.map((v) => new Option(v, v)));
  }
  select.value = value;
}

function sendJson(obj) {
  if (ws && ws.readyState === WebSocket.OPEN) {
    ws.send(JSON.stringify(obj));
  }
}

function encodeClientFrame(pcm16) {
  const buf = new ArrayBuffer(HEADER_SIZE + pcm16.byteLength);
  const view = new DataView(buf);
  view.setUint8(0, FRAME_KIND_CLIENT_PCM16K);
  view.setUint32(1, streamEpoch, false);
  view.setUint32(5, outSeq++, false);
  view.setBigUint64(9, BigInt(captureSamplePos), false);
  new Uint8Array(buf, HEADER_SIZE).set(
    new Uint8Array(pcm16.buffer, pcm16.byteOffset, pcm16.byteLength)
  );
  captureSamplePos += pcm16.length;
  return buf;
}

function decodeServerFrame(arrayBuf) {
  const view = new DataView(arrayBuf);
  return {
    kind: view.getUint8(0),
    streamEpoch: view.getUint32(1, false),
    seq: view.getUint32(5, false),
    samplePos: Number(view.getBigUint64(9, false)),
    pcm16: new Int16Array(arrayBuf.slice(HEADER_SIZE)),
  };
}

function floatToInt16(float32) {
  const out = new Int16Array(float32.length);
  for (let i = 0; i < float32.length; i++) {
    const s = Math.max(-1, Math.min(1, float32[i]));
    out[i] = s < 0 ? s * 0x8000 : s * 0x7fff;
  }
  return out;
}

function connectWs() {
  const prev = ws;
  ws = null;
  if (prev && prev.readyState <= WebSocket.OPEN) {
    prev.close(1000, "reconnecting");
  }
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  const socket = new WebSocket(`${proto}//${location.host}/ws/audio`);
  socket.binaryType = "arraybuffer";
  ws = socket;

  socket.onopen = () => {
    if (socket !== ws) return;
    streamEpoch = 0;
    outSeq = 0;
    captureSamplePos = 0;
    playedSamplePos = 0;
    captureCarry = new Int16Array(0);
    flushStartMs = null;
    if (workletNode) {
      workletNode.port.postMessage({ type: "flush", streamEpoch: 0, playedSamplePos: 0 });
    }
    els.connDot.classList.add("connected");
    els.wakeBtn.disabled = false;
    els.sleepBtn.disabled = false;
    els.interruptBtn.disabled = false;
    els.simRole.disabled = false;
    logLine("system", "WebSocket connected");
    const id = timerDevice();
    sendJson({ type: "hello", satellite_id: id ?? "web-console", mode: "woke", local_timers: Boolean(id) });
  };

  socket.onclose = async (ev) => {
    if (socket !== ws) return;
    ws = null;
    els.connDot.classList.remove("connected");
    els.brainAdapter.disabled = els.brainModel.disabled = els.brainEffort.disabled = true;
    els.liveThinking.disabled = true;
    els.simRole.disabled = true;
    isAwake = false;
    els.wakeBtn.disabled = true;
    els.sleepBtn.disabled = true;
    els.interruptBtn.disabled = true;
    if (ev.code === 4401) {
      els.rolePill.textContent = "unauthorized";
    } else if (ev.code === 1006) {
      // Uvicorn maps pre-accept WS closes to HTTP 403 (browser sees 1006); verify via /api/status.
      try {
        const probe = await fetch("/api/status", { cache: "no-store" });
        if (ws !== null) return;
        els.rolePill.textContent = probe.status === 401 ? "unauthorized" : "disconnected";
      } catch {
        if (ws !== null) return;
        els.rolePill.textContent = "disconnected";
      }
    } else {
      els.rolePill.textContent = "disconnected";
    }
    const detail = ev.reason ? `: ${ev.reason}` : "";
    logLine("system", `WebSocket closed (${ev.code}${detail})`);
  };

  socket.onmessage = (ev) => {
    if (socket !== ws) return;
    if (typeof ev.data === "string") {
      const msg = JSON.parse(ev.data);
      if (msg.type === "timer_schedule") {
        const armed = applyTimerSchedule(msg.timers);
        if (msg.token) sendJson({ type: "timer_ack", token: msg.token, armed });
      } else if (msg.type === "state") {
        if (msg.brain_adapter && msg.brain_model && msg.brain_effort) {
          const presets = brainPresets[msg.brain_adapter];
          els.brainAdapter.value = msg.brain_adapter;
          showChoices(els.brainModel, Object.keys(presets), msg.brain_model);
          showChoices(els.brainEffort, presets[msg.brain_model] ?? [], msg.brain_effort);
          els.brainAdapter.disabled = els.brainModel.disabled = els.brainEffort.disabled = false;
        }
        if (msg.live_thinking_level) {
          els.liveThinking.value = msg.live_thinking_level;
          els.liveThinking.disabled = false;
        }
        streamEpoch = msg.stream_epoch;
        isAwake = Boolean(msg.awake);
        els.wakeBtn.disabled = isAwake;
        els.sleepBtn.disabled = !isAwake;
        els.rolePill.textContent = msg.caller_role;
        els.simRole.value = msg.caller_role;
        els.simRole.disabled = false;
        els.mEpoch.textContent = String(msg.stream_epoch);
        els.mPlayed.textContent = String(msg.played_sample_pos);
        els.mState.textContent = msg.awake
          ? msg.playback_active
            ? "speaking"
            : msg.mic_active
              ? "listening"
              : "awake/idle"
          : "sleeping";
      } else if (msg.type === "flush") {
        flushStartMs = performance.now();
        streamEpoch = msg.stream_epoch;
        if (workletNode) {
          workletNode.port.postMessage({ type: "flush", streamEpoch });
        } else {
          els.mFlush.textContent = "0.0";
          flushStartMs = null;
        }
        logLine("system", `Flushed audio -> epoch ${streamEpoch} (${msg.reason})`);
      } else if (msg.type === "transcript") {
        logLine(msg.role, msg.text);
      } else if (msg.type === "search_grounding") {
        showSearchGrounding(msg);
      } else if (msg.type === "task_ledger") {
        renderTasks(msg.tasks || []);
      }
      return;
    }

    const frame = decodeServerFrame(ev.data);
    if (frame.kind !== FRAME_KIND_SERVER_PCM24K || frame.streamEpoch !== streamEpoch) {
      return;
    }
    const floats = new Float32Array(frame.pcm16.length);
    for (let i = 0; i < frame.pcm16.length; i++) {
      floats[i] = frame.pcm16[i] / 0x8000;
    }
    if (workletNode) {
      workletNode.port.postMessage({
        type: "audio",
        streamEpoch: frame.streamEpoch,
        samplePos: frame.samplePos,
        serverSamples: frame.pcm16.length,
        samples: floats,
      });
    }
  };
}

async function startMic() {
  if (micStarting) return;
  micStarting = true;
  try {
    await enableTimerAudio();
    if (!ws || ws.readyState >= WebSocket.CLOSING) {
      connectWs();
    } else if (ws.readyState === WebSocket.OPEN && !isAwake) {
      sendJson({ type: "wake_detected", confidence: 1.0 });
    }
    // 24kHz matches server playback natively; worklet downsamples capture -> 16kHz.
    audioCtx = new AudioContext({ sampleRate: 24000 });
    await audioCtx.audioWorklet.addModule("/static/worklet.js");
    mediaStream = await navigator.mediaDevices.getUserMedia({
      audio: {
        channelCount: 1,
        echoCancellation: true,
        noiseSuppression: true,
        autoGainControl: true,
      },
    });
    const src = audioCtx.createMediaStreamSource(mediaStream);
    workletNode = new AudioWorkletNode(audioCtx, "poko-audio-processor", {
      processorOptions: {
        streamEpoch,
        playedSamplePos,
      },
    });
    workletNode.port.onmessage = (ev) => {
      if (ev.data.type === "flush_rendered") {
        if (flushStartMs !== null) {
          els.mFlush.textContent = (performance.now() - flushStartMs).toFixed(1);
          flushStartMs = null;
        }
        return;
      }
      if (ev.data.type === "playback_ack") {
        playedSamplePos = ev.data.playedSamplePos;
        els.mPlayed.textContent = String(playedSamplePos);
        sendJson({
          type: "playback_ack",
          stream_epoch: ev.data.streamEpoch,
          played_sample_pos: ev.data.playedSamplePos,
          playback_active: ev.data.playbackActive,
        });
        return;
      }
      if (ev.data.type !== "capture" || !ws || ws.readyState !== WebSocket.OPEN) return;
      const incoming = floatToInt16(ev.data.samples);
      const merged = new Int16Array(captureCarry.length + incoming.length);
      merged.set(captureCarry);
      merged.set(incoming, captureCarry.length);
      let offset = 0;
      while (offset + 320 <= merged.length) {
        ws.send(encodeClientFrame(merged.subarray(offset, offset + 320)));
        offset += 320;
      }
      captureCarry = merged.slice(offset);
    };
    src.connect(workletNode);
    workletNode.connect(audioCtx.destination);
    els.toggleMicBtn.textContent = "Stop Mic";
  } catch (err) {
    await stopMic();
    throw err;
  } finally {
    micStarting = false;
  }
}

async function stopMic() {
  if (mediaStream) {
    mediaStream.getTracks().forEach((t) => t.stop());
    mediaStream = null;
  }
  if (audioCtx) {
    await audioCtx.close();
    audioCtx = null;
    workletNode = null;
  }
  els.toggleMicBtn.textContent = "Start Mic";
}

els.toggleMicBtn.onclick = () => {
  if (audioCtx) {
    stopMic();
  } else {
    startMic().catch((e) => logLine("system", `Mic error: ${e.message}`));
  }
};

els.interruptBtn.onclick = () => {
  flushStartMs = performance.now();
  streamEpoch += 1;
  if (workletNode) {
    workletNode.port.postMessage({ type: "flush", streamEpoch });
  } else {
    els.mFlush.textContent = "0.0";
    flushStartMs = null;
  }
  sendJson({ type: "barge_in", played_sample_pos: playedSamplePos });
};

els.wakeBtn.onclick = () => sendJson({ type: "wake_detected", confidence: 1.0 });
els.sleepBtn.onclick = () => sendJson({ type: "sleep" });
els.liveThinking.onchange = () =>
  sendJson({ type: "runtime_override", live_thinking_level: els.liveThinking.value });
els.brainAdapter.onchange = () => {
  els.brainModel.disabled = els.brainEffort.disabled = true;
  sendJson({ type: "runtime_override", brain_adapter: els.brainAdapter.value });
};
els.brainModel.onchange = () => {
  const model = els.brainModel.value;
  const efforts = brainPresets[els.brainAdapter.value][model] ?? [els.brainEffort.value];
  const previous = els.brainEffort.value;
  const effort = efforts.includes(previous) ? previous : efforts.at(-1);
  showChoices(els.brainEffort, efforts, effort);
  sendJson({ type: "runtime_override", brain_model: model, brain_effort: effort });
};
els.brainEffort.onchange = () =>
  sendJson({ type: "runtime_override", brain_effort: els.brainEffort.value });
els.simRole.onchange = () =>
  sendJson({ type: "runtime_override", simulated_role: els.simRole.value });
els.loginBtn.onclick = () => {
  document.getElementById("loginError").textContent = "";
  els.loginDialog.showModal();
};
els.cancelLoginBtn.onclick = () => els.loginDialog.close();

els.loginForm.onsubmit = async (ev) => {
  ev.preventDefault();
  const resp = await fetch("/api/login", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ token: els.tokenInput.value }),
  });
  if (resp.ok) {
    els.tokenInput.value = "";
    els.loginDialog.close();
    if (view !== "voice") return ownerViews[view]();
    logLine("system", "Authenticated as owner");
    connectWs();
  } else {
    document.getElementById("loginError").textContent = `Login failed (${resp.status})`;
  }
};

if (view === "voice") {
  window.addEventListener("pagehide", () => {
    if (ws && ws.readyState <= WebSocket.OPEN) {
      ws.close(1000, "pagehide");
    }
  });
  connectWs();
} else {
  for (const el of document.querySelectorAll("[data-voice]")) el.hidden = true;
  document.getElementById(view).hidden = false;
  document.querySelector(`.top-actions a[href="/?${view}"]`).hidden = true;
  document.getElementById("voiceLink").hidden = false;
  ownerViews[view]();
}
