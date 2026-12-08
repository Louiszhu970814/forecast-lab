# D159：二元題整合規則離線回測（`agg_backtest_v1`）

- 狀態：已結案（2026-11-19）。規格登記、實作、GPT r1～r5 審查與首次執行皆於同日完成（見 §6～§10）；尚未提交
- 依據：Louis 於 2026-11-19 審閱外部「預測 Bot 模型配置筆記」的 Claude／GPT 雙審結論後指示「好，安排第 1 項離線回測」。
- 性質：唯讀分析工具。不改變任何預測行為（`agg_v1`、prompt、模型、門檻、設定皆不變），不呼叫任何模型，不連網。
- 執行者：GPT（Codex，開發模式，專案副本）實作；Claude 審查、合併與首次正式執行。

## 1. 目的

用**已結算**題目在作答當時凍結的各線答案，離線重算數種二元整合規則，與實際送出的 `agg_v1` 做同題成對比較。只篩選候選，不據此直接換規則；採用任何新規則須另行升版為 `agg_v2`，並寫入 PLAN §4.2、§15、§16。

## 2. 事先登記（在看到任何結果之前凍結）

以下定義於 2026-11-19 登記，執行回測後不得修改；若要新增或修改候選，須另開版本（`agg_backtest_v2`）並重新登記。

### 2.1 範圍

- 只含二元題（`question_type == "binary"`）。多選題逐項中位數不保證總和為 1，數值題與離散題已有 CDF 整合規則，均不在本次範圍。
- 樣本：最新一筆 `resolution_event` 為 `resolution_status == "resolved"` 且結果為 Yes 或 No 的題目；annulled、ambiguous 或其他狀態排除。
- 每題只用**實際送出**的那一筆預測所連結的最終整合（與 `score.py` 的 `submitted_prediction_record` 口徑一致：以送出 intent 的 `aggregate_id` 連結、payload 須可重算相符），以及該整合的輸入嘗試（`input_attempt_ids`／`inputs`）。不另挑其他嘗試，不補入整合當時未納入的答案。

### 2.2 候選規則

設 \(p_1,\dots,p_n\) 為該整合各輸入線的原始機率（0.001～0.999），\(\operatorname{clip}(x)=\min(\max(x,0.02),0.98)\)。

| 代號 | 名稱 | 公式 |
|---|---|---|
| R0 | `agg_v1`（現行） | \(\operatorname{clip}(\sigma(\tfrac1n\sum \operatorname{logit} p_i))\) |
| R1 | 逐線截斷後 log-odds 平均 | \(\operatorname{clip}(\sigma(\tfrac1n\sum \operatorname{logit}\operatorname{clip}(p_i)))\) |
| R2 | 三線中位數 | \(n=3\) 時 \(\operatorname{clip}(\operatorname{median}(p_i))\)；\(n<3\) 時等於 R0 |
| R3 | 算術平均（PLAN §4.2 既有候選） | \(\operatorname{clip}(\tfrac1n\sum p_i)\) |

基準算例（測試必須涵蓋）：三線 0.10、0.20、0.999 → R0 ≈ 0.7517、R1 ≈ 0.5257、R2 = 0.20、R3 ≈ 0.4330。

### 2.3 指標與結論紀律

- 每條規則：樣本數、平均 log score \(\ln p_y\)（自然對數）、平均 Brier。
- 成對比較（R1、R2、R3 各對 R0）：逐題差 \(\Delta = \ln p_y^{(R_k)} - \ln p_y^{(R_0)}\) 的平均，並換算為 spot peer score 差（\(100\Delta\)；同題其他參賽者的分數不受本隊規則影響，故 peer score 差恰為 \(100\Delta\)）。
- 信賴區間：沿用 `score.py` 的同步 bootstrap（1000 次、固定種子），報 95% 區間。
- 結論標籤沿用 `score.conclusion_discipline`：已結算二元題少於 30 題只做描述，不下優劣結論（PLAN §4.3）。
- 另列：規則間差異超過 0.005 的題數；依輸入線數（1／2／3）與整合階段（第 1 層、第 2 層、截止前保底）分組的樣本數與平均差。
- 本工具只回答「同一批輸入怎麼合比較好」。第 1 層整合值會影響市場差距升級判斷，改規則可能改變哪些題目進入第 2 層，故離線結果不等於整季效果（GPT 審查 C1）。

## 3. 實作要求

### 3.1 檔案

- 新增 `src/agg_backtest.py`（`VERSION = "agg_backtest_v1"`）與 `tests/test_agg_backtest.py`；必要時新增 `tests/fixtures/agg_backtest/` 合成資料。
- **不修改任何既有檔案**（包含 `src/aggregate.py`、`src/score.py`、`config/`、`prompts/`、受保護雜湊清單內的檔案）。可唯讀匯入 `score.py`、`aggregate.py` 的既有函式（例如 `logit`、`submitted_prediction_record`、`_extract_aggregate_input_ids`、受汙染嘗試判定、同步 bootstrap、`conclusion_discipline`、`write_report_exclusive`），以維持與計分口徑一致。

### 3.2 資料讀取

- 讀取 `data/` 下 `questions.jsonl`、`forecasts.jsonl`、`aggregates.jsonl`、`submissions.jsonl`、`resolutions.jsonl`、`audits.jsonl`、`audit_impacts.jsonl`、`subagents.jsonl`（不存在則視為空），只讀不寫。
- `--as-of` 與 `--analysis-at` 的截止語意與 `score.evaluate_scoreboard` 一致。
- 各線機率取整合當時實際使用的值（以整合紀錄或其輸入嘗試的已驗證輸出為準，由實作者依現有帳冊格式確定並在程式註解說明出處）。

### 3.3 健全性檢查（任一不符即排除該題並計入原因）

- 送出 payload 無法重算相符（沿用 `submitted_prediction_record` 的失敗原因）。
- 最終整合非 `agg_v1` 或無法取得完整輸入清單。
- 任一輸入嘗試缺失或沒有有效二元機率。
- 由輸入重算的 R0 與整合紀錄的機率差距大於 1e-9。
- 輸入嘗試事後被稽核標記為受汙染（與 `score.py` 判定一致）：主分析排除，另報排除題數。

### 3.4 硬性規則 2 防護（必須有測試）

- 只有通過 §2.1 結算篩選的題目，才可讀取其整合與各線機率並輸出。
- 未結算題目不得出現在任何輸出中：不輸出其題號、標題、機率或任何內容；排除原因只輸出彙總計數。
- 測試須放入一題未結算的合成題目，其各線機率與標題使用獨特哨兵值，並斷言 JSON 與 Markdown 輸出皆不含這些值與其題號。

### 3.5 輸出

- 預設將 JSON 摘要印到 stdout。
- `--report` 時另以 `score.write_report_exclusive` 新建 `reports/backtest/agg_backtest_<UTC時間>.md`（不得覆寫既有檔案）。
- 已納入題目可列逐題明細（題號、結果、輸入線數、階段、各規則機率與 log score）。
- CLI：`.venv/bin/python src/agg_backtest.py [--data-dir DIR] [--as-of ISO] [--analysis-at ISO] [--report] [--n-boot N]`。

### 3.6 測試（至少）

1. §2.2 基準算例四條規則數值（容差 1e-4）。
2. 一線、兩線時 R2 等於 R0。
3. R0 重算與整合紀錄不符時排除並計數。
4. payload 不符、輸入缺失、非 `agg_v1`、受汙染輸入各自的排除原因。
5. annulled／未結算排除；結算事件被後續事件取代時以最新一筆為準。
6. 硬性規則 2 哨兵測試（§3.4）。
7. bootstrap 結果在相同輸入下可重現；樣本少於 30 時標記為只描述。
8. `--report` 不覆寫既有檔案。

## 4. 開發環境限制（給實作者）

- 只在提供的專案副本內工作；副本不含 `data/`、`reports/`、`.env` 與 Git 紀錄。**不要嘗試讀取原專案的 `data/` 或 `reports/`**，帳冊格式請從 `src/`、`tests/` 與既有測試 fixture 推斷。
- 不連網、不執行 Git 寫入、不呼叫任何模型 CLI。
- 完成後執行：`/Users/ucchengg/forecast-lab/.venv/bin/python -m pytest tests/test_agg_backtest.py tests/test_score.py tests/test_aggregate.py -q`，並在最後回覆中附上結果、新增檔案清單，以及 §3.2 各線機率出處的說明。

## 5. 後續

- 正式執行由 Claude 在原專案進行：先跑完整離線回歸，再以真實帳冊執行一次，結果記入本檔與 HANDOFF。
- 2026-11-19 實際抓取結算後，本地已結算題目 14 題，其中二元題 8 題，首次結果僅供描述。之後每次手動執行 `resolve.py` 後可重跑。

## 6. 實作與審查紀錄（2026-11-19）

- GPT（`gpt-6.2-astra` high，Codex 開發模式，不含 `data/`、`reports/`、`.env` 與 Git 的專案副本，網路與搜尋關閉）新增 `src/agg_backtest.py` 與 `tests/test_agg_backtest.py`，未修改既有檔案；各線機率取自 `forecasts.jsonl` 的 `forecast_attempt.probability`（`aggregate.combine` 使用同一欄位）。未結算題目以 SQLite JSON 投影只讀路由欄位，整列不解碼。
- Claude 審查發現一項與 §3.3 不符：原實作只排除受汙染的輸入嘗試，未比照 `score.py:1137-1141` 排除整合本身或送出紀錄（intent／receipt）帶有排除旗標、或被事後稽核事件指向的題目。Claude 已補上 `tainted_submitted_aggregate` 判定與整合題號／快照核對，並新增 5 個測試案例。
- 驗證：相關測試 93 passed；副本完整離線回歸 3899 passed／0 failed。合併後檔案 SHA-256：`src/agg_backtest.py` `8ecead29ec06957da6bb7ef2dcc85bd7c96ae533e7bc16ff290c3463dd72c1c6`、`tests/test_agg_backtest.py` `24f31f718208616b8f5bf64a6ee6dcf73fa52393a279e163b0ea92a66a8949d8`。
- 交叉核對：`score.evaluate_scoreboard` 可計分的二元題與本工具納入的 8 題完全一致；8 題由輸入重算的 R0 皆與送出整合相符（誤差 ≤ 1e-9）。

## 7. 首次結果（UTC 2026-11-19T07:50Z，`descriptive_only`）

報告：`reports/backtest/agg_backtest_20261119T075022735245Z.md`（本機，不進版本控制）。

| 規則 | 平均 log score | 對 R0 的 spot peer score 差（每題平均，95% 題目 bootstrap 區間） | 機率差 > 0.005 題數 |
|---|---:|---:|---:|
| R0 | −0.3511 | — | — |
| R1 | −0.3511 | 0.00 | 0 |
| R2 | −0.3419 | +0.91（0.00～2.13） | 3 |
| R3 | −0.3542 | −0.32（−0.54～−0.10） | 2 |

- 樣本：8 題（第 1 層 6、第 2 層 2、保底 0；一線 1、兩線 4、三線 3），其中 7 題結算為 No。
- 解讀：未滿 30 題，依 §4.3 不做優劣結論。R1 在本樣本中沒有任何一線超出 [0.02, 0.98]，與 R0 完全相同，尚未受到檢驗。R2 的正差來自三線齊全的 3 題，且這批題目以 No 為主，偏低的值較有利，不足以說明中位數普遍較佳。R3 稍差，與「各線同向時算術平均向 0.5 收縮」的預期一致。
- 決定：`agg_v1` 維持不變。待已結算二元題累積到 30 題以上，或出現單線極端值的題目後，以同一工具重跑。

## 8. GPT 審查 r1 與修正規格 r2（2026-11-19）

GPT（`gpt-6.2-astra` ultra，新工作階段，副本唯讀審查）判定 REQUEST CHANGES，全文見 [`reviews/gpt-d159-r1.md`](../../reviews/gpt-d159-r1.md)。Claude 裁決如下：

| r1 項目 | 裁決 | 理由 |
|---|---|---|
| B1 歷史 `--as-of` 會輸出目前已重新開放題目 | 採納 | 牽涉硬性規則 2 與 PLAN §4.5「只呈現已關閉題目」 |
| B2 未結算題的稽核等帳冊列會在記憶體中完整解碼 | 不採納 | 規則 2 管的是輸出與人工檢視；`score.py` 本就完整讀取所有帳冊；輸出層哨兵測試保留並加強 |
| B3 SQLite 投影與 Python 解析差異（重複鍵、NaN） | 不採納（前提消失） | 帳冊寫入端不產生重複鍵或 NaN；r2 改用 `score.py` 選樣後移除 SQLite 投影 |
| B4 漏驗第 2 層上游來源鏈 | 採納 | 選樣須與 `score.py` 一致 |
| B5 重複識別碼可改寫凍結輸入 | 採納 | 同上 |
| B6 receipt payload 衝突、汙染判定順序 | 採納 | 同上 |
| B7 不同設定版本合併計算 | 採納 | PLAN §4.3「不同設定版本的紀錄分段分析，不合併計算」 |
| B8 嚴格大於門檻的浮點誤判 | 採納 | 數值正確性 |

修正規格 r2（不改 §2.2 公式與 §2.3 指標定義；工具版本仍為 `agg_backtest_v1`，因尚未提交）：

1. **選樣改由 `score.evaluate_scoreboard` 決定**：以相同的 `data_dir`、`as_of`、`analysis_at` 呼叫（`n_boot=1` 即可），只納入 `score.py` 已成功為最終送出預測計分的二元題（以 `score.py` 輸出欄位判定，例如 `scoring_errors` 無 `final_aggregate` 錯誤且最終分數存在；實作者確認確切欄位並在註解說明），並取用其 `submitted_aggregate_id`、`canonical_outcome`、`config_segment`、`event_cluster_id`。移除自建的 receipt／結算／汙染選樣邏輯與 SQLite JSON 投影。`score.py` 的排除原因以彙總計數併入輸出。
2. **重新開放閘門（B1）**：不論 `--as-of`，若該題在整份 `resolutions.jsonl` 中最新一筆結算事件（依 `observed_at_utc`、再依附加順序）不是 `resolved`，排除為 `not_resolved_in_latest_state`，且不輸出任何該題內容。
3. **唯一性（B5）**：送出整合的 `record_id` 或任一輸入 `attempt_id` 在其帳冊中出現超過一列時，排除為 `duplicate_record_id`。
4. **保留的健全性檢查**：整合為 `agg_v1`、題號與快照一致、輸入清單有效且至多 3 線、每線為有效二元機率、由輸入重算的 R0 與整合紀錄相符（容差見第 6 點）。
5. **分段（B7）**：§2.3 的所有指標與 `conclusion_discipline` 依 `config_segment` 分段計算。跨分段的合計只作描述（`pooled_descriptive_only`），不套用結論門檻。
6. **門檻（B8）**：比較加入 1e-12 的浮點容差：機率差視為「> 0.005」須大於 0.005 + 1e-12；R0 不符須大於 1e-9 + 1e-12。
7. **測試**：
   - 重新開放題目在歷史 `--as-of` 下不得出現在輸出；
   - 哨兵測試改為驗證 stdout、Markdown 與例外訊息皆不含未結算題目的題號、標題與機率；
   - 重複 ID、第 2 層來源缺漏、receipt payload 衝突各一例，且結果與 `score.py` 一致；
   - 兩個分段時分段結果與合計標記正確；
   - 門檻等號與略高、略低各一例；
   - 以 `aggregate.apply_fallback` 建立保底案例。

## 9. r2 實作、GPT 複審 r2 與 r3 修正（2026-11-19）

- r2 由 GPT（`gpt-6.2-astra` high）在副本實作：選樣改用 `score.evaluate_scoreboard`（判定為 `scores.final_aggregate` 非空且 `scoring_errors` 無 `final_aggregate`），移除 SQLite 投影；Claude 審查並確認正式帳冊 786 筆整合、754 筆作答皆無重複 ID，唯一性排除不會誤殺正常題目。完整回歸 3918 passed。
- GPT 複審 r2（[`reviews/gpt-d159-r2.md`](../../reviews/gpt-d159-r2.md)）：REQUEST CHANGES。確認 B4、B5、B8 已修正。Claude 裁決如下：

| r2 項目 | 裁決 | 理由 |
|---|---|---|
| 1 計算期間追加重開事件 | 採納 | `main()` 計算前後比對 `resolutions.jsonl` 大小與 mtime，變動即中止，不寫報告、不印 stdout |
| 2 缺時間戳的撤銷事件 | 採納 | 同題有任何無法排序的結算事件即不揭露（fail closed） |
| 3 版本欄混入題目內容 | 不採納 | 版本欄由程式寫入固定字串，前提為異常帳冊 |
| 4 未驗證原始 intent | 不採納 | §8 已裁定以 `score.py` 合併 intent／receipt 的送出紀錄為準，即官方計分口徑 |
| 5 缺版本來源仍計算並可達結論門檻 | 採納 | 比照 `score.py`：分段含 `unknown` 或列於 `overall.unsegmentable_question_ids` 者只計數，不算指標與結論 |
| 6 汙染題數少報 | 採納 | 依 scorer 的 `final_aggregate` 錯誤獨立計數 |

- r3 修正由 Claude 實作（含 5 個新測試，fixture 補上 `run_config_version`／`prompt_version`）：相關 117 passed，完整回歸 3923 passed；真實帳冊仍為同 8 題、逐題機率與 r1 相同，0 題無法分段、0 題汙染。
- 合併後 SHA-256：`src/agg_backtest.py` `55e4467afecb754236f53900243e12bfed04a4d284b35a08b8e69ddeede6b93e`、`tests/test_agg_backtest.py` `8a32aafde1a9b77ba75f8b1cbad9fe0b7628af2360b507b097a9ad0aed129995`。報告：`reports/backtest/agg_backtest_20261119T120938926705Z.md`（`run_config_v2` 1 題、`run_config_v3` 7 題，皆 `descriptive_only`；合計僅標 `pooled_descriptive_only`）。
- GPT r3～r5 聚焦複審結果見 §10。

## 10. GPT r3～r5 聚焦複審與發布防護（2026-11-19）

| 輪次 | 判定 | 內容與處理 |
|---|---|---|
| r3（[`reviews/gpt-d159-r3.md`](../../reviews/gpt-d159-r3.md)） | REQUEST CHANGES | 確認 r2 第 2、5、6 項已修正；唯一阻斷為末次核對與報告／stdout 之間的發布競態。Claude 改為 CLI 全程持有 `resolve.py` 的 `data/resolve.lock`（`resolve.py` 為結算帳冊唯一寫入端，取不到鎖即延後；回測取不到鎖即拒絕執行），指紋比對保留為縱深防護 |
| r4（[`reviews/gpt-d159-r4.md`](../../reviews/gpt-d159-r4.md)） | REQUEST CHANGES | 確認資料夾存在時競態已消除、無死結或鎖未釋放。另兩項：資料夾在檢查後才出現時無鎖讀取；stdout 緩衝在解鎖後才送出。Claude 修正：發布前若資料夾於執行中出現即中止；改以 `os.write` 在持鎖期間直接寫出 stdout |
| r5（[`reviews/gpt-d159-r5.md`](../../reviews/gpt-d159-r5.md)） | REQUEST CHANGES | 確認 stdout 修正有效。剩餘情境需外部程序在讀取期間移入又移走整個資料夾。Claude 依 GPT 建議修正：起始時資料夾不存在就改以空的私有暫存資料夾計算，完全不讀取該路徑 |

- r5 修正後：相關 200 passed（含 `tests/test_resolve.py`），完整回歸 3928 passed；真實帳冊仍為同 8 題。執行後 `data/resolve.lock` 無持有者。
- 合併後 SHA-256：`src/agg_backtest.py` `950fee18a0212067f37c6a0a2226e3636ef36de2fb24bbe1a21e8c7ca5bc7b5c`、`tests/test_agg_backtest.py` `a015dcc4a6f12111160011bfbc71061c05e97f734c5789c7c09f79cc66426e3d`。最新報告：`reports/backtest/agg_backtest_20261119T122426130048Z.md`。
- 結案（2026-11-19）：r5 剩餘項目已依審查者建議修正。Louis 選擇不再跑 r6，直接結案，理由為工具手動、唯讀、不影響預測，剩餘情境須外部程序配合特定時點才會發生。結案時未取得 GPT 正式 PASS，此處如實記錄。
