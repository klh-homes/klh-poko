const rows = document.getElementById("timingRows");
const status = document.getElementById("timingStatus");
const note = document.getElementById("timingNote");
const refresh = document.getElementById("refreshTimings");
const login = document.getElementById("loginBtn");
const role = document.getElementById("rolePill");

const routes = {
  timer: "裝置計時器",
  direct: "直接回答",
  search: "Google 搜尋",
  ha: "Home Assistant",
  consult: "當場深度分析",
  delegate: "背景任務",
};
const hints = {
  none: "無",
  requested: "已要求提示",
  server_send: "伺服器已送出提示音訊",
  playback_ack: "已收到提示播放回報",
};
const format = new Intl.NumberFormat("zh-TW", { maximumFractionDigits: 0 });
const duration = (ms) => Number.isFinite(ms) ? `${format.format(ms)} ms` : "—";

function metric(list, name, value) {
  const cell = document.createElement("div");
  const label = document.createElement("dt");
  label.textContent = name;
  const data = document.createElement("dd");
  data.textContent = value;
  cell.append(label, data);
  list.append(cell);
}

function renderTurn(turn) {
  const card = document.createElement("article");
  card.className = "task-card timing-card";
  const title = document.createElement("h2");
  title.textContent = `第 ${turn.turn} 輪 · ${routes[turn.route] ?? "尚無路徑"}`;
  const summary = document.createElement("p");
  if (turn.output_source === "playback_ack") {
    summary.textContent = `講完至首段答案播放回報　${duration(turn.speech_to_ack_ms)}`;
  } else if (turn.output_source === "server_send") {
    summary.textContent = `講完至首段答案　${duration(turn.speech_to_send_ms)}（只量到伺服器送出音訊）`;
  } else {
    summary.textContent = "尚未觀測到首段答案音訊";
  }
  const list = document.createElement("dl");
  list.className = "timing-details";
  const decision = turn.route === "search" ? "講完至收到搜尋依據"
    : turn.route === "direct" ? "講完至觀測到直接回答" : "講完至選定工具";
  metric(list, decision, duration(turn.decision_ms));
  if (turn.route === "consult" || turn.route === "delegate" || turn.acp_mode) {
    metric(list, "ACP 工作階段", { fresh: "新開", reused: "沿用" }[turn.acp_mode] ?? "—");
    metric(list, "ACP 啟動／取用", duration(turn.startup_ms));
    metric(list, "ACP 產生答案", duration(turn.calculation_ms));
    metric(list, "等待提示", hints[turn.hint] ?? "—");
  }
  metric(list, "結果就緒至送出音訊", duration(turn.result_to_send_ms));
  metric(list, "結果就緒至播放回報", duration(turn.result_to_ack_ms));
  card.append(title, summary, list);
  return card;
}

export async function openTimings() {
  refresh.disabled = true;
  try {
    const response = await fetch("/api/turn-timings", { cache: "no-store" });
    if (response.status === 401 || response.status === 403) {
      rows.replaceChildren();
      note.hidden = refresh.hidden = true;
      login.hidden = false;
      role.textContent = "需要主人授權";
      status.textContent = "請使用 Login 登入主人帳號。";
      return;
    }
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const { recent } = await response.json();
    rows.replaceChildren(...recent.map(renderTurn));
    role.textContent = "owner";
    login.hidden = true;
    refresh.hidden = false;
    note.hidden = !recent.length;
    status.textContent = recent.length ? "最近 32 輪以內，由新到舊。— 表示缺少觀測值。" : "目前沒有語音回合。";
  } catch (error) {
    rows.replaceChildren();
    note.hidden = true;
    refresh.hidden = false;
    status.textContent = `讀取延遲紀錄失敗（${error.message}）。`;
  } finally {
    refresh.disabled = false;
  }
}
refresh.onclick = openTimings;
