# 給下一個對話的接手紀錄

> 唯一真實規格來源仍為 [`PLAN.md`](../../PLAN.md)。本檔記錄現行營運狀態與近期重要變更交接；過時中間紀錄已於 D150 精簡。

## 現行營運摘要（2026-11-18，PLAN v1.112）

- **正式參賽與排程**：FutureEval 秋季主賽（`33121`）、MiniBench 與 Market Pulse 26Q4（`33131`）已啟用 `live` 模式，共用機器人帳號 `311763` 與每週嘗試上限（Claude 200／Gemini 200／GPT 200）；現行窗口以 `config/cycle_campaign.json` 為準（D154／D155 Claude 與 GPT 上限提高，保留正常 UTC 04:00 的七天續期週界）。三線預測模型為 Claude `claude-opus-5-5`（medium／high）、Gemini `gemini-4-carbon-medium`／`gemini-4-carbon-high`（medium／high，D151）、GPT `gpt-6.2-astra`（medium／high）；三線第 1／2 層預測逾時皆為 1800 秒（`run_config_v7`，D152）。`org.forecast-lab.cycle` 每 60 秒執行本地 heartbeat，新題搜尋由 `discovery_v1` 控制為 1800 秒（距關閉不足 1 小時之短窗口 300 秒）。
- **Louis 出國（台北 2026-11-19 晚起約 4 天）**：離開前確認三線 live、0 錯誤、週用量 claude 34／gemini 25／gpt 34（上限 200）、系統睡眠停用、AC 電源。Gemini 依 `agy_routing_v1` 於 UTC 2026-11-21T00:30Z 自動恢復 Carbon medium／high（`src/agy_routing.py` 時間判定，無需人工）。Louis 留言提到「Gemini 4 Neon xhigh 11/21 08:30 額度恢復」，現行核准模型為 Carbon，未更換，回國後確認是否要改 Neon。
- **回報偏好（D146）**：當 Louis 詢問「情況如何」時，除本地營運狀態外，一併查詢各已參賽場次的最新官方分數與排名（附來源與查詢時間；未計分、未上榜或查詢失敗須明確區分）。
- **TG 已移除（D162）**：Telegram 服務、決策板、`project_control.py`（含本機 status）、手機開發續作與 `cycle_monitor` 都已刪除，排程只剩 `org.forecast-lab.cycle`。查詢營運狀態請直接讀帳冊（`data/cycles.jsonl`、`data/cycle_progress.jsonl`、`data/submissions.jsonl`）。
- **專案位置（2026-12-08 搬移）**：`/Users/ucchengg/projects/forecast-lab`（舊 `/Users/ucchengg/forecast-lab` 已不存在）。帳冊中的歷史紀錄仍保留舊絕對路徑；之後若再搬移，須先確認沒有未完成的預測／驗收／人類研究／autoload 作業（見 D162）。

---

## 近期變更交接（D137～D162）

### D162：移除 TG、修正搬移後的 autoload 舊路徑誤判（2026-12-08，PLAN v1.116，已套用）
- **搬移後運作檢查**：搬移後 cycle 在 UTC 04:27～12:53 之間沒有執行，分成兩段：
  1. UTC 04:27～11:27：電腦醒著（TG 每 30 秒的心跳沒有中斷），cycle 也已載入，但 launchd 在 04:26:38 跑完第一輪後就沒有再觸發（agy 搬移紀錄 04:29:42 顯示 `runs = 1`）。讀不到系統日誌，原因未確認；推測可能與 agy 指令環境內執行的 `launchctl bootstrap` 有關。重開機後重新載入，至今正常觸發。之後重裝排程請在一般終端機執行，裝完後幾分鐘內確認 `runs` 有持續增加。
  2. UTC 11:27～12:53：macOS 27.2.1 於台北 19:27 自動安裝並在 19:30 重開機（`AutomaticallyInstallMacOSUpdates = 1`、FileVault 開啟、沒有自動登入）。Louis 重開機後沒有操作；排程到台北 20:52 有人使用電腦時才啟動。也就是說，系統自動更新重開後，機器人要等有人解鎖電腦才會恢復。已建議 Louis 關閉自動安裝 macOS 更新，改成在電腦前時手動安裝。
  已用官方 API 核對主賽、Market Pulse、MiniBench 33204：空窗期間沒有題目開放或關閉，沒有漏題。恢復後的第一題 47083，三線兩層都完成，預測與留言在 UTC 13:16 送出。D161 套用後 46 輪都沒有送出逾時。
- **TG 移除**：Louis 表示 TG 沒有用處，要求完全拔除；選擇不保留本機 status、D153～D162 一起提交。UTC 約 13:05，主持人以 `telegram_bot.py uninstall` 停止服務（搬移後它持續佔用約 100% CPU），並從 `.env` 刪除三行 TELEGRAM 設定（建議 Louis 再到 BotFather 撤銷 token）。GPT 在暫存複本刪除 8 個模組、5 個專用測試、plist 與 `docs/telegram.md`，並更新 AGENTS／README／PLAN；Claude 審查後於 UTC 13:39:27 套用。`data/team_chat/`、`data/telegram_events.jsonl` 保留為歷史。
- **autoload 舊路徑**：`autoload.unclosed` 原本以完整絕對路徑比對 manifest，搬移後已結案的 run 被誤判為未結案，前檢因此提早結束。改為比對末四段後，套用後第一輪（13:39:56Z）前檢警告已回到搬移前那一組（Claude plugins／Gemini credits 基準警告、GPT 模型目錄警告；這些自 11/24 起就存在，D149 後不擋線）。
- **Gemini 舊路徑盤點**：見 `data/operations/d162-tg-removal-20261208/oldpath_audit_report.md`。結論是會影響現行運作的只有 autoload；其餘 7 處恢復流程只在搬移時有未完成作業才會受影響（當時 0 筆），本次不修改。
- **驗證**：暫存複本 3808 passed、2 skipped（沙盒限制 loopback），live 3810 passed。規格：[D162-TG-REMOVAL.md](D162-TG-REMOVAL.md)；備份與 manifest 在 `data/operations/d162-tg-removal-20261208/`。


### D161：送出步驟逾時修正（2026-12-08，PLAN v1.115，已套用、未 commit）
- **Louis 指示「那妳直接修掉吧」**。`submit_v13` 依檔案狀態（dev、ino、size、mtime_ns）快取帳冊解析結果，並依 intent 建立歷史索引；送出、對帳與讀回規則不變。在真實帳冊副本上，新舊版輸出相同（只差新產生的 intent ID），耗時從 103.7 秒降為 2.1 秒。完整離線測試 3942 passed，另新增 `tests/test_d161_submit_cache.py`（5 項）。
- UTC 2026-12-08T02:05:09Z 持 `submit.lock` 原子套用；舊版備份與 manifest 在 `data/operations/d161-submit-cache-20261208/`。依 Louis 直接指示，未經另一模型獨立審查。
- **上線確認**：套用後第一輪 cycle（`02:06:09Z`）狀態為 complete，submit 為 ok，沒有錯誤；送出步驟約 35 秒（02:07:29→02:08:04），修正前是 250～300 秒以上。
- **待辦**：觀察 cycle 是否不再出現 `TimeoutExpired@submit`；47077 已關閉卻仍每輪對帳的 `unknown`，是否要處理待 Louis 決定；commit 待 Louis 指示（與 D153～D160 一起處理）。

#### 修正前診斷（2026-12-08 狀況查詢）
- **現象**：自 UTC 12-04 起，cycle 的 `submit` 步驟經常撞上 `SUBMIT_TIMEOUT_S = 300`（`TimeoutExpired@submit`）；12-05～12-07 每天約 100～155 次，約占當日週期的八成。送出仍會在少數完整的週期內完成，但從 final aggregate 到確認送出的時間，已從 11 月底的約 4 分鐘拉長到 15～69 分鐘。
- **原因（離線量測）**：`Submitter.run` 每次都會處理全部 271 筆歷史 intent，而 `_history`／`_last_operation`／`_event` 每次呼叫都重讀整份 `submissions.jsonl`（5.7 MB）。每輪約重讀 2,900 次，在暫存副本中光本地 CPU 就要 82 秒（cProfile：`read_complete` 占 98 秒中的 97 秒）。正式環境還要加上 API 節流（每次約 4 秒）；另推測有帳冊鎖競爭，合計就超過 300 秒。耗時隨帳冊成長而增加，屬 O(n²)。新的 aggregate 排在迴圈最後，所以最容易被逾時砍掉。
- **47077（主賽數值題）**：UTC 12-05 10:08 寫入時發生 HTTP `TransportError`，readback 無法確認是否送達，狀態停在 `unknown`；題目已於 12:00Z 關閉，但每輪仍會重新對帳。
- **當時建議修法（已由 D161 實作帳冊快取部分）**：每輪只讀一次帳冊並依 intent 建索引；跳過已完成（兩項操作都 `_ok`，且 readback 已 found）的 intent；已關閉題目停止對帳；新的 aggregate 優先處理。不改預測內容，但 `submit.py` 屬受保護程式，修改需升版並登記 §16。
- **官方成績（UTC 12-08 01:44 查詢，`leaderboards/project/{id}/?primary_only=true`，userEntry 為 311763）**：主賽 33121 第 103 名（30 題，未定案，暫估獎金 US$106.5）；Market Pulse 33131 第 161 名（21 題）；MiniBench 33169 已定案，第 27 名，獎金 0；MiniBench 33135 已定案，第 158 名，獎金 0；MiniBench 33204 尚未上榜。這些查詢結果沒有寫入 `resolutions.jsonl`。

### D160：Gemini 換 Neon、GPT 提高推理強度（2026-12-01 台北 01:2x Louis 指示；UTC 18:12 已套用到 live，PLAN v1.114，未 commit）
- **套用結果**：UTC 2026-11-30T18:12:22 持 7 把鎖套用（第 204 次嘗試時機器人才放鎖）。新 campaign 為 `d160_neon_astra_20261201`，前一段是 `auto_20261124T0400Z`。保留計數起點 `2026-11-24T04:00Z` 與三線各 200 的上限，窗口到期 `2026-12-01T04:00Z` 後照常自動續期。18 個檔案的 hash 都和 manifest 一致。
- **驗收**：Gemini T1／T2、GPT T1／T2 四組正式驗收都通過（`acc_1796060672789_af47e91a`、`acc_1796061017329_8992f7ac`、`acc_1796061140000_2f8497ca`、`acc_1796061266059_ad12080e`）。離線測試 3940 項通過、2 項 skip；loopback 測試在本機補跑，2 項通過。所有證據在 `data/operations/d160-neon-astra-20261201/`。
- **live 確認**：套用後第一輪 cycle（18:13Z）狀態 complete，policy 為 ok，讀到新 campaign，沒有錯誤。GPT xhigh 第 1 層約 105～119 秒。Gemini 第一輪因 `quota_exhausted: /usage snapshot or reset is stale` 暫停，這是暫時性的額度讀數問題，套用前 17:29Z 和 11/17 也發生過，與 D160 無關；之後讀數恢復正常。第一筆 Neon high 第 1 層耗時 635 秒，model_check 為 verified。
- **待辦**：監看 Neon 第 2 層耗時（逾時 1800 秒）與 Gemini 週額度走勢（套用時約 71%，12/03 12:16Z 重置）；確認台北 12/01 12:00 自動續期能接上 v8；待 Louis 指示後 commit。
- Louis 指示機器人預測線改用以下設定：Gemini 第 1／2 層 `gemini-4-neon-high`／`gemini-4-neon-xhigh`（effort high／xhigh）；GPT 第 1／2 層 `gpt-6.2-astra` effort xhigh／ultra；Claude 不變。依 D158 前例，這類模型設定切換不需獨立審查，但仍須升版（`run_config_v8`、PLAN v1.114）、完成實機驗收，並持 7 把鎖套用。
- 規格：[D160-NEON-ASTRA.md](D160-NEON-ASTRA.md)。GPT（codex，workspace-write、不連網）在暫存複本 `scratchpad/d160_stage` 實作。主持人負責審查 diff、執行 `acceptance.py --production` 驗收（Gemini／GPT 各兩層），之後用 apply 腳本套用。套用前機器人照舊以 Carbon／astra medium-high 運作，Market Pulse 新題也照舊作答。

### 2026-12-01（UTC 15:43～16:29）人類賽 45413／45444 研究（Cup 33108；建議已交付，結果見 `data/advisory/devmode_20261201b/SUMMARY.md`）
- Louis 回報 45878 已送出（已記入 `data/advisory/manual_submissions.jsonl`）。接著研究 45413 參議院候選人總支出（12/02 23:00Z 截止）與 45444 美國 2026 執行死刑數（12/02 23:59Z 截止）。做法沿用開發模式 `quick_research.py`（GPT astra ultra／Gemini neon xhigh）；Louis 中途指示 Claude 改用 opus **xhigh**，high 版輸出另存為 `claude_high_raw/`。
- Gemini 在 45413 逾時（1800 秒），沒有答案，未重跑；45444 三線都完成。Gemini 週額度在本輪期間重置，跑完後剩 0.946，下次重置 12/08。
- 45444 建議先送三線平均，等 Gonzalez（12/01 約 23:00Z）結果出來再更新。45413 的分歧來自結算時機（FEC 大選後申報 12/03 才到期）；建議值與兩種情境的修正見 SUMMARY。是否送出待 Louis 回報。
- **45413 第二輪（UTC 12/02 03:54～04:17）**：Louis 要求三線重跑，並一定要有 Gemini 意見。這輪在 prompt 加上時間提醒，Gemini 逾時放寬為 2700 秒，三線都完成。Claude 與 Gemini 各自查到 FEC 官方加總 $1,238,902,776，其查詢條件能完全重現題目給的 2024／2022 數字。修正後建議為 Q1 1.45B／中位數 1.49B／Q3 1.53B，見 SUMMARY 的 round 2。
- 45444：Gonzalez 已於 12/01 美東晚間執行，累計 40；最終建議採「已執行」條件版 0.1／0.1／6／78.5／15.3。Hasan 第 10 巡迴法院至 UTC 12/02 15:4x 仍未裁定。

### 2026-12-01 人類賽當日截止題研究（Cup 33108；已完成，結果見 `data/advisory/devmode_20261201/SUMMARY.md`）
- Louis 要求研究當日截止的人類賽題目：45915 Time 年度風雲人物（05:01Z）、46032 Mourinho（13:00Z）、46044 NVDA 最高還原收盤價（14:00Z）、45878 OpenRouter 12/21–27 週 token 用量（18:00Z）。沿用 11-30 的開發模式 `quick_research.py`（GPT astra ultra／Gemini neon xhigh／Claude opus high；每線各呼叫一次、只開網路搜尋；不寫入預測帳冊、不計入每週次數）。4 題建議都已交付，由 Louis 自行判斷並手動送出。
- **Louis 指示（約 01:07Z）**：GPT 與 Gemini 改用 adapter 內建的 tier2 子代理路徑另跑一輪，Claude 不開子代理。僅適用於人類賽開發模式研究，機器人預測線仍固定關閉子代理（AGENTS 規則 5），repo 程式未修改。實際結果：GPT 四題都沒有啟動子代理；Gemini 在 45878 兩次呼叫 `TypeName: "researcher"`，與宣告的 `flab-tier2-research` 名稱不符，2～6 秒內 ERROR 後由主代理繼續完成。所有執行 `violations: []`，log 中沒有網頁以外的工具。若之後要讓 Gemini 子代理真的能用，prompt 需寫明子代理名稱，並先完成 §7.6 驗收。
- 查證：NVDA 季配息自 2026-05 起為 $0.25，12/2 除息，因此 10/6 的還原紀錄 239.24 會被調整為約 238.85（Claude 線誤用舊的 $0.01 配息）。

### 2026-11-30 人類賽急件研究（Cup 33108；已完成，結果見 `data/advisory/devmode_20261130/SUMMARY.md`）
- Louis 指定研究 4 題：46553（台北 12/01 01:00 截止）、45412 與 45524（07:00）、46983（08:00）。用既有 `human_advice.py research` 逐題執行，batch 為 `data/advisory/{us_iran_46553,us_debt_45412,irr_toman_45524,senate_dem_leader_46983}_20261130`；等待程式遇到機器人持鎖或避讓時重試，超過各題最晚開始時間就略過。
- **一次性優先例外（Louis 授權）**：本輪人類研究排在「距截止超過 24 小時的 Market Pulse 題」之前。理由：Market Pulse 以子題截止時的 spot 分數計分，這批題目要到 12/07 04:00Z 才截止。FutureEval 主賽、MiniBench，以及 24 小時內截止的 Market Pulse 題仍維持原本的優先順序。做法是在暫存區用包裝程式替換 `bot_priority`，不修改 repo 程式碼，只適用於本輪，D139 規則不變。
- 研究完成後，由主持人撰寫英文報告；時間允許時再做 Gemini 留言。所有題目都由 Louis 本人判斷並手動送出。
- **改用開發模式（UTC 16:2x）**：46553 等不到鎖，改以開發模式做 GPT 單線快速研究（`gpt-6.2-astra` high），主持人另以搜尋核對，建議約 1%，已交付 Louis。之後 Louis 指定本輪 Gemini 用 `gemini-4-neon-xhigh`、GPT 用 `gpt-6.2-astra` ultra，Claude 維持 `claude-opus-5-5` high。
- 原 pipeline 等待程式已在准入前停止（`human_advice` 的 advisory admitted 18／finished 18，沒有未決嘗試）。其餘 3 題改用暫存區 `quick_research.py`：每線呼叫一次，用 tier1 adapter，只開網路搜尋。Gemini 呼叫期間持有 gemini 鎖並記錄額度快照（沿用 D156 分析呼叫的先例）。不進預測帳冊、不計入專案每週次數。輸出在 `data/advisory/devmode_20261130/q{45412,45524,46983}/`。
- **完成（UTC 17:19）**：4 題建議都已交付。Louis 已手動送出前 3 題：46553 送 3%；45412 送 Q1／中位數／Q3 為 40.88／40.93／40.99T；45524 送 >250k 約 95%，分位數 296k／316k／338k。46983 建議 Schumer／Van Hollen／其他 93／6／1，交付時尚未確認是否送出。
- 過程中有兩次暫存程式錯誤，都已修正：Gemini schema 用了相對路徑，導致兩次呼叫在 1 秒內 cli_error，沒有實際呼叫模型；紀錄程式讀取 `AdapterResult.violations` 失敗，但 Claude 結果已從 raw stream 救回。
- 待查：Gemini Neon 不在 adapter 的 `MODEL_LABELS`，所以 model check 顯示 mismatch，但 log 已確認標籤為「Gemini 4 Neon (XHigh)」。主賽 47030 的時間軸顯示，Gemini 排隊加上 cycle 間空等約 20 分鐘，已列入成績檢討的待改清單。Market Pulse 這次延後只影響作答時間（spot 計分），Gemini 鎖釋放後機器人會自動恢復。

### 2026-11-30 機器人賽成績檢討（分析完成，待 Louis 決定；唯讀分析，未改預測行為）
- Louis 要求：依開獎結果整理整合現況，並請 Gemini 與 GPT 詳細分析可改進之處。
- 資料：`resolve.py` 新增 71 筆結算事件（69 resolved、2 annulled），可計分 85 題。`agg_backtest.py` 共 30 題二元題，各段落仍少於 30 題，只做描述。官方本隊名次（UTC 11-30 01:30）：主賽第 168 名（7 題）、MiniBench 33169 第 34 名（58 題）、MiniBench 33135 第 158 名（已定案）、Market Pulse 第 130 名（13 題）。依 D127，不記錄參賽人數或他人條目的推算值；對話中曾引用這兩項，已向 Louis 說明。
- 分析：Gemini 使用 `gemini-4-carbon-high`，finish-only、不用 credits、log verified；GPT 使用 `gpt-6.2-astra` ultra，codex 唯讀沙箱、不連網。兩者只讀已結算資料。報告、資料包與證據存於 `data/operations/perf-review-20261130/`（`gemini_report.md`、`gpt_report.md`，不進 Git）。
- Claude 已查證的發現：
  - 數值 prompt 只寫閉區間要留在界內，沒有說明開放邊界時分位數可以放到界外。GPT 有 30／64 次嘗試把尾端放到開放邊界外；Claude 只有 6／63 次，Gemini 只有 5／50 次。
  - 11-16 MiniBench 爆量期間，`tier2_token_breaker` 擋下 GPT 的第 2 層 16 次、Gemini 的 10 次，導致 11 題第 2 層只由 Claude 執行。
  - Gemini 缺線 16 題中有 13 題在 11-16～17（訂閱耗盡期間），Claude 缺線有 7 題在 11-16（quota_exhausted）。
  - gpt-6-astra 在 31 題二元題中，有 28 題是第 1 層各線裡最高的 Yes 機率。
  - 三線中位數（R2）的回測方向與 GPT、Gemini 一致。
- 待決：各項建議都需要 Louis 指示後才能升版並事先登記。`resolve.py` 只輪詢已過預定結算時間的題目，所以主賽有 4 題官方已計分，本地卻沒有結算事件。

### D159：二元題整合規則離線回測（2026-11-19，PLAN v1.113，已結案、未提交）
- 起因：Louis 請 Claude 與 GPT（`gpt-6.2-astra` ultra）審查外部「預測 Bot 模型配置筆記」；雙審結論為截斷與結算條件已實作、共用情報層違反 D36，唯一值得驗證的是融合方式（`agg_v1` 各線未先截斷，單線極端值拉力大於算術平均）。Louis 指示「好，安排第 1 項離線回測」。
- 已完成：規格與事先登記 [D159-AGG-BACKTEST.md](D159-AGG-BACKTEST.md)、PLAN §4.2／§15／§16；UTC 2026-11-19 手動執行 `resolve.py` 新增 13 筆結算（本地已結算 14 題，二元 8 題，未滿 30 題只描述）。
- 實作與驗證：GPT 在隔離副本實作 `src/agg_backtest.py`、`tests/test_agg_backtest.py`；Claude 審查補上整合／送出層級汙染排除（比照 `score.py`）。相關 93 passed、完整回歸 3899 passed；與 `score.py` 可計分二元題集合一致。
- 首次結果（8 題，只描述）：R1 與 R0 相同、R2 每題 +0.91 peer、R3 每題 −0.32 peer；`agg_v1` 不變。詳見 D159 專檔 §7。
- GPT 審查 r1（`reviews/gpt-d159-r1.md`）：REQUEST CHANGES；Claude 採納 B1、B4～B8，不採納 B2、B3，修正規格 r2 見 D159 專檔 §8（選樣改用 `score.evaluate_scoreboard`、重新開放閘門、依設定分段）。r2 已實作（選樣改用 `score.evaluate_scoreboard`、依設定分段）；GPT 複審 r2 REQUEST CHANGES，Claude 採納 1、2、5、6 並自行修正為 r3（完整回歸 3923 passed，真實資料仍 8 題、結果不變）；GPT r3～r5 聚焦複審陸續指出發布競態等邊界情境，Claude 以 CLI 全程持有 `resolve.lock`、無緩衝 stdout、資料夾缺席時改用空暫存資料夾修正（完整回歸 3928 passed）；r5 剩餘項已依建議修正；Louis 選擇不跑 r6 直接結案（無 GPT 正式 PASS，如實記錄）。詳見 D159 專檔 §9、§10。
- 待辦：(1) 提交暫緩：Louis 於 2026-11-19 指示「等 GPT 做完再審查」，待 GPT 進行中的工作完成並經 Claude 審查後，再與工作區未提交的 D153～D158 一併處理（PLAN.md 混有兩者修改）；(2) 已結算二元題滿 30 題後，先 `resolve.py` 再 `.venv/bin/python src/agg_backtest.py --report` 重跑。預測行為不變。

### D157：原 Carbon、Opus備援與11/21恢復
- Louis 最後確認：Gemini 主模型保留原 Carbon medium／high，訂閱耗盡後暫用 agy Opus5.5 High；台北11/21 08:30起新呼叫回原 Carbon。原槽上限與週計數保留，實際模型與官方桶另記。
- Gemini 訂閱已0%、當時credits8且不能再完成審查；套用前新預測手設關線避免扣點，舊呼叫自然收尾。Opus權限29項PASS、最終Carbon版3871項完整離線PASS；Orchestrator不啟用；獨立Claude opus_r6技術審查PASS。是否已恢復開線以D157 manifest為準，代審採用以Louis明示紀錄為準。
- 設定、隔離與回歸驗證、獨立審查及部署狀態見 [D157-AGY-ROUTING.md](D157-AGY-ROUTING.md)。


### D156：Gemini credits 與人類賽缺線補全（2026-11-17，PLAN v1.110）
- Louis 再次確認 credits 授權，修正缺漏訂閱 reset 誤擋新鮮 credits；人類研究只補從未開始的模型，Gemini 英文留言可用 credits 並獨立計入共用週上限。
- UTC 05:17:22 已正式套用 quota_policy_v9／budget_handoff_v8；Gemini r3 PASS，修正後相關194項與總計713項互異案例通過。原週計數／期限保持。
- **GTA VI 補全完成（UTC 05:50）**：三模型各一次有效研究、無缺線，Gemini 英文留言一次完成並單獨關帳。完整英文報告 `reports/advisory/2026-11-17_46337_en_v2.md`、可貼留言 `reports/advisory/2026-11-17_46337_comment_en.md`；台北11/18 08:00前本人判斷與手動送出。原兩線報告與原始答案保留，無自動提交或重試。
- 隔離測試、Gemini 獨立審查、部署及 GTA VI 補全實證見 [D156-ADVISORY-CREDITS.md](D156-ADVISORY-CREDITS.md)。舊兩線報告與原始答案保留，不重跑 Claude／GPT，不自動人類提交。

### D155：GPT 每週次數上限與 Claude 可用性（2026-11-17，PLAN v1.109）
- 依 Louis 明確指示，GPT 130 → 200；現行三線各 200。保留根計數、正常週界、機器人優先及預留，Gemini credits 備援延續。
- `quota_policy_v8`／`budget_handoff_v7`；測試、Gemini 審查、正式套用與完成後的 Claude 真實呼叫驗證，見 [D155-GPT-CAP.md](D155-GPT-CAP.md)。
- **GTA VI 人類賽接續（UTC 2026-11-17 04:39）**：Louis 本輪要求開啟後，既有 `human_advice.py` 在機器人空檔完成 Claude／GPT 各一次有效研究，兩線整合與英文報告已核對；Gemini 因額度／重置讀數過期未開始預測，最後留言編輯另因訂閱容量須預留機器人而未開始。英文報告見 `reports/advisory/2026-11-17_46337_en.md`，原始研究與追加交付紀錄在 `data/advisory/gta6_20261117/`。截止仍為台北 11/18 08:00，由本人判斷並手動提交；無額外重試或人類帳號提交，沒有改動正式預測行為。本段為 D155 當時狀態；D156 補全進度與交付以本檔上方及 D156 專檔為準，原始輸出保留。

### D154：Claude 每週次數上限（2026-11-17，PLAN v1.108）
- 依 Louis 指示提高 Claude 可用量，專案上限 130 → 200；Gemini 200、GPT 130 維持。完整保留本週已用量與正常續期週界，不擴大官方訂閱或啟用付費 API。
- `quota_policy_v7`／`budget_handoff_v6`；實際測試、Gemini 獨立審查與套用紀錄見 [D154-CLAUDE-CAP.md](D154-CLAUDE-CAP.md)。
- GTA VI 來源研究已完成；正式多模型研究仍須機器人空檔，不因提高次數而插隊。

### D153：Gemini AI credits 備援（2026-11-17，PLAN v1.107）
- Louis 明確授權將自購點數作為 Gemini 訂閱耗盡後的備援；實作 `quota_policy_v6`、官方 agy `useG1Credits=true` 及 `budget_handoff_v5`，保留所有歷史次數與上限。
- 驗證、套用與營運摘要見 [D153-AI-CREDITS.md](D153-AI-CREDITS.md)。

### D152：第 1／2 層預測逾時放寬為 1800 秒（2026-11-14，PLAN v1.106）
- **原因**：D151 換用 Gemini 4 Carbon 後，Gemini 第 1 層近 24 小時 7 次有 6 次撞 600 秒逾時（換模型前 0 逾時）；Louis 指示三線都放寬到 1800 秒。
- **內容**：`run_config_v5`（`timeouts_s` 1800／1800／repair 300）、`escalate.py` 允許 v5、`budget_handoff.py` 授權集合加入 `PLAN D152`；以 600／1200 秒校準的情境測試改用 `legacy_forecast_timeouts` fixture。完整離線回歸 3731 passed。
- **部署**：UTC `2026-11-13T17:56:41.870Z` 持 7 把鎖原子套用，登記 `d152_forecast_timeouts_20261113`（D152→D151→`auto_20261110T0400Z`，計數起點不變，`2026-11-17T04:00Z` 自動續期）；備份與 manifest 在 `data/operations/d152-forecast-timeouts-20261113/`。
- **部署後確認**：首個自然週期 `cycle_1794592625966_0121bd58`（UTC 17:57:05）complete、0 錯誤、preflight ok、`worker_timeout_s` 6300、campaign 為 D152。
- **待辦**：觀察 Gemini Carbon 第 1 層實際耗時與逾時是否消失。程式變更已提交並推送（`f8f3a9d`）。

### D151：Gemini 預測線升級為 Gemini 4 Carbon 與窗口無縫接續（2026-11-12，PLAN v1.105）
- **模型與升版設定**：`config/run_config_v2.json` 升為 `run_config_v4`（`players.gemini.tier1` = `gemini-4-carbon-medium`／`medium`、`players.gemini.tier2` = `gemini-4-carbon-high`／`high`；`acceptance.gemini` 與 TG 問答維持 `gemini-3.8-flash-low`）。`src/adapters/gemini.py` 補入 `Gemini 4 Carbon (Low/Medium/High)` 日誌模型核對映射，`src/quota.py` 相容 `gemini-4-carbon-` 前綴，`src/escalate.py` 允許 `run_config_v4`，並同步兩份測試保護雜湊 fixture。
- **窗口接續（`budget_handoff_v4`）**：`src/budget_handoff.py` 新增有界 `continuous_v11` 設定接續，於 UTC `2026-11-12T15:19:42.805Z` 持全部 7 把鎖確認 0 在途工作後原子套用並登記 `d151_gemini_carbon_20261112`，完整保留 `2026-11-10T04:00:00.000Z` 根計數起點、每週上限與 `2026-11-17T04:00:00.000Z` 到期自動續期；3722 項離線回歸全過。

### D150：過時排程、文件、中間審查與本機舊備份清理（2026-11-11，PLAN v1.104）
- **背景排程退役**：卸載 D149 後已 100% 空轉的 `org.forecast-lab.line-recovery` LaunchAgent（`config/line_recovery.json` 設為 `"enabled": false`），移除未使用的 `line-recovery`／`resolve`／`report` plist 範本，並從 `launchd/run.sh` 移除每 60 秒後置的 `auto_reaccept.py tick` 觀察呼叫。
- **文件與規格對齊**：更新 `AGENTS.md`（同步更新兩份測試保護雜湊）、`CLAUDE.md`、`README.md`、`launchd/README.md`、`docs/telegram.md`、`docs/tournament_checks/metaculus-cup-fall-2026.md`、`config/tournaments.json` 與 `PLAN.md` §1～§13 過時條文，並移除 `PLAN.md` §14 早期回合制審查對話紀錄。`config/run_config_v2.json` 與 `config/quota_policy.json` 因連同 `_notes` 綁定現行 `live` 窗口雜湊，維持原位元組不動。
- **過程檔與本機空間清理**：刪除 `reviews/` 中間退件回合與作廢提案審查（保留全部最終 PASS 報告與驗證 manifest）、刪除 `docs/tasks/` 已取代提案草稿，並清理本機未進 Git 的 `scratch/`、`reports/` M2 舊報表及 `data/operations/` 舊外掛備份壓縮包（保留全部核心 JSONL 帳冊、`data/raw/`、`data/cli_pins/`、D138 無損封存與 `reports/advisory/`、`reports/practice/`）。

### D149：拔除永久停線、窗口自動續期與截止前保底送出（2026-11-11，PLAN v1.103，`b9faa7f`）
- **拔除永久停線**：前檢只留手設開關（`players_enabled`、`submit_mode`、第 2 層子代理禁用）擋線，其餘檢查與讀取例外皆降為 `warnings`；`line_stopped` 只認帶 `until` 的限時等待（`TIMED_WAIT_REASONS`）。
- **不等慢線／缺線與自動續期**：同一題至少有一模型完成答案時，等待超過 15 分鐘或趕不上截止的線不再阻擋整合（`lines_not_waited_for`）；7 天 `live` 窗口到期由 `live_window_v1` 自動續簽下一週窗口（已續為 `auto_20261110T0400Z` 至 `2026-11-17T04:00:00Z`）。
- **截止前保底送出（`deadline_fallback_v1`）**：題目截止前只要至少一個模型有完整預測答案與必要說明且無 `leak_confirmed`，即以 `salvaged_inputs` 整合送出並附保底留言；0 模型完整答案時維持 `no_valid_inputs`，不送中性先驗。經官方 Codex CLI（`gpt-6-astra` `medium`）獨立審查 PASS（[`gpt-d149-r18.md`](../../reviews/gpt-d149-r18.md)）與 3707 項離線回歸全過。

### D143～D147：基準檢查與 CLI 版本相容性放寬（2026-11-06～11-08）
- 移除三家 CLI 純版本更新停線規定（[D143](D143-BASELINE-RELAX.md)、[D145](D145-CLI-UPGRADE-CHECK.md)），日常開發目錄變更改列不擋線（[D144](D144-DEVELOPMENT-CATALOGS.md)），並補齊官方 Codex 外掛 `latest` 別名相容（[D147](D147-CODEX-CACHE-ALIAS.md)）。

### D137～D139：主賽、30 分鐘搜尋、Market Pulse 與資料封存（2026-11-05）
- **主賽與擴充啟用**：啟用 FutureEval 主賽＋MiniBench（[D137](D137-MAIN-LAUNCH.md)），隨後啟用 30 分鐘新題搜尋（60 秒 heartbeat）、Market Pulse 26Q4 機器人參賽與 `human_advice.py` 人類賽手動參考入口（[D139](D139-EXPANSION.md)）。
- **資料無損封存**：兩份大型覆蓋率模擬檔與一份重複 CLI 候選檔已完成無損封存與去重（`data/` 約減 769 MB），還原方式見 [D138](D138-DATA-CLEANUP.md)（請保留 `data/archive/d138/`、`data/operations/d138-data-cleanup-20261105/` 及對應 `.archived.json`）。

## D163（2026-12-08 台北深夜，Claude）— 已套用、commit 255928b、已 push

- A1（二元 `agg_v2` 三線中位數＋`shadow_aggregates.agg_v1`）與 B（`forecast/reconcile/repair_numeric_v2`）由 GPT-6.2 Sol ultra 實作、Claude 審查並補強 `escalate.py`（舊紀錄無影子值時退回 `probability`）。
- 2026-12-08T15:59:28Z 持 8 把鎖一次套用（第 1 次即取得）；備份與 manifest：`data/operations/d163-agg-median-20261208/`。套用後 live 完整離線測試 3860 passed。
- 套用後首輪 cycle（15:59:53Z）為 `attention`：47149 的舊 offer（agg_1796149489984，12-01 18:24Z）被新守門擋下（需 agg_v2＋影子）。該題已於 2026-12-01T18:53Z 關閉，12-01 當天已因「question is not open」被拒；這次只是套用後重新評估一次並留下終態拒絕，不是漏送，不需處理。之後至 17:48Z 共 54 輪 cycle 皆 `complete`、無錯誤。
- 待辦：觀察第一筆 `agg_v2` 新整合是否帶影子值（至 17:51Z 尚無新題目，0 筆）。
- 已 commit `255928b` 並 push（Louis 指示）。
- D164（Market Pulse，Gemini Neon xhigh）報告已完成：`data/operations/d164-market-pulse-review-20261208/gemini_report.md`。主要結論：零更新的過時損失（約 −6.6 分／題，集中在雙週金融題）與 VIX 盤中最高值、HY OAS 錨定。Claude 審查見同資料夾 `claude_review.md`（衡量期在截止後才開始，running max 硬下界不適用；Wave 2 Gemini 缺席是訂閱耗盡，非故障）。
- **D164 Louis 決定（2026-12-08 UTC 約 18:30）**：Market Pulse 升版為「截止前重算＋專屬提示」，重算輪沿用現行第 2 層觸發。本季只剩 9 題（12-14 16:00～17:00Z 開題，12-18 04:00Z 一題、12-21 04:00Z 八題截止），須在 **2026-12-14 16:00Z 前**套用，避免看到這些題的機器人輸出後才改機器人（硬性規則 2）。規格：`docs/tasks/D164-MARKET-PULSE-REFRESH.md`；GPT-6.2 Sol ultra 在暫存複本實作，Claude 審查並持鎖套用。

## D164（2026-12-09 UTC，Claude）— Market Pulse 截止前重算＋專屬提示（已套用）

- GPT-6.2 Sol ultra 實作於 `scratchpad/d164_stage`（報告 `D164_REPORT.md`）；Claude 審查 submit／scheduler／continuous／cycle／aggregate／comment／discovery 差異，補 `d164_handoff.idle_metadata`：非 MP、題目已關閉的 `unknown` intent（47077）只列出不阻擋，另加 3 個參數化測試。
- live 資料 APFS 複本 dry-run 與 `--apply` 皆通過：三線本週已用各 6、上限 200、根計數起點 12-08 04:00Z 不變；帳冊僅追加；模擬 12-15 04:00Z 續期後仍為 `continuous_v12`／`market_pulse_v2`。
- 套用程式：`data/operations/d164-market-pulse-refresh-20261209/apply.py`（先持 8 鎖安裝檔案＋smoke，再以 `d164_handoff.py --apply` 接續）。期限 2026-12-14 16:00Z。
- **已套用**：2026-12-09T01:11:42Z 安裝（8 鎖、smoke 通過）並接續為 `d164_market_pulse_20261209T011142Z`（`continuous_v12`），三線本週已用各 6；live 完整離線測試 3955 passed；套用後首輪 cycle complete。
- 待觀察：12-14 16:00～17:00Z 最後一波 9 題初答；12-17 22:00Z（46211）與 12-20 22:00Z（其餘 8 題）起的重算是否開始、送出（看 `data/market_pulse_refresh.jsonl` 與 submissions 的 `round: refresh`，**不讀預測內容**）。結算後依 PLAN §4.3 D164 事先登記做描述性分析。

### D165　GPT 兩層改用 GPT-6.3 Astra high（PLAN v1.119）

- 2026-12-12T06:36:30Z 持鎖接續 D164，現行窗口 `d165_gpt63_astra_20261212`。初估與複核均明確指定 `gpt-6.3-astra`、`high`。既有嘗試的格式修復保留原設定。Claude、Gemini、Market Pulse 與週界不變。
- Codex 0.177.3 受限目錄停用額外用戶端工具探索，保留託管搜尋。首次工具清單無法確認，其後兩次 Smarkets 開頁失敗。GPT 驗收改用既有候選 Manifold，兩層各 29 項通過。五輪共 15 次呼叫含失敗紀錄，已列入週計數。套用時 GPT 47/200、Claude 和 Gemini 各 33/200。
- 完整離線測試 3,960 項通過。套用後 GPT 兩層前檢均無錯誤或警告。備份、驗收紀錄與收據見 `data/operations/d165-gpt63-astra-20261212/`。舊有已關題的 unknown 維持原對帳流程。
