VERDICT: REQUEST CHANGES

## 一、阻斷項

以下均已用合成帳冊重現。指定測試全數通過，但有兩種情境會輸出已重開題目的預測，另有一條經分段名稱帶出未結算題目內容的路徑。

1. **重開事件在計算中途追加時，stdout 與報告仍會發布舊預測。** 題目在 T1 已結算，回測通過最新狀態檢查後、bootstrap 期間追加時間戳有效的 T2 重開事件。發布時，stdout 仍含該題題號與機率，單題 Markdown 仍列出可反推機率的 log score。建議在發布前取得與結算寫入端相容的唯讀鎖，核對結算帳冊自檢查後是否變動。若有變動就捨棄舊結果重算，最後一次核對應涵蓋報告寫入與 stdout 輸出。 [src/agg_backtest.py:197](src/agg_backtest.py#L197)、[src/agg_backtest.py:301](src/agg_backtest.py#L301)、[src/resolve.py:654](src/resolve.py#L654)

2. **重開事件明確撤銷舊結算，但缺少有效時間戳時，舊結算仍可授權輸出。** 在已結算事件後追加 `api_status=open`、`resolution_status=unresolved` 的事件，以 `supersedes_resolution_event_id` 指向舊事件，並將 `observed_at_utc` 設為 `null`。回測略過整筆撤銷事件，實測 stdout 含題號與機率。這項重現以異常帳冊為前提。建議對有明確撤銷證據、時序又無法判定的題目關閉輸出，只報排除計數。 [src/agg_backtest.py:53](src/agg_backtest.py#L53)

3. **未結算題的版本欄可經另一題的 `config_segment` 出現在 JSON 與 Markdown。** 一題已結算且只用第一層，另一題未結算且用了第二層，兩題共用基礎設定。將未結算題的第二層 `prompt_version` 設成含題號、標題與機率的哨兵字串後，即使只納入已結算題，兩種輸出仍出現完整字串。原因是 scorer 將同組唯一的第二層版本補入已結算題的分段名稱。**內容外洩已重現，前提是版本欄混入題目內容**；正常寫入器使用指定的提示詞版本。建議保留 scorer 的內部分組，對缺乏可披露來源或受信版本依據的名稱，輸出不含原文的分段代號。 [src/score.py:1633](src/score.py#L1633)、[src/agg_backtest.py:134](src/agg_backtest.py#L134)、[src/agg_backtest.py:276](src/agg_backtest.py#L276)

4. **「最終已計分」判定正確，但不足以證明 §2.1 要求的原始 intent。** 三個案例都得到最終分數且被回測納入：只有自含完整資料的成功 receipt、intent 缺少 `aggregate_id` 而由 receipt 補上、intent 的錯誤 payload 被 receipt 的正確值覆蓋。`score.py` 會對合併後的紀錄計分。建議保留 scoreboard 選定的送出紀錄，再核對該筆原始 intent 確實存在、連到同一整合，且其凍結 payload 可重算相符。三個案例都應補為負例。 [src/agg_backtest.py:90](src/agg_backtest.py#L90)、[src/score.py:941](src/score.py#L941)、[src/score.py:957](src/score.py#L957)、[D159 §2.1](docs/tasks/D159-AGG-BACKTEST.md#L20)

5. **缺乏版本來源的題目被合併計算，並可跨過 30 題結論門檻。** 30 題都成功計分，但都缺少 `run_config_version` 與第一層 `prompt_version`。`score.py` 的 `by_config_segment` 為空，回測卻建立 `unknown|agg_v1|unknown`，產生平均、信賴區間及 `preliminary_with_ci`。現有雙分段測試也只填了 `run_config_version`，把缺少提示詞版本的資料當成有效分段。建議保留無法分段題目的筆數與明細，只有 scorer 可歸段的資料才計算段內指標及結論。測試應分別涵蓋完整已知分段、30 題未知分段，以及已知與未知並存。 [src/agg_backtest.py:221](src/agg_backtest.py#L221)、[src/score.py:2469](src/score.py#L2469)、[tests/test_agg_backtest.py:399](tests/test_agg_backtest.py#L399)、[PLAN.md:311](PLAN.md#L311)

6. **重複 ID 與稽核汙染並存時，汙染排除題數少報。** 同一直接輸入 `attempt_id` 有兩列，且稽核明確標記該 ID。回測依 §8 將主原因列為 `duplicate_record_id`，scorer 也記錄一題 `tainted_submitted_aggregate`，但回測的 `tainted_input_excluded_count` 與 Markdown 都報 0。建議保留重複 ID 的主原因，另對通過最新結算與二元篩選的題目，依 scorer 的最終汙染錯誤獨立計數。 [src/agg_backtest.py:82](src/agg_backtest.py#L82)、[src/agg_backtest.py:233](src/agg_backtest.py#L233)、[src/agg_backtest.py:282](src/agg_backtest.py#L282)

## 二、非阻斷建議

- [tests/test_agg_backtest.py:229] 補一個可手算區間端點的小型 bootstrap 案例，例如兩題同屬一個題群時，題群區間應為空｜目前預期區間與受測程式使用相同 helper，能驗證接線，較難發現兩邊共有的計算錯誤｜non-blocking

## 三、r1 各採納項目的確認結果

| 項目 | 確認結果 |
|---|---|
| B1 重新開放 | **部分修正。** 執行前已存在、時間戳有效的重開事件可正確擋下，歷史 `--as-of`、逆序追加與同時刻後列優先均有測試。阻斷項 1、2 仍會輸出舊預測。既有哨兵測試與實際計分器失敗案例中，未發現例外訊息洩漏哨兵。 |
| B4 第二層來源鏈 | **已修正。** 缺少第二層父來源時，scorer 與回測均排除。回測正確檢查 `scores.final_aggregate` 有值且 `scoring_errors` 無 `final_aggregate` 錯誤，其他比較序列缺分不影響這項判定。 |
| B5 重複 ID | **已修正。** 送出整合及直接輸入均按整份帳冊檢查唯一性，跨題、跨截止時間的重複列會排除。與汙染並存時的附帶計數見阻斷項 6。 |
| B6 receipt 與汙染順序 | **r1 原案例已修正。** 錯誤 receipt payload 會排除，同時有汙染旗標時優先報汙染。相反方向的 payload 覆寫仍可掩蓋錯誤 intent，見阻斷項 4。 |
| B7 分段 | **部分修正。** 另用版本完整的兩段各 15 題驗證，兩段均為 `descriptive_only`，合計僅標 `pooled_descriptive_only`，沒有跨段平均。缺乏版本來源時仍會合併，見阻斷項 5。 |
| B8 浮點門檻 | **已修正。** 機率差與 R0 核對分別使用 `0.005 + 1e-12`、`1e-9 + 1e-12`。測試涵蓋低於、等於原門檻、容差內及超過容差。 |

§2.2 四條公式及 §2.3 的自然對數分數、Brier、成對差與 `100Δ` 換算均未發現偏離。保底測試確實呼叫 `aggregate.apply_fallback`，並核對受汙染的保底預測依 scorer 結果排除。

## 四、實際執行的測試與結果

```sh
PYTHONDONTWRITEBYTECODE=1 /Users/ucchengg/forecast-lab/.venv/bin/python -m pytest tests/test_agg_backtest.py tests/test_score.py tests/test_aggregate.py -q -p no:cacheprovider
```

**112 passed in 0.90s。** 另以純記憶體合成帳冊執行實際 `evaluate_scoreboard`、回測及 CLI 輸出路徑，重現上述問題；並行案例以固定時點模擬追加，Markdown 於寫檔前擷取。未修改專案檔案，未讀取正式 `data/` 或 `reports/`。正式八題及既有報告是否受影響，無法從本次審查判定。