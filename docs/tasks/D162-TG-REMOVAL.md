# D162：移除 Telegram 工作對話功能，並修正搬移後的 autoload 舊路徑誤判

- 決策日期：2026-12-08（Louis 指示）
- 規格撰寫：Claude（主持人）；實作：GPT（暫存複本，workspace-write，不連網）；審查：Claude
- 預測行為：不變（不改 prompt、模型參數、篩題條件、`config/`）

## 1. 背景

1. Louis 於 2026-12-08 表示 TG 功能沒有用處，要求完全移除。TG 由 D91 建立，D148 已縮減為只能查詢狀態。
   Louis 也決定不保留本機的 `project_control.py status`，TG 發布、決策板、手機開發續作、`cycle_monitor` 一併移除。
2. 專案於 2026-12-08 從 `/Users/ucchengg/forecast-lab` 搬到 `/Users/ucchengg/projects/forecast-lab`。
   搬移後，TG 常駐程式持續佔用約 100% CPU（原因見 `docs/tasks/MIGRATION_HANDOFF_2026-12-08.md`）。
3. 搬移後，每輪前檢都出現 `autoload_unclosed: global markers may remain; maintenance recovery required` 警告。
   原因是 `src/autoload.py` 的 `unclosed()` 用 `Path(row["manifest"]) != expected` 做完全比對，而
   `data/acceptance.jsonl` 存的是舊根目錄的絕對路徑（`autoload_1793711226166_c2e156fc`），所以已正常結案的
   run 被誤判成未結案。D149 之後這只是警告，不會停線；但 `forecast._preflight_checks` 遇到它會提早 return，
   跳過後面的練習用量、驗收、基準與 GPT 模型目錄檢查。

## 2. 已在 live 完成（Claude，2026-12-08 UTC 約 13:05）

- 用 `src/telegram_bot.py uninstall` 停止並移除 `org.forecast-lab.telegram` LaunchAgent。
- 從 `.env` 刪除 `TELEGRAM_BOT_TOKEN`、`TELEGRAM_USER_ID`、`TELEGRAM_CHAT_ID` 三行（未讀出內容）。
- 歷史資料保留，不刪也不改：`data/team_chat/`、`data/telegram_events.jsonl`、`data/telegram.lock`。

## 3. 實作範圍（在暫存複本內進行）

### A. 刪除

- `src/telegram_bot.py`、`src/project_control.py`、`src/cycle_monitor.py`
- `src/flab/team_chat.py`、`src/flab/team_runner.py`、`src/flab/dev_runner.py`、`src/flab/dev_tasks.py`
- `src/flab/ops_report.py`：只供上列模組使用時刪除；若有其他預測相關程式使用，保留並在報告中說明。
- `launchd/org.forecast-lab.telegram.plist`、`docs/telegram.md`
- 專門測試上列模組的測試檔（例如 `tests/test_telegram_bot.py`、`tests/test_team_chat.py`、
  `tests/test_dev_runner.py`、`tests/test_dev_tasks.py`、`tests/test_cycle_monitor.py`，以及其他只測這些模組的檔案）。

### B. 調整

- `tests/test_cycle.py::test_launchd_templates`：launchd 範本只剩 `cycle`。
- `tests/test_d121_fail_soft.py`：只移除依賴 `flab.team_runner` 的案例，其他案例保留。
- `README.md`、`launchd/README.md`：移除 TG 安裝、操作說明。
- `AGENTS.md`：刪除「手機工作對話（D91／D148）」整節，以及其他把 TG 當成現行功能的文字。
  `AGENTS.md` 受測試雜湊保護：同步更新 `tests/fixtures/d121_protected_hashes.json`，若
  `tests/fixtures/m5_legacy_golden.json` 也鎖定它，一併更新。不改其他受保護檔案。
- 全域 grep：`src/`、`tests/`、`launchd/` 不得再 import 或呼叫已刪模組。若預測、送出或結算程式碼
  （cycle、scheduler、submit、post_close_audit 等）用到 TG 或決策板，**不要自行刪除該行為**，先在報告中列出。

### C. autoload 舊路徑修正（`src/autoload.py::unclosed`）

- 改成與專案位置無關的比對：存下的 manifest 路徑必須是絕對路徑，且最後 4 段等於
  `expected` 的最後 4 段（`data/autoload_backups/<run_id>/manifest.jsonl`）。實際讀取仍然只讀 `expected`。
  其他條件（symlink 檢查、`closed` 事件、`restore_ok`、`run_id`）不變。
- 新增測試：
  1. 存的路徑在另一個專案根目錄下、末 4 段相同 → 判定為已結案；
  2. 末段 run_id 不同 → 仍判定為未結案；
  3. 存的是相對路徑 → 仍判定為未結案。
- 不修改 `recover_placement` 等回復流程（只在 run 真的未結案時才用到）。

### D. PLAN.md（文件版本 v1.115 → v1.116）

- 檔頭版本行開頭加上 D162 摘要。
- 正文中把 TG、`project_control.py`、決策板、手機開發續作、`cycle_monitor` 寫成**現行功能**的段落，
  改成一句「已於 D162 移除」的簡短說明，或直接刪除；§5.2 目錄配置移除已刪檔案。
- §15 決策紀錄的歷史列（D91、D110、D148 等）**不改寫**；新增 D162 一列。
- §16 變更紀錄新增 v1.116：列出刪除的模組、autoload 修正、預測行為不變、測試數字。
- §14 審查紀錄不動。

### E. 不得修改

`config/` 全部、`src/adapters/`、`src/flab/runner.py`、`src/flab/netguard.py`、`prompts/`、`launchd/run.sh`、
`data/`、`.env`，以及除了 `autoload.py` 以外所有預測、送出、結算路徑的行為。

## 4. 驗證

- `python tests/run_offline.py` 完整離線測試全數通過，記錄 passed／skipped 數量。
- `python -m compileall -q src` 無錯誤。
- 在暫存複本根目錄寫 `D162_REPORT.md`：刪除與修改清單、測試數字、遇到的疑點。

## 5. 套用（Claude）

- Claude 審查暫存複本與 live 的完整 diff 後，再把檔案複製到 live。被刪除的模組不在 cycle 的 import 路徑上；
  `autoload.py` 會在下一輪 cycle 生效，以原子取代寫入。
- 套用後確認：下一輪 cycle 為 complete、`errors` 為空，前檢不再出現 `autoload_unclosed`。
- Louis 決定 D153～D162 一起提交為一個 commit。
