const form = document.getElementById("calibrationForm");
const fields = document.getElementById("calibrationFields");
const status = document.getElementById("calibrationStatus");
const elections = document.getElementById("electionPanel");
const refresh = document.getElementById("refreshElections");

function renderElections(recent) {
  const list = document.getElementById("recentElections");
  list.replaceChildren();
  if (!recent.length) list.textContent = "尚無選房紀錄。";
  for (const event of recent) {
    const card = document.createElement("details");
    card.className = "task-card";
    const summary = document.createElement("summary");
    const decision = event.decision === "independent" ? "獨立喚醒" : "喚醒信心分數最高";
    summary.textContent = `${new Date(event.time).toLocaleTimeString()} · ${event.winner} 接話 · ${decision}`;
    card.append(summary);
    const line = (text) => {
      const p = document.createElement("p");
      p.textContent = text;
      card.append(p);
    };
    const candidates = event.candidates.map(c => `${c.room} (${c.confidence.toFixed(3)})`);
    line(`候選房間（${event.candidate_count}）· ${candidates.join("、")}`);
    const s = event.settings;
    line(`當次設定 · 等待 ${s.window_ms} ms，時差上限 ${s.max_lag_ms} ms，至少 ${s.required_bands}/4 個頻帶達 ${s.min_correlation}，標準差 ≥ ${s.min_variation_db} dB`);
    for (const pair of event.comparisons) {
      const score = pair.correlation === null ? "有效頻帶不足" : `判定頻帶相關係數 ${pair.correlation.toFixed(3)}`;
      line(`${pair.rooms.join(" → ")} · ${pair.matched ? "相符" : "未達門檻"} · ${pair.matching_bands}/4 個頻帶相符，${pair.eligible_bands} 個有效 · ${score} · 時差 ${pair.lag_ms} ms`);
    }
    list.append(card);
  }
}

async function requestSettings(method = "GET", historyOnly = false) {
  const options = { method, credentials: "same-origin" };
  if (method === "PUT") {
    options.headers = { "Content-Type": "application/json" };
    options.body = JSON.stringify(Object.fromEntries(
      [...form.querySelectorAll("input")].map(input => [input.name, input.valueAsNumber])
    ));
  }
  fields.disabled = refresh.disabled = true;
  try {
    const response = await fetch("/api/room-arbitration", options);
    if (response.status === 401 || response.status === 403) {
      form.hidden = elections.hidden = true;
      document.getElementById("loginBtn").hidden = false;
      document.getElementById("rolePill").textContent = "需要主人授權";
      status.textContent = "請使用 Login 登入主人帳號以進行校準。";
      return;
    }
    const data = await response.json();
    if (!response.ok) throw new Error(data.detail || `HTTP ${response.status}`);
    form.hidden = elections.hidden = false;
    document.getElementById("loginBtn").hidden = true;
    document.getElementById("rolePill").textContent = "owner";
    if (!historyOnly) {
      for (const input of form.querySelectorAll("input")) input.value = data.settings[input.name];
    }
    renderElections(data.recent);
    const customized = Object.keys(data.defaults).some(k => data.settings[k] !== data.defaults[k]);
    status.textContent = method === "DELETE" ? "已還原部署預設值。" :
      method === "PUT" ? "設定已儲存。" : customized ? "目前使用已儲存的校準設定。" : "目前使用部署預設值。";
  } catch (error) {
    status.textContent = `無法讀取或儲存設定 · ${error.message}`;
  } finally {
    fields.disabled = refresh.disabled = false;
  }
}

form.onsubmit = event => {
  event.preventDefault();
  requestSettings("PUT");
};
document.getElementById("resetCalibration").onclick = () => requestSettings("DELETE");
refresh.onclick = () => requestSettings("GET", true);

export function openCalibration() {
  return requestSettings();
}
