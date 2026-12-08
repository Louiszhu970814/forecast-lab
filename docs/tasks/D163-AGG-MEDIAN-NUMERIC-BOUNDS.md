# D163：二元題改用三線中位數（agg_v2）與數值題開放邊界說明（forecast_numeric_v2）

- 決策日期：2026-12-08（Louis 指示「A1 BC 都做」）
- 規格撰寫與審查：Claude（主持人）；實作：GPT（`gpt-6.2-sol`，ultra，暫存複本，workspace-write，不連網）
- 預測行為：**會改變**（二元整合規則、數值題 prompt），須升版、事先登記並寫入 PLAN §15、§16

## 1. 背景與證據

- 2026-12-08 補入結算後，可計分已結算 117 題，其中 115 題有官方 spot peer score，合計 +1131。
- D159 事先登記的回測（`src/agg_backtest.py`，二元 33 題，完全相同的送出輸入）：R2（三線中位數）
  對 R0（`agg_v1`）在 v5 段 22 題平均 +1.83 spot peer／題，cluster 95% 區間 [+0.1, +3.6]；v3 段 9 題 +0.83，
  區間跨 0；R3（算術平均）各段皆較差。報告：`reports/backtest/agg_backtest_20261208T152951847445Z.md`。
  方向與 2026-11-30 GPT、Gemini 的成績檢討一致（`data/operations/perf-review-20261130/`）。各段仍少於 30 題，
  依 §4.3 屬描述性證據；Louis 決定直接採用（A1），並以影子紀錄持續成對評估。
- 數值題：`prompts/forecast_numeric_v1.md` 只寫「Keep closed-bound values strictly inside the bounds」，
  沒有說明開放邊界時分位數可以、也應該在合理時放到界外。11/30 檢討發現各線理解不一致：
  GPT 30／64 次嘗試把尾端放到開放邊界外，Claude 6／63，Gemini 5／50。單題最大失分是數值題（46869，−141.5）。

## 2. A1：`agg_v2`（只改二元題）

1. 二元最終機率改用 D159 的 R2，定義與 `src/agg_backtest.py::rule_probabilities` 完全相同：
   有效輸入恰為 3 線時取 `clip(median(p_i))`（clip 沿用 `[0.02, 0.98]`）；少於 3 線時等於現行 `agg_v1`
   （log-odds 平均後 clip）。實作須共用同一函式或以測試證明與回測函式逐值相同，並涵蓋 D159 的基準算例
   （0.10、0.20、0.999 → R2 = 0.20）。
2. 適用於管線產生或送出的**所有二元整合**：第 1 層整合、最終整合、截止前保底（`salvaged_inputs`）等。
   多選（`geometric_mean`）與數值／離散（`agg_numeric_v1`）完全不變。
3. **升級判斷不變**：若任何第 2 層升級、分歧或旗標條件讀取整合值，該條件必須維持與現行完全相同的計算
   （例如繼續用 `agg_v1` 值或各線機率），並在報告中列出你檢查過的每個位置。
4. 每筆新的二元整合紀錄要同時寫入影子值（例如 `shadow_aggregates: {"agg_v1": p}`），供日後成對評估；
   影子值不得送出，也不得影響留言內容。
5. 設定與版本：設定版本改為 `agg_v2`，權重必須全為 1.0（中位數不使用權重，驗證時拒絕非等權設定）。
   檔名與載入方式由你決定，以最少改動、歷史紀錄仍可讀為原則。`aggregate.py` 的設定嚴格比對、
   `score.py`／`agg_backtest.py` 的分段鍵、`comment.py` 的版本與文字（若留言有描述整合方式，要正確反映 agg_v2）
   都要一致。
6. 檢查所有版本白名單與 live 綁定（`escalate.py`、`budget_handoff.py`、`submit.py`、`comment.py`、`score.py`、
   `continuous.py`、`live_window.py` 等）。若 live 窗口或 campaign 以雜湊綁定了會被修改的設定檔，
   **不要**修改 `config/cycle_campaign.json`，而是在報告中寫清楚套用時需要哪些步驟（主持人依 D160 前例持鎖套用）。

## 3. B：數值題開放邊界說明

1. `forecast_numeric_v1` → `forecast_numeric_v2`（第 1 層）。若 `reconcile_numeric_v1`（第 2 層）或
   `repair_numeric_v1` 也有同樣缺漏，一併升為 v2。
2. 用 prompt 現有的邊界欄位名稱，明確說明：
   - 閉邊界：所有分位數都必須在界內（維持現行規則）。
   - 開放邊界：題目允許結果落在顯示範圍之外；若結果有合理機率超出開放邊界，對應尾端的分位數應該放到界外，
     不要為了留在顯示範圍內而壓縮尾端；若沒有理由，也不要刻意放到界外。
   其他內容不變；不要加入與本項無關的研究指引。
3. 確認 `src/numeric.py` 把分位數轉成 CDF 時，開放邊界外的分位數會被正確計入界外機率，沒有被默默截斷。
   新增測試；若轉換本身有截斷問題，**先在報告中說明，不要自行修改** `agg_numeric_v1`。
4. 這項改動不影響 §7.6 驗收指紋（只含 adapters、`flab/runner.py`、`flab/netguard.py`），請在報告中確認。

## 4. 事先登記（寫入本檔第 6 節與 PLAN §4.2／§4.3）

- **A1 主要指標**：新設定下已結算二元題的成對差（送出的 `agg_v2` − 影子 `agg_v1`）之 log score 與
  spot peer 代理值（100Δ），按題與事件群做 bootstrap。少於 30 題只描述；30～100 題附區間作初步觀察；
  滿 100 題才做採用判斷。**回退觸發**：滿 30 題後，若成對差的 cluster 95% 區間整段小於 0，主持人向 Louis 提出回退。
- **B 主要指標**：`forecast_numeric_v2` 段與 `forecast_numeric_v1` 段的數值／離散題 log score、CRPS，
  以及結果落在開放邊界外時的尾端機率捕捉情形；不同段落不合併，少於 30 題只描述。

## 5. 驗證與交付

- `tests/run_offline.py` 完整離線測試全數通過；新增 A1、B 的單元測試。`python -m compileall -q src` 無錯誤。
- PLAN 升至 v1.117：§4.2 寫入 agg_v2 與數值 prompt v2，§4.3 寫入第 4 節的事先登記，§15 新增 D163，§16 新增 v1.117。
- 在暫存複本根目錄寫 `D163_REPORT.md`：修改清單、檢查過的升級判斷位置、版本白名單與 live 綁定的檢查結果、
  套用步驟需求、測試數字、疑點。

## 6. 不得修改

`config/cycle_campaign.json`、`config/quota_policy.json`、`config/submit_mode.json`、`config/players_enabled.json`、
`src/adapters/`、`src/flab/runner.py`、`src/flab/netguard.py`、`data/`、`.env`、`launchd/`。
`config/run_config_v2.json` 原則上不改；若確實必須改，先在報告中說明理由，不要自行修改。

### 6.1 D163 事先登記（§4；套用前 2026-12-08，台北）

本小節僅登記事先選定的評估口徑，不改變本節的唯讀限制。

- A1 主要指標：只納入新設定下已結算二元題，依實際送出的 `agg_v2` 與同一筆整合的 `shadow_aggregates.agg_v1` 作成對差，比較 log score 與 spot peer 代理值（100Δ，非官方分數）；按題與共同事件群做同步 bootstrap。少於 30 題只描述；30～100 題附 95% 區間作初步觀察；滿 100 題才做採用判斷。
- A1 回退觸發：滿 30 題後，成對差的 cluster 95% 區間整段小於 0 時，主持人向 Louis 提出回退。
- B 主要指標：`forecast_numeric_v2` 段與 `forecast_numeric_v1` 段的數值／離散題 log score、CRPS（離散題依 PLAN §4.1 使用對應 RPS），以及結果落在開放邊界外時的尾端機率捕捉情形；不同段落分別呈現，不合併，少於 30 題只描述。

## 7. 套用（Claude）

Claude 審查完整 diff 後，依報告所列需求持鎖套用（D160 前例：7 把鎖、確認無在途工作、必要時登記接續段），
並確認套用後第一輪 cycle 正常、新整合紀錄帶有影子值。
