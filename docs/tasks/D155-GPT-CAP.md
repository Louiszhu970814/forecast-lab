# D155 — GPT 每週上限 200 與 Claude 可用性驗證

Louis 於 2026-11-17 明確指示 GPT 也調至 200，完成後驗證 Claude 目前可用性。

## 變更與邊界

- `quota_policy_v8`：Claude／Gemini／GPT 每週嘗試各 200 次。GPT 由 130 提高；其餘 token、並行、機器人優先、22 次預留及官方額度限制保留。
- `budget_handoff_v7` 僅接受 `PLAN D155` 與精確的 200／200／130 → 200／200／200。D154 的 v6 與其他歷史契約不變，來源 hash、根計數與全部歷史用量、原週界、模型與場地均保留；正常續週沿用新上限。
- Gemini AI credits 選項維持，新增政策 v8 相容。未購買或改變官方訂閱額度。
- 完成後，以官方固定 Claude CLI、正式 `claude-opus-5-5`／medium、空白暫存目錄與無工具 profile 做一次最小合成可用性測試。僅驗證當下模型呼叫，無比賽題目、平台寫入或完整隔離驗收結論；沿用既有 autoload 呼叫記帳，計入共用驗收次數；僅觀測此次工具宣告與回覆，不放置 canary、不變更基準，也不改寫既有隔離驗收結果。

## 驗證與套用

隔離副本 `/tmp/flab-d155-gpt-cap` 不含正式資料或憑證。測試、Gemini 獨立審查、部署及 Claude 實測結果待實際完成後追加。操作證據保存於 `data/operations/d155-gpt-cap-20261117/`。


### 離線測試與獨立審查

- 228 項針對測試、376 項預算／排程／人類研究／舊版本回歸通過，合計 604 個不同測試。涵蓋兩段接續根計數、GPT 已用量與驗收成本、22 次預留、200 次硬上限、未知呼叫、精確授權／來源與單一接續、舊 v6 契約、完整續週及登記，以及 Gemini credits 新版本相容。
- Gemini 官方 agy／Gemini 4 Carbon (Medium) 於 UTC `04:30:32.533Z–04:31:03.774Z` 完成獨立審查：PASS、無 blocking。只使用 finish 工具，模型 log 核對 verified；`useG1Credits=false`。
- /usage 當時顯示 Gemini 週桶 0、5 小時桶 reset 未提供；兩次本機 gate 檢查未進入模型呼叫。改以新鮮觀測判讀、保留官方 CLI 的不扣 credits 設定後，一次真實審查成功。這是開發審查的呼叫驗證，不修改正式預測額度准入，也不從顯示為 0 推論官方 CLI 一定不能用。
- 兩項 non-blocking 已處理：修正政策驗證錯誤訊息納入 v8；Claude 可用性測試沿既有 autoload 的 acceptance_call_started／finished 記帳，保留既有隔離驗收結果，成功或失敗均計一次。


### 正式部署與 Claude 實測

- UTC `2026-11-17T04:31:48.729Z` 七鎖部署完成，登記 `d155_gpt_cap_20261117`，來源 `d154_claude_cap_20261117`。三線各 200 次，root 保持 `2026-11-17T04:00:00.000Z`、截止保持 `2026-11-24T04:00:00.000Z`；來源 hash、live window 及政策 hash 讀回一致，帳冊原始 prefix 完整保留。部署時 0 在途呼叫、0 未決送出。
- 既有自動排程於 UTC `2026-11-17T04:32:20.890Z` 記錄新 campaign `active`；未手動重啟或重跑任何比賽題目。Gemini AI credits 選項仍啟用。
- Claude 最小合成可用性／宣告測試於 UTC `2026-11-17T04:32:03.680Z` 完成 PASS；官方固定 CLI `2.1.316`、請求與回報均為 `claude-opus-5-5`、medium，模型核對 verified、error_type null、正確回傳隨機 nonce。只呼叫 StructuredOutput 1 次，沒有網頁／檔案／命令工具或平台寫入。
- 沿既有 autoload 記帳：本週 Claude 呼叫計數 `0 → 1`，existing_acceptance_status_preserved=true；未宣告整體隔離驗收通過或未來額度保證。原始證據與結果在 `claude_probe_raw/`、`claude_probe_result.json`，共用 `acceptance.jsonl` 追加 started／finished 紀錄。
- 審查後僅修改錯誤訊息文字，30 項相關離線測試重跑通過（屬前述 604 的子集）。
