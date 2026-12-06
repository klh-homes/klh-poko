# Poko Phase 3 交接

**下一步是在單一房間驗收 3A。** 用 Linux 筆電和 USB 會議喇叭就能開始。先用已發布的 Hey Jarvis 建立收音、播音與休眠的基準，再用同一套測試驗收 Hey Poko。Phase 4 必須完成 Raspberry Pi 5 永久安裝、長時間運轉測試，以及在實際房間逐句辨認 Kirin、Lesley 或無法確認的說話者。[Phase 4 聲紋驗收條件](ARCHITECTURE.md#phase-4-speaker-identification)

| 階段 | 交接時的狀態（v0.3.0） | 完成條件 |
| --- | --- | --- |
| 3A 單房喚醒與休眠 | Rust 衛星與伺服器已發布，待實機驗收 | 在預定使用距離可連說喚醒詞與指令、打斷回覆、追問、休眠，再次喚醒 |
| 3B 自訂 Hey Poko | 錄音、換模型與離線評測工具已完成，待訓練與實測 | 兩位使用者在房間的命中與誤喚醒表現達到雙方接受的門檻，發行映像可重播驗證 |
| 3C 多房間 | 選房與 Console 校準已通過離線驗證，待雙房實測 | 同一句只執行一次，兩房獨立請求可同時進行，回覆送回正確房間 |
| 3D 雙 Gemini 專案 | 伺服器已支援雙專案，待真實專案驗收 | 依 Poko 的 token 用量分配新對話，同次喚醒固定專案，可續接的回合保留上下文 |

## 已交付的基準

Phase 0–2 已交付。Poko 的 Live 指示讀取 `SOUL.md`；背景 ACP 工作區使用 `AGENTS.md`、ha-mcp 與家庭 Hindsight。正式驗收已涵蓋背景查詢 HA 歷史、同一對話睡醒後只播一次保留的結果，以及在新對話取回家庭記憶。後續涉及重連或房間隔離的變更要保留這些行為。[架構與任務生命週期](ARCHITECTURE.md)

3A 隨 `v0.1.0` 發布。伺服器映像為 linux/amd64，衛星映像支援 linux/amd64 與 linux/arm64。Homelab 已部署此版伺服器，背景 ACP 預設使用 Codex Terra／medium，Live 只讀取一個 `GEMINI_API_KEY`。[3A PR #11](https://github.com/klh-homes/klh-poko/pull/11) · [v0.1.0 與衛星 Compose](https://github.com/klh-homes/klh-poko/releases/tag/v0.1.0) · [Homelab 部署 PR #264](https://github.com/klh-homes/klh-homelab/pull/264)

`v0.1.0` 已通過 86 項伺服器離線測試。衛星的 Rust 測試以錄音驗證喚醒後指令完整、播放 ACK、兩種道別和再次喚醒。發行 CI 也在 amd64 與 arm64 原生 runner 上重播 Hey Jarvis 成功。另有 3 項選跑探針（agy 與 Codex 各自提供的模型／effort 選項，以及 Gemini 回傳首段語音的時間），這次離線測試未執行。下方 3A 清單記錄還需要真人與實體設備完成的驗收。[發行 CI](https://github.com/klh-homes/klh-poko/actions/runs/47471741316) · [探針執行方式](../README.md#testing-layers)

## 3A　單房實機驗收

Rust 衛星已在裝置端執行 openWakeWord ONNX。早期 guest 設定的待機握手已確認為 `awake=false`、`model_active=false`、`caller_role=guest`。偵測到 Hey Jarvis 後，衛星保留緊接在喚醒詞後的語音，等 Live 連上再送出。從相同版本的 Compose 啟動，以 `--devices` 選定同一台會議喇叭的麥克風與輸出。[衛星安裝、裝置選擇與音檔重播](../satellite/README.md)

- [ ] Kirin 與 Lesley 各自在預定位置（例如沙發）一口氣說「Hey Jarvis，現在幾點」。確認指令開頭完整、只收到一次回答。記下距離、裝置、喚醒門檻與成功／嘗試次數。
- [ ] 在安靜、電扇運轉、電視有人聲時重試，再於 Poko 播放時插話。分別記下漏聽、誤喚醒、喇叭回音觸發插話，以及真人插話能否停止播放。
- [ ] 從最後一句**播畢**起算，在約第 29 秒追問，確認接續原對話。另一輪只留環境噪音，確認約 30 秒後 Live 關閉、衛星本地播放道別音；截止前的麥克風活動只有最多 3 秒寬限。再說一次喚醒詞，確認可開始下一輪。
- [ ] 核對休眠時有／無進行中任務對應的兩種本地道別音。聲紋上線前，可從任何已驗證的衛星以 owner 語音權限啟動背景任務，也可用契約測試注入。將房間、版本、設定與實測結果附在驗收 PR。
- [ ] 重啟測試用筆電，確認衛星自動連回、收音與播放仍使用選定的 USB 會議喇叭，一口氣喚醒加指令仍能得到回覆。

## 3B　把 Hey Jarvis 換成 Hey Poko

1. 先與 Kirin、Lesley 確認平常會用的發音。準備正例（不同聲線、語速的 Hey Poko）與負例（日常單說「Poko」、近音詞、電視與環境噪音）。保留一組獨立驗收錄音。在 Linux 筆電用 `python3 satellite/record.py ~/poko-recordings` 可錄製正例和背景音並產生評測清單。
2. 依 openWakeWord 的流程合成訓練語音、混入噪音與房間殘響、訓練關鍵詞分類器，匯出與既有特徵模型相容的 ONNX。記錄資料來源、模型版本、授權與重建步驟。[openWakeWord 自訂模型訓練](https://github.com/dscripka/openWakeWord#training-new-models)
3. 衛星預設使用 Hey Jarvis，支援以 `POKO_WAKE_MODEL` 掛載相容的自訂 ONNX 分類器。待 Hey Poko 訓練完成，加入可分享的「Hey Poko＋指令」音檔，驗證兩種 CPU 架構的映像都能喚醒並保留第一句。[推論](../satellite/src/wake.rs) · [模型打包](../satellite/prepare-assets.sh) · [映像重播 CI](../.github/workflows/images.yaml)
4. 沿用 3A 的裝置與條件，分開記錄每人的近／遠距漏喚醒次數及每小時誤喚醒次數。使用離線批次評測比較相同錄音在不同門檻的漏聽、誤醒與背景時長，按 `missed_clips` 找漏聽檔案，按 `background_triggers` 的毫秒位置回聽誤醒原因，選定候選門檻後再用保留的驗收錄音複驗。數值門檻待兩位使用者依實測確認。[模型選擇與批次評測](../satellite/README.md#offline-wake-evaluation)

## 3C　多房喚醒與結果歸屬

每條 WebSocket 保有自己的對話與任務。新版衛星在喚醒時可附 32 個 20 ms 影格、各 4 個頻帶的音量摘要。伺服器只把短時間內、不同房間且摘要相符的事件視為同次喚醒，由 confidence 最高的房間接話。其他候選收到 `wake_suppressed` 後清掉暫存並回待機。摘要只在記憶體中用於此次比較。[伺服器選房](../src/klh_poko/conversation/rooms.py) · [衛星摘要](../satellite/src/signature.rs)

- [x] 用模擬衛星驗證相同錄音的時間偏移與麥克風增益差：一個 Live、一次 HA 呼叫、只有選中的房間播音。不同摘要同時喚醒時，各自收到自己的背景任務結果。
- [x] Rust 重播驗證落選後重新待機、再次喚醒及指令開頭緩衝。沒有摘要的舊衛星與 Console 可照常獨立喚醒。
- [ ] 用家中實際收音驗收跨房漏音、兩人同時喊喚醒詞後下不同指令，以及電視聲。記錄誤合併與漏合併；時間窗和聲學門檻仍待校準。兩台裝置使用不同的 `POKO_SATELLITE_ID` 並連至同一個 Poko 程序。用主人帳號直接開啟 `/?calibration`，查看最近選房的勝出房間、時差及門檻差距。每次調整一個參數並重做相同試驗，設定從下一場選房生效。伺服器 `POKO_WAKE_WINDOW_MS` 預設 180，設為 0 可停用新選房。[五項設定的預設值與範圍](../README.md#room-wake-calibration)

## 3D　依 token 用量分配兩個 Gemini 專案

分流只發生在 Poko 伺服器。目標是兩個健康專案長期大約各承擔一半 **Poko Live 的 token**。一次長對話可能暫時拉開差距，新喚醒才有機會補回。兩個專案各有配額；其他程式的用量與不同音訊輸入／輸出費率也會影響帳單。[Gemini 專案配額](https://ai.google.dev/gemini-api/docs/rate-limits)

| 時機 | 路由與續接規則 |
| --- | --- |
| 待機、3C 仲裁未選中的房間 | 不建立 Live，也不預留專案用量。 |
| 全新喚醒（含 Console 啟動） | 選 UTC 當月「實際＋已結算估計＋預留」最低的健康專案，原子化選擇並預留，避免兩房同時讀到相同餘額。 |
| 同次喚醒中的追問、長對話、`GoAway` 或短暫斷線 | 固定原專案與 key；Gemini 回報可恢復時才使用最新有效的 resumption handle。用量變動或跨月都不觸發搬移。 |
| 30 秒逾時或主動休眠 | 關閉 Live，清除 handle 並結算預留。相同房間 WebSocket 下次喚醒可另選專案，保留該對話尚待播報的背景任務結果。 |
| 固定專案無法恢復 | 暫時性故障先做有上限的同專案退避重試。若必須切到另一個健康專案，建立**全新** provider session，告知使用者已重連；只交付同一對話的必要摘要與任務狀態，禁止攜帶舊 handle 或 tool call ID。該路徑只能盡量補回上下文。 |

**設定與讀數**

在 Poko 伺服器設定 `GEMINI_API_KEY`（`primary`）及來自另一個 Google Cloud 專案的 `GEMINI_SECONDARY_API_KEY`（`secondary`）。沿用單 key 設定時會直接連線。輪替同一專案的 key 時請保留其別名，讓帳本沿用該專案的歷史用量。[環境變數](../.env.example)

以 owner 身分開啟 `/?usage` 可查看本月用量，也可查詢 `GET /api/status` 的 `gemini_project_usage`。每個別名的 `actual` 是各回合已觀察到的 token 總數加總，`estimated` 是已結算但缺統計的估計量，`reserved` 是尚待統計的預留量。每次先預留 1,024 tokens，收到供應商統計後以同回合最高總量取代預留。成功連線後缺統計的回合以 1,024 結算，首次握手失敗則歸零。回合記入開始時的 UTC 月份。本機 POSIX volume 上的 `$POKO_STATE_DIR/gemini-usage.sqlite3` 保存帳目，伺服器重啟可結算遺留的預留。[帳本](../src/klh_poko/live/projects.py)

同專案失效的 handle 會以新 session 重試。遇 429 時該專案冷卻 60 秒，憑證被拒（401／403）則暫停使用直至服務完整重啟。切換專案時，新 session 可取得同一對話最近的文字及背景任務狀態。Gemini 未提供穩定的回合 ID，若續接時完整重播完全相同的回合，本機無法精確去重。這些數字適合比較 Poko 的負載，帳單仍以各專案的供應商紀錄為準。[連線策略](../src/klh_poko/live/routing.py) · [Gemini session resumption](https://ai.google.dev/gemini-api/docs/live-session#session-resumption)

**驗收**

- [x] 假時鐘、並行預留及程序重啟測試涵蓋選擇較少用量的健康專案、跨月、重複統計、缺值與異常關閉後結算。[帳本測試](../tests/unit/test_live_projects.py)
- [x] 透過假 Live 與 ACP 子程序驗證新喚醒分流、同專案使用有效 handle 續接、失效 handle 重建、跨專案保留背景任務結果及阻止重播 HA 操作、兩把 key 都不可用時回到待機，以及單 key 相容性。[連線契約測試](../tests/contract/test_project_routing.py)
- [x] Poko 發版後，於 Homelab 的 Poko Compose 注入第二組 secret，沿用既有 state volume。以兩個真實專案各做一次短對話，核對去識別的用量、續接與路由紀錄，再確認語音追問與背景任務結果能順利送達。[Homelab Compose](https://github.com/klh-homes/klh-homelab/blob/d383264/klh-poko/docker-compose.yaml)

3A 的房間驗收紀錄、3B 模型與重播、3C 雙房測試及 3D 分流與續接測試都可重現時，即可結束 Phase 3。OpenAI Live adapter 已延後，另行排期。
