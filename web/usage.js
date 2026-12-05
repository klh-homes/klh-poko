const status = document.getElementById("usageStatus");
const details = document.getElementById("usageDetails");
const rows = document.getElementById("usageRows");
const refresh = document.getElementById("refreshUsage");
const login = document.getElementById("loginBtn");
const role = document.getElementById("rolePill");
const format = new Intl.NumberFormat("zh-TW");

export async function openUsage() {
  refresh.disabled = true;
  try {
    const response = await fetch("/api/gemini-usage", { cache: "no-store" });
    if (response.status === 401 || response.status === 403) {
      rows.replaceChildren();
      details.hidden = refresh.hidden = true;
      login.hidden = false;
      role.textContent = "需要主人授權";
      status.textContent = "請使用 Login 登入主人帳號。";
      return;
    }
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const { month, projects } = await response.json();
    const entries = Object.entries(projects);
    rows.replaceChildren();
    for (const [alias, counts] of entries) {
      const row = rows.insertRow();
      const name = document.createElement("th");
      name.scope = "row";
      name.textContent = alias;
      row.append(name);
      for (const key of ["actual", "estimated", "reserved"]) {
        row.insertCell().textContent = format.format(counts[key]);
      }
    }
    role.textContent = "owner";
    login.hidden = true;
    refresh.hidden = false;
    details.hidden = !entries.length;
    status.textContent = entries.length ? `${month}（UTC）` : "目前未啟用雙專案用量帳本。";
  } catch (error) {
    details.hidden = true;
    refresh.hidden = false;
    status.textContent = `讀取用量失敗，請重新整理（${error.message}）。`;
  } finally {
    refresh.disabled = false;
  }
}
refresh.onclick = openUsage;
