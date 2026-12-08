VERDICT: REQUEST CHANGES

## 一、四項修正的逐項確認

| r2 項目 | 結果 | 確認內容 |
|---|---|---|
| 1．發布前核對結算帳冊 | 部分修正 | `main()` 在計算前及 Markdown 產生後比對檔案大小與 `mtime_ns`。兩次核對之間若有追加，會以 `SystemExit` 結束，stdout 為空，也不建立報告。末次核對後仍有可重現的發布競態。 |
| 2．結算事件缺少有效時間 | 已修正 | 同題只要有一筆 `resolution_event` 的 `observed_at_utc` 缺失或無法解析，就會從可揭露題號中移除。即使另有有效的已結算事件，該題也只計入排除數。[src/agg_backtest.py:54](src/agg_backtest.py#L54) |
| 5．無法分段題目的處理 | 已修正 | 分段欄位含獨立的 `unknown`，或題號出現在 `overall.unsegmentable_question_ids` 時，會保留計數與逐題明細，排除於分段指標及結論門檻之外。測試資料已補齊版本欄位，並涵蓋 30 題全數無法分段及已知、未知並存的情境。[src/agg_backtest.py:238](src/agg_backtest.py#L238) |
| 6．汙染題數獨立計數 | 已修正 | 通過最新結算與二元題篩選後，回測依 scorer 的 `final_aggregate` 汙染錯誤獨立計數。重複 ID 與汙染並存時，主排除原因為 `duplicate_record_id`，汙染題數仍為 1。[src/agg_backtest.py:232](src/agg_backtest.py#L232) |

## 二、阻斷項

**第 1 項仍可能發布已重開題目的預測。** 末次核對在 `src/agg_backtest.py:325`，報告寫入與 stdout 輸出分別在第 331、332 行。結算寫入端可在這段期間正常追加重開事件。[src/agg_backtest.py:325](src/agg_backtest.py#L325) · [src/resolve.py:654](src/resolve.py#L654)

以一題原已結算的合成二元題重現。在末次核對通過後，分別於 JSON 序列化開始時及 `--report` 的寫入函式入口，追加一筆時間戳有效的重開事件。兩次 `main()` 均回傳 0，stdout 均含該題題號與 R0 機率。第二次在寫檔前擷取的 Markdown 也含該題的單題 log score。

建議讓末次核對、報告寫入與 stdout 輸出完成（含 flush）共用與結算寫入端相容的鎖，並將上述發布時點納入回歸測試。

## 三、非阻斷建議

無。

## 四、測試結果

指定的三個測試檔共 **117 passed in 0.83s**。現有並行測試涵蓋末次核對前的追加。上述兩個核對後的情境另以純記憶體合成帳冊重現。[tests/test_agg_backtest.py:485](tests/test_agg_backtest.py#L485)