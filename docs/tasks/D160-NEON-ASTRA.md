# D160：Gemini 換用 Neon、GPT 提高推理強度（任務規格）

## 決策

Louis 於 2026-12-01（台北 01:2x）指示機器人預測線改用以下模型與強度：

| 線 | 第 1 層 | 第 2 層 |
|---|---|---|
| Gemini | `gemini-4-neon-high`，effort `high` | `gemini-4-neon-xhigh`，effort `xhigh` |
| GPT | `gpt-6.2-astra`，effort `xhigh` | `gpt-6.2-astra`，effort `ultra` |
| Claude | 不變（`claude-opus-5-5` medium／high） | 不變 |

格式修復沿用各線本次預測的模型，與 D158 相同。依 D158 的決策紀錄（Louis：「這種換設定應該是不用審查了」），這類模型設定切換不需要獨立審查；但仍須升版、登記 PLAN，並完成實機驗證後，才能持鎖套用。

## 範圍

以 D158（`data/operations/d158-gpt62-astra/`：prepare.py、apply.py、validation.json、manifest.json）與 D151 為範本：

1. `config/run_config_v2.json`：版本升到 `run_config_v8`，依上表修改 players。逾時維持 1800 秒。
2. `src/adapters/gemini.py`：在 `MODEL_LABELS` 加入 Neon 四個等級的標籤。`agy models` 顯示的標籤為：`Gemini 4 Neon (Low)`、`(Medium)`、`(High)`、`(XHigh)`。補上後，log 的 model check 應為 verified，不再是 mismatch。
3. `src/agy_routing.py`：主設定由 Carbon 改為 Neon，第 1 層 `gemini-4-neon-high`／high，第 2 層 `gemini-4-neon-xhigh`／xhigh。D157 的 Opus 有界備援與恢復邏輯保留，恢復時回到 Neon。路由名稱等 metadata 若寫死為 `carbon`，要改成中性名稱或 `neon`，並保持舊事件的相容讀取。
4. `src/quota.py`（約第 979 行）：Gemini 額度桶的型號前綴判斷要納入 `gemini-4-neon-`。其他寫死 Carbon 或 Argon 型號、或 effort 白名單（例如 GPT 是否允許 `xhigh`／`ultra`，Gemini 是否允許 `xhigh`）的地方，請全面搜尋 `src/` 後一併處理。
5. 設定接續：依 D158 產生新的 `budget_handoff` 接續段，並加入 `CONFIG_HANDOFF_AUTHORIZATIONS`（`PLAN D160`）。保留同一週的已用次數、三線各 200 的上限、計數起點與週界。`cycle_campaign.json`、`submit_mode.json` 的 pin 由 apply 腳本在鎖內寫入，不得在 live 工作樹直接修改。
6. 測試：更新受影響的既有測試與 fixtures（hash pin、golden），新增 `tests/test_d160_neon_astra.py`，涵蓋：設定值、adapter argv（Gemini `--model`／`--effort`；GPT `model_reasoning_effort`）、Neon 標籤的 model check、agy_routing 主設定與 Opus 備援、quota 桶判斷、handoff 接續。在暫存複本中跑完整離線測試，全部通過。
7. PLAN.md：升為 v1.114，更新標頭摘要，新增 §15 D160 與 §16 變更紀錄，並同步正文中提到現行 Gemini／GPT 模型的地方。HANDOFF 由主持人更新。
8. 產出放在 `data/operations/d160-neon-astra-20261201/`：candidate 檔案、`original_sha.json`、prepare.py、apply.py（範本 D158：驗證原檔 hash、備份、持 7 把鎖、確認沒有進行中的嘗試、寫入並登記 campaign）、`offline-final.log`、`model_change_decision.json`、驗證指令說明。

## 實機驗證（主持人執行，不在 codex 沙箱內）

依 D158，用 `src/acceptance.py run --production --tier 1／2` 分別對 Gemini 與 GPT 做驗收，記錄寫入 `data/acceptance.jsonl`（run_id 前綴 `d160_`）。驗收題只能使用 bot testing area 等非比賽題。四組（Gemini T1／T2、GPT T1／T2）的 `line_pass` 都為真，才可套用。GPT 請在報告中寫出實際可執行的指令。

## 已知觀察（2026-11-30 人類賽開發模式呼叫）

- Neon xhigh 單次耗時 9～23 分鐘，搜尋 32～41 次，仍在 1800 秒逾時之內。Gemini 週額度觀測由 74.0% 降到 70.9%（三次呼叫；這是共用讀數，不能精確歸因）。套用後需監看第 2 層是否接近逾時，以及週額度消耗。
- GPT `gpt-6.2-astra` ultra 單次約 1.5～3 分鐘。

## 限制

- 不 commit、不在 live 工作樹修改 `config/`、不觸發正式預測或送出、不購買或啟用 credits。
- 不讀取開放中或即將開放題目的預測輸出。
- Metaculus token 不傳給任何模型 CLI。
- 開發在暫存複本中進行；codex 沙箱為 workspace-write，不連網。
