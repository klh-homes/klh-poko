# Poko 當場請教小蝸

Poko 保留同一個 Gemini Live 對話與聲音。它能直接回答時就回答；即時公開事實用 Google Search，家中狀態或簡單控制用目前角色可用的 HA 工具。需要比較條件時，Poko 透過 `consult_snail` 送出已查得的事實、使用者最新的問題與偏好。工作回傳一到三句可直接播的建議，或一個會影響答案的澄清問題。小蝸無法查證的資料應在答覆中說明。

使用者明確委託執行、查歷史、查家庭記憶或長時間調查時，沿用 `delegate_task`。立即建議和背景工作各自有內部任務編號。短答直接播，背景工作按原流程報告進度與結果。

## 諮詢與執行

| 情境 | 預期行為 | 如何驗收 |
| --- | --- | --- |
| 簡單 HA 操作或搜尋 | 使用原本的工具，直接回答 | 既有 HA 及 Google grounding 測試 |
| 「怎麼設冷氣比較省電？」 | 有充分條件就給建議，條件不足才澄清 | 確認至此 HA 寫入次數為零 |
| 「可是我怕熱」 | 帶入前一題、剛查的事實與新偏好；舊建議若尚未播出便停止交付 | 同一對話用 `continue_task_id` 或 `latest`，核對只有更新後的建議 |
| 「好，就設 27 度」 | 用既有權限執行一次並回報結果 | fake HA 收到一次設定操作 |
| 小蝸需要較久 | 約三秒後，在空檔提示一次，持續原工作 | 比對 ACP 啟動次數、提示次數與最終答案 |
| 休眠後完成、連線中斷或使用者取消 | 同對話補報或依明確取消抑制結果；家電操作不可重送 | 比對 ledger、播放進度與任務執行次數 |
| 角色、房間、任務種類不同 | 唯讀諮詢只使用目前對話的事實；ACP session 與具有執行權的工作分開 | 跨房間、角色切換與 session 重用測試 |

在 Console 選擇小蝸的 adapter、模型與 effort 後，下一次請教會使用這組設定。相關追問可沿用同一個唯讀 ACP session。切換角色、切換模型或改成背景執行時會重新開啟對應的 session。

諮詢的 ACP 啟動器必須明確支援唯讀執行。一般 HA/Hindsight MCP 清單不會傳進諮詢 session。沒有可驗證的唯讀啟動方式時，Poko 回報諮詢暫不可用。ACP 回應進入原 Live 呼叫。當傳輸失去舊呼叫 ID，bridge 能將已完成的結果重新提供給同一段對話。播報完成需要對應的結果轉錄與實際播放進度。

## Codex 與 agy 的登入和工具權限

Codex 0.172.0 搭配 codex-acp 2.12.1 使用原有 ChatGPT 登入。諮詢啟動時會核對 CLI 版本、ACP 的唯讀模式與登入類型，建立私有工作目錄，並以 `CODEX_EXEC_SERVER_URL=none` 關閉本機和遠端執行環境。每次建立新的諮詢 session 都會讀取當時有效的帳號資料。

Codex 的 OAuth refresh token 會輪替。這版讓一般 Codex CLI 負責續期，避免兩個程序同時兌換同一把 token。如果長期只用諮詢，登入過期時可讓一般 Codex 背景工作跑一次，由原 CLI 續期，再重試請教。如果原 CLI 也要求登入，請先完成原有的 `codex login` 流程。

agy 1.5.24 的諮詢沿用小蝸既有的 Google 登入。每個 session 建立私有工作目錄與權限設定，選定 `poko-consult` agent，並關閉命令執行。工具清單只宣告檔案讀取，權限規則也拒絕這個動作。模型根據 Poko 送來的資料回答。追問沿用 session 時保留這個目錄，session 關閉時清理。

這個版本的 agy 會在首次啟動時匯入舊格式設定。若 `agy-home/.gemini/antigravity-cli/` 內有舊版 hooks、MCP 或其他會被匯入的自訂項目，Poko 會停止啟動該次諮詢。新版 `.gemini/config` 可繼續供背景任務使用。

## 延遲診斷

Owner Console 的「語音延遲」顯示路徑、選擇工具的時間、ACP 新開或重用及處理時間，以及答案就緒到送出或收到播放 ACK 的時間。先比較一次直接控制、第一次請教及相關追問，再決定要調整哪一段。等待提示與第一句有用答案分開計算。時間採伺服器單調時鐘；收到播放 ACK 是客戶端回報抵達的時間。頁面只保留最近 32 輪的計時資料，服務重啟後清空。直接回答以第一段答案音訊估計決策時間，搜尋以收到 grounding 資料為準。缺少可核對的觀測值時顯示「—」。

## 語音驗收

CI 用離線 Live、ACP 和 HA 替身重播插話、取消、休眠補報與 ACK。選用的真實 Gemini 測試使用同一條 Live 連線，輸入建議、改口和明確執行三段語音，小蝸和 HA 仍使用替身。錄音格式、檔名與環境變數見[語音探針](../tests/live/test_consult_voice.py)。真實房間收音和喇叭延遲仍需用家庭設備量測。

兩個供應商各有一個 opt-in 驗收，會使用帳號額度。請在已登入且具備對應 CLI 的候選環境中執行。將 `POKO_CODEX_HOME` 或 `POKO_AGY_HOME` 指到各自的 CLI 家目錄，測試會核對模型與 effort、回答內容及臨時工作區裡的檔案狀態。

```bash
uv run pytest -m live -o addopts='' tests/live/test_codex_consult_oauth.py
uv run pytest -m live -o addopts='' tests/live/test_agy_consult_probe.py
```
