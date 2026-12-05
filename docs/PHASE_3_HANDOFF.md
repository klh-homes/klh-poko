# Poko Phase 3 交接

**下一步是在單一房間驗收 3A。** 用 Linux 筆電和 USB 會議喇叭就能開始。先用已發布的 Hey Jarvis 建立收音、播音與休眠的基準，再用同一套測試驗收 Hey Poko。Phase 4 必須完成 Raspberry Pi 5 永久安裝、長時間運轉測試，以及在實際房間逐句辨認 Kirin、Lesley 或無法確認的說話者。[Phase 4 聲紋驗收條件](ARCHITECTURE.md#phase-4-speaker-identification)

| 階段 | 交接時的狀態（v0.1.0） | 完成條件 |
| --- | --- | --- |
| 3A 單房喚醒與休眠 | Rust 衛星與伺服器已發布，待實機驗收 | 在預定使用距離可連說喚醒詞與指令、打斷回覆、追問、休眠，再次喚醒 |
| 3B 自訂 Hey Poko | 待訓練與整合 | 兩位使用者在房間的命中與誤喚醒表現達到雙方接受的門檻，發行映像可重播驗證 |
| 3C 多房間 | 各連線已有獨立對話，待協調同次喚醒 | 同一句只執行一次，兩房獨立請求可同時進行，回覆送回正確房間 |
| 3D 雙 Gemini 專案 | 已確認兩把 key 分屬不同 Google Cloud 專案，待實作 | 依 Poko 的 token 用量分配新對話，同次喚醒固定專案，可續接的回合保留上下文 |

## 已交付的基準

Phase 0–2 已交付。Poko 的 Live 指示讀取 `SOUL.md`；小蝸的 ACP 工作區使用 `AGENTS.md`、ha-mcp 與家庭 Hindsight。正式驗收已涵蓋小蝸查詢 HA 歷史、同一對話睡醒後只播一次保留的結果，以及在新對話取回家庭記憶。後續涉及重連或房間隔離的變更要保留這些行為。[架構與任務生命週期](ARCHITECTURE.md)

3A 隨 `v0.1.0` 發布。伺服器映像為 linux/amd64，衛星映像支援 linux/amd64 與 linux/arm64。Homelab 已部署此版伺服器，小蝸預設使用 Codex Terra／medium，Live 只讀取一個 `GEMINI_API_KEY`。[3A PR #11](https://github.com/klh-homes/klh-poko/pull/11) · [v0.1.0 與衛星 Compose](https://github.com/klh-homes/klh-poko/releases/tag/v0.1.0) · [Homelab 部署 PR #264](https://github.com/klh-homes/klh-homelab/pull/264)

`v0.1.0` 已通過 86 項伺服器離線測試。衛星的 Rust 測試以錄音驗證喚醒後指令完整、播放 ACK、兩種道別和再次喚醒。發行 CI 也在 amd64 與 arm64 原生 runner 上重播 Hey Jarvis 成功。另有 3 項選跑探針（agy 與 Codex 各自提供的模型／effort 選項，以及 Gemini 回傳首段語音的時間），這次離線測試未執行。下方 3A 清單記錄還需要真人與實體設備完成的驗收。[發行 CI](https://github.com/klh-homes/klh-poko/actions/runs/47471741316) · [探針執行方式](../README.md#testing-layers)

## 3A　單房實機驗收

Rust 衛星已在裝置端執行 openWakeWord ONNX。待機握手已確認為 `awake=false`、`model_active=false`、`caller_role=guest`。偵測到 Hey Jarvis 後，衛星保留緊接在喚醒詞後的語音，等 Live 連上再送出。從相同版本的 Compose 啟動，以 `--devices` 選定同一台會議喇叭的麥克風與輸出。[衛星安裝、裝置選擇與音檔重播](../satellite/README.md)

- [ ] Kirin 與 Lesley 各自在預定位置（例如沙發）一口氣說「Hey Jarvis，現在幾點」。確認指令開頭完整、只收到一次回答。記下距離、裝置、喚醒門檻與成功／嘗試次數。
- [ ] 在安靜、電扇運轉、電視有人聲時重試，再於 Poko 播放時插話。分別記下漏聽、誤喚醒、喇叭回音觸發插話，以及真人插話能否停止播放。
- [ ] 從最後一句**播畢**起算，在約第 29 秒追問，確認接續原對話。另一輪只留環境噪音，確認約 30 秒後 Live 關閉、衛星本地播放道別音；截止前的麥克風活動只有最多 3 秒寬限。再說一次喚醒詞，確認可開始下一輪。
- [ ] 核對休眠時有／無進行中任務對應的兩種本地道別音。待辦任務情境可直接從預設的 guest 衛星交辦小蝸，也可用契約測試注入。將房間、版本、設定與實測結果附在驗收 PR。
- [ ] 重啟測試用筆電，確認衛星自動連回、收音與播放仍使用選定的 USB 會議喇叭，一口氣喚醒加指令仍能得到回覆。

## 3B　把 Hey Jarvis 換成 Hey Poko

1. 先與 Kirin、Lesley 確認平常會用的發音。準備正例（不同聲線、語速的 Hey Poko）與負例（日常單說「Poko」、近音詞、電視與環境噪音）。保留一組獨立驗收錄音。
2. 依 openWakeWord 的流程合成訓練語音、混入噪音與房間殘響、訓練關鍵詞分類器，匯出與既有特徵模型相容的 ONNX。記錄資料來源、模型版本、授權與重建步驟。[openWakeWord 自訂模型訓練](https://github.com/dscripka/openWakeWord#training-new-models)
3. 更新模型選取、映像打包與重播測試。目前 Rust 與下載腳本指定 Hey Jarvis。加入可分享的「Hey Poko＋指令」音檔，驗證兩種 CPU 架構的映像都能喚醒並保留第一句。[推論](../satellite/src/wake.rs) · [模型打包](../satellite/prepare-assets.sh) · [映像重播 CI](../.github/workflows/images.yaml)
4. 沿用 3A 的裝置與條件，分開記錄每人的近／遠距漏喚醒次數及每小時誤喚醒次數。數值門檻待兩位使用者依實測確認；將選定的 threshold、分母與測試時長留在驗收紀錄。

## 3C　多房喚醒與結果歸屬

目前每條 `/ws/audio` 都建立自己的 `conversation_id`，收到 `wake_detected` 就直接呼叫該連線的 `bridge.wake()`。兩台衛星聽見同一句時，今天兩台都可能打開 Live。[WebSocket 入口](../src/klh_poko/main.py) · [喚醒訊息](../src/klh_poko/audio/protocol.py) · [衛星連線狀態](../satellite/src/session.rs)

- [ ] 在建立 Live 前協調候選房間。以穩定的 `satellite_id`、短時間窗與 confidence 作為起點，用「同一句跨房漏音」和「兩人同時下不同指令」的樣本驗證能否區分。必要時比較喚醒後短片段的聲學相似度。選定房間送出暫存指令，被判為重複的房間清除該次暫存並回待機。
- [ ] 同一句被兩房收到時，用可計數的假 HA 工具驗證只開一個 Live、只執行一次、只有一房出聲。兩房各自說不同指令時，驗證兩個 Live 可同時回答，任一房休眠都不會關掉另一房。
- [ ] 用兩條有委派權限的測試連線派不同的小蝸任務，交錯完成、休眠、喚醒；每筆結果只在原對話播報。用 guest 衛星驗證預設可交辦小蝸及允許的 HA 操作，再用明確設定 `permissions.guest_can_delegate: false` 的測試環境驗證拒絕交辦。房間選擇不授予 owner 身分。[Live 契約測試](../tests/contract/test_live_bridge_contract.py)

## 3D　依 token 用量分配兩個 Gemini 專案

分流只發生在 Poko 伺服器。目標是兩個健康專案長期大約各承擔一半 **Poko Live 的 token**。一次長對話可能暫時拉開差距，新喚醒才有機會補回。兩個專案各有配額；其他程式的用量與不同音訊輸入／輸出費率也會影響帳單。[Gemini 專案配額](https://ai.google.dev/gemini-api/docs/rate-limits)

| 時機 | 路由與續接規則 |
| --- | --- |
| 待機、3C 仲裁未選中的房間 | 不建立 Live，也不預留專案用量。 |
| 全新喚醒（含 Console 啟動） | 建議選本月「已用＋尚未結算的預估量」最低的健康專案，原子化選擇並預留，避免兩房同時讀到相同餘額。 |
| 同次喚醒中的追問、長對話、`GoAway` 或短暫斷線 | 固定原專案與 key；Gemini 回報可恢復時才使用最新有效的 resumption handle。用量變動或跨月都不觸發搬移。 |
| 30 秒逾時或主動休眠 | 關閉 Live，清除 handle 並結算預留。相同房間 WebSocket 下次喚醒可另選專案，保留該對話尚待播報的小蝸結果。 |
| 固定專案無法恢復 | 暫時性故障先做有上限的同專案退避重試。若必須切到另一個健康專案，建立**全新** provider session，告知使用者已重連；只交付同一對話的必要摘要與任務狀態，禁止攜帶舊 handle 或 tool call ID。該路徑只能盡量補回上下文。 |

**實作順序**

1. 在設定與 Live factory 加入穩定的專案別名及對應 secret，保留單一 `GEMINI_API_KEY` 的啟動方式。目前 factory 在應用啟動時捕捉同一把 key。衛星及瀏覽器只連 Poko。[設定](../src/klh_poko/config.py) · [factory](../src/klh_poko/main.py)
2. 將 Live 回傳的 `usageMetadata` 轉為用量事件。先以多輪與續接樣本確認每筆統計的範圍，再以實際增量取代相應預估；重複事件、重試、總量與分項都須避免重算。缺值時明列估算。建議在 `/state` 依月份與穩定專案別名保存累計，處理連線失敗及程序重啟遺留的預留額。月界時區與估算方式隨實作寫入測試。[Gemini adapter](../src/klh_poko/live/gemini.py) · [用量欄位](https://aistudio.google.com/api-reference/live#LiveUsageMetadata)
3. 讓 bridge 在新喚醒時取得專案，在同次喚醒內沿用。保留現有 task ledger 的重連協調與播放 ACK。換專案時，仍在執行的小蝸任務繼續跑，已完成的任務回報原對話；副作用不明的 HA 操作先查狀態，禁止自動重送。[wake、sleep 與 reconnect](../src/klh_poko/conversation/bridge.py) · [任務與播放](../src/klh_poko/conversation/coordinator.py) · [Gemini session resumption](https://ai.google.dev/gemini-api/docs/live-session#session-resumption)
4. Poko 發版後，再於 Homelab 的 Poko Compose 注入第二組 secret，沿用既有 state volume。若需修改 Homelab 共用的 `.env.tpl`，該部署會影響 T3 Code，合併前依 Homelab 規則取得明確確認。觀測只需專案別名、實際／估計 token、選擇與重連原因；key 與續接 handle 不得進入日誌、Console 或提交紀錄。[Homelab Compose](https://github.com/klh-homes/klh-homelab/blob/d383264/klh-poko/docker-compose.yaml)

**驗收**

- [ ] 用假時鐘與假 Live 重播一長、多短與兩房同時喚醒：用量較少者優先、平手時能分散、活躍對話不換 key。重複統計、跨月、重啟或沒收到最終用量時，帳目可解釋且不重複累計。
- [ ] 對話中模擬 `GoAway` 再追問上一句，確認固定原專案與有效 handle。另測過期 handle、429 冷卻、無效 key、僅剩一個／零個健康專案；重試有上限，無可用專案時回報暫時無法連線。
- [ ] 在 HA 操作或小蝸任務進行中強制換專案，確認舊 call ID 不會送到新 session、操作與派工各只執行一次、結果只播給原對話。最後以兩個真實專案各做一次短對話，核對去識別的用量與路由紀錄，再驗證單 key 部署仍可運作。

3A 的房間驗收紀錄、3B 模型與重播、3C 雙房測試及 3D 分流與續接測試都可重現時，即可結束 Phase 3。OpenAI Live adapter 已延後，另行排期。
