# D153 — Gemini 訂閱耗盡後使用 AI credits 備援

- 授權：Louis 於 2026-11-17（台北）說明已購買備用點數，要求「開放可以使用 ai credit」，只作備援，以便預測自動繼續。
- 整合：GPT／Codex。PLAN v1.107 §7.7、§9、§15、§16。
- 實作僅依營運中繼資料與合成測試；未閱讀開放／即將開放題的預測內容，未手動補答或重跑已提交題目。

## 行為與範圍

`quota_policy_v6` 的 Gemini `ai_credits_fallback=true`、`credits_must_be_zero=false`。預測第 1／2 層與格式修復的 `AdapterRequest.allow_ai_credits` 明確帶到 `agy --settings` 的 `useG1Credits: true`。官方 CLI 先使用訂閱額度，耗盡後才用既有 credits；本程式不會購買或儲值，也不改全域帳號設定。驗收／TG 等呼叫沒有預測 request 授權，保持 false。

新鮮且有效的正值 credits 觀測可替代週桶／五小時桶不足的等待及估計保留線；0 點時走原訂閱准入。未知、負數、無限值、過期觀測不視為可用備援。排程可依新點數觀測解除額度等待，不能解除次數上限、token 熔斷或在途工作等待；模型真正回報 quota_exhausted 時仍維持既有有限退避。

每週嘗試上限維持 Claude 130／Gemini 200／GPT 130；單線並行 1、token 熔斷、模型、prompt、工具權限、整合及送出規則均不變。既有 baseline D54 非零點數的歷史診斷依 D149 只記 warning，不會擋線。

start／finished 記錄政策版本與備援開關，完成紀錄保存前後點數，標為 `unattributed_balance_observations`。因點數可同時被其他專案使用，餘額差不是該次預測扣點成本；不修改歷史資料。

官方依據（2026-11-17 查閱）：

- [CLI AI credits](https://antigravity.google/docs/cli/credits?hl=en)
- [CLI settings reference](https://antigravity.google/docs/cli/reference?authuser=8)

## 不中斷計數的部署

`budget_handoff_v5` 僅接受 `PLAN D153`、僅允許 quota policy 雜湊改變，保留 run config、每週上限、根計數起點、場地、排程和窗口截止。舊註冊與預測帳冊只追加。下一週仍依 D149 自動續期。

部署時持 cycle／scheduler／submit／三線／live-window 共 7 把鎖，確認無在途嘗試與未結送出意圖後，逐檔原子替換並註冊接續窗口；操作意圖、備份與結果在 `data/operations/d153-ai-credits-20261117/`。鎖忙時不終止在途模型。

## 驗證與營運

- 專用離線測試涵蓋實際 adapter 參數（只有帳務鍵改變）、預測與修復、壞／過期／零餘額、額度等待重評、每週上限與 token 限制、歷史窗口計數及不合法接續拒絕。
- 隔離副本全套首輪：3747 passed／3 failed／2 skipped（160.44 秒）。兩項為 D121 舊 credits=0 情境沿用了新政策，已改為明確使用 v5 fixture 並重跑通過；另一項為 macOS 沙箱禁止 `sysctl kern.boottime`，經授權以同一離線防護 runner 在沙箱外重跑 1 passed，未改生產碼。新增排程／非法接續測試後，最終相關回歸 150 passed（含全部 32 項 D153 測試）；全部未解失敗為 0，套件共 3761 項通過驗證、2 項既有跳過。
- 首次盤點 UTC `2026-11-17T00:17:24.477Z`：近 48 小時確認送出 53 題／53 則留言；前 24 小時 2 題，後 24 小時 51 題。完成嘗試 Claude 80／Gemini 41／GPT 72；錯誤 Claude quota_exhausted 6 次、Gemini／GPT cli_error 各 1 次。嘗試數不等於題數、不是準確度或排名。
- UTC `2026-11-17T00:12:36.976Z` 的 CLI 帳冊快照：Gemini 週桶約 4.51%，五小時桶 100%，credits 2,500。D96 已記錄週桶讀數不一致，此為觀測值，不推算可做幾題。

## 套用結果

- UTC `2026-11-17T00:28:06.665Z` 已在 7 鎖、0 未完成嘗試、0 未結送出意圖下套用並註冊 `d153_ai_credits_20261117`。
- `quota_policy_v6` 物件 SHA-256：`fbe1d0f99c631babc16ae659a48ddfdca46e8905a0f14db53a27be7a19e4acef`；campaign：`73cc64398fd2451c23785aee33ff302f68f85724e79588b66029e045c9bdefa2`。
- UTC `00:29:05.387Z` 正式設定／live-window／註冊接續核對通過；根計數起點仍為 `2026-11-10T04:00:00.000Z`，截止為 `2026-11-17T04:00:00.000Z`，三線每週上限 130／200／130。
- 該截點近 48 小時已送 54 題與 54 則留言（前 24 小時 2，後 24 小時 52）；錯誤仍為 Claude 額度不足 6 次、Gemini／GPT CLI 各 1 次。
- 已確認設定和離線備援流程；尚未觀察到訂閱真正耗盡後的實際扣點，不宣稱端到端付費請求已實測。沒有為測試而刻意耗盡訂閱或點數。
- 自然排程已於 UTC `2026-11-17T00:28:44.925Z` 載入 D153 窗口並記為 active；新題搜尋亦已記錄 D153 campaign，未手動觸發補答。
