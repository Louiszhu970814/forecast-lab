# Forecast-Lab 根目錄搬移交接紀錄（2026-12-08）

- **紀錄時間**：2026-12-08 12:22 CST（停機前快照）
- **搬移路徑**：`/Users/ucchengg/forecast-lab` → `/Users/ucchengg/projects/forecast-lab`

## 1. 停機前運作狀態

- **LaunchAgent 1 — `org.forecast-lab.telegram`**
  - 狀態：運行中（PID `84294`，自 2026-11-09 啟動，`RunAtLoad=true`、`KeepAlive=true`）
  - 持鎖：`data/telegram.lock`、`data/team_chat/ledger.lock`
  - 佇列狀態：`0` pending questions、`0` open decisions、`0` undelivered outbox；最後心跳 `2026-12-08T04:17:49Z`
  - **高 CPU 異常診斷備忘**：停機前觀察到 PID `84294` 持續佔用約 87–95% CPU。根因為 `data/team_chat/events.jsonl` 已累積 91,467 行（13.87 MB，其中 91,178 行＝99.68% 為每 30 秒寫入之 `service_health` 心跳），而 `TeamWorker.step()` 與 `Service.poll_loop()` 合計每秒呼叫 `read_complete()` 全檔重讀約 4.6 次（~65 MB/s）。本次搬移未改動任何程式碼與帳冊，留待後續專門任務處理。
- **LaunchAgent 2 — `org.forecast-lab.cycle`**
  - 狀態：排程運行中（`StartInterval=60`，累計 29,027 次），12:20 CST 啟動之 `cycle_1796703626879_60bebfbf` 正執行 `submit.py` 收尾。
  - Live Campaign：`auto_20261208T0400Z`（`continuous_v11`，`2026-12-08T04:00Z` → `2026-12-15T04:00Z`），`submit_mode="live"`，`approved_bot_id=311763`，無 `STOP_SUBMIT`。
  - 任務狀態：最近 5 輪皆 `status="complete"`, `errors=[]`, `submit.status="ok"`；`0` unclosed forecast attempts、`0` unclosed acceptance／advisory calls、`0` queued questions。
  - 備註：已關題 47077 的 `unknown` submission intent 導致每次 tick 執行約 2.5 分鐘完整 cycle（同 `docs/tasks/HANDOFF.md` 現況）。
- **Git 工作樹**
  - `main...origin/main`（`ca04b93`），完整保留 D153–D161 之 37 個修改檔與 24 個未追蹤檔；未更動任何雜湊鎖定檔（`config/*.json`、`AGENTS.md`、`src/adapters/*` 等）。

## 2. 停機 → 搬移 → 重啟步驟

1. `launchctl bootout gui/$(id -u)/org.forecast-lab.cycle`，等待進行中之 `cycle.py --worker` 自然完成並確認無殘留程序。
2. 於舊路徑執行 `.venv/bin/python src/telegram_bot.py uninstall` 停止並移除 `org.forecast-lab.telegram.plist`，另移除舊 `org.forecast-lab.cycle.plist`。
3. 原子搬移：`mv /Users/ucchengg/forecast-lab /Users/ucchengg/projects/forecast-lab`。
4. 於新路徑重建 `.venv`（`uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python pytest`）。
5. 執行離線驗證（`tests/run_offline.py`、`project_control.py status`、`telegram_bot.py check`、`launchd/bin/{agy,claude} --version`）。
6. 重新安裝兩個 LaunchAgent 指向 `/Users/ucchengg/projects/forecast-lab` 並驗證 `org.forecast-lab.telegram` 與 `org.forecast-lab.cycle` 正常運作。
