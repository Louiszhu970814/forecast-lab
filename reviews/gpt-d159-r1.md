VERDICT: REQUEST CHANGES

## 一、阻斷項（Blockers）

以下是合成帳冊已重現或可由程式分支直接確認的問題。正式帳冊不在審查範圍內，無法判定首次報告的 8 題是否受影響。

1. **歷史 `--as-of` 會揭露目前已重新開放題目的機率。** 合成題在 T1 結算，T2 追加 `api_status="open"`、`resolution_status="unresolved"`。在 T2 之後以 `--as-of T1` 執行，JSON 仍列出題號與四條規則的機率。歷史結算選取符合 `score.py`，但呈現結果時違反 PLAN §3.6、§4.5。建議在解碼預測前，先以本地最新狀態擋下已重新開放的題目，再對可揭露的題目套用歷史計分截止。 [src/agg_backtest.py:79](<src/agg_backtest.py:79>)、[PLAN.md:338](<PLAN.md:338>)

2. **正常格式的未結算題稽核列會被完整解碼。** 放入一題可入樣的合成題，再為另一題未結算題加入含正文哨兵的 `keyword_hits[*].context`。`read_complete` 會在篩選前把整筆稽核列交給 `json.loads(str)`。這個欄位確實由 `src/audit.py:203` 從模型輸出擷取。`resolutions`、`audit_impacts`、`subagents` 同樣整列讀取。現有哨兵只攔 `bytes`，因此測試仍通過。建議只投影結算與汙染傳播需要的欄位，並讓測試同時監測 `str`、`bytes`。此例確認正文進入 Python，正常 JSON、Markdown 及原始 stderr 均未觀察到該正文。 [src/agg_backtest.py:76](<src/agg_backtest.py:76>)、[src/agg_backtest.py:184](<src/agg_backtest.py:184>)、[tests/test_agg_backtest.py:242](<tests/test_agg_backtest.py:242>)

3. **SQLite 與 Python 對同一列的解讀不同，可繞過結算與時間檢查。** 快照若先寫已結算題的 `question_id`，再寫未結算題的同名鍵，SQLite 投影取第一個，Python 完整解碼取最後一個。實測未結算標題已被解碼，後續排除來不及阻止讀取。另在本次 SQLite 3.53.1 環境，合法 `finished_at_utc` 搭配 `started_at_utc: NaN`，投影將後者變成 `null`，回測納入該題，`score.py` 則拒絕該時間戳。專案 writer 禁止寫入 NaN，但異常帳冊可觸發。建議在完整解碼前拒絕重複路由鍵與非標準數值，讓投影與完整解析採用一致語意。 [src/agg_backtest.py:65](<src/agg_backtest.py:65>)、[src/agg_backtest.py:107](<src/agg_backtest.py:107>)

4. **回測漏驗直接輸入的上游來源。** 從正常第二層合成案例刪除該次嘗試的 `input_attempt_ids`，保留機率、最終整合與送出 payload。回測仍採計，`score.py` 以 `missing_tier2_parent_provenance` 拒絕最終整合。汙染傳播本身無法取代來源鏈驗證。建議用題號、快照、player、tier、驗證狀態及依賴 ID 的投影，對齊 `score.py` 的祖先、循環與同一 player 第一層來源衝突檢查。 [src/agg_backtest.py:223](<src/agg_backtest.py:223>)、[src/score.py:1174](<src/score.py:1174>)

5. **重複識別碼會改寫凍結輸入，R0 核對仍可能通過。** 實際送出兩線 `[0.001, 0.049]` 後，追加同一 `attempt_id`、機率改為 `0.002` 的紀錄。回測用後列覆蓋前列，兩組 R0 都截為 `0.02`，但 R3 從應有的 `0.025` 變成 `0.0255`。若重複 ID 的後列屬於別題，回測又可能因先篩題號而沿用舊列，與 `score.py` 的全域 ID 索引產生不同選樣。建議先用路由欄位檢查快照、整合及嘗試 ID 的唯一性，有衝突就排除受影響的來源鏈。 [src/agg_backtest.py:163](<src/agg_backtest.py:163>)、[src/agg_backtest.py:180](<src/agg_backtest.py:180>)

6. **送出證據與汙染排除有兩個可重現的口徑差異。**
   - **影響選樣。** 成功 receipt 若另含與 intent 衝突的 `forecast_payload`，回測只驗 intent，仍會納入；`score.py:957` 合併 winning receipt 後會報 `submitted_payload_mismatch`。建議通過結算閘門後再核對 winning receipt，兩份凍結證據矛盾時排除。一般稀疏 receipt 可繼續沿用 intent。
   - **影響計數。** 同一題若同時有 payload 不符及 `receipt.audit_flags=["leak_confirmed"]`，回測先返回 payload 錯誤，使 `tainted_input_excluded_count` 為 0。`score.py:1137` 先判汙染。兩者均排除該題。建議在確認輸入 ID 清單有效後，先一次檢查整合、送出及所有直接輸入的已知汙染，再進行 payload 與逐線驗證。 [src/agg_backtest.py:110](<src/agg_backtest.py:110>)、[src/agg_backtest.py:211](<src/agg_backtest.py:211>)

7. **不同設定版本會合併計算平均、信賴區間及結論門檻。** 例如兩個 `run_config` 各有 15 題，工具會輸出合併後的 30 題平均與 `preliminary_with_ci`；依 PLAN §4.3，兩段各自都只可描述。即使全是 `agg_v1`，prompt 或 `run_config` 仍可能不同。建議依凍結來源建立版本分段，段內計算 §2.3 的指標與門檻，來源不足者另列。 [src/agg_backtest.py:322](<src/agg_backtest.py:322>)、[PLAN.md:321](<PLAN.md:321>)

8. **兩個嚴格大於門檻都會把等號判錯。** `[0.001, 0.049]` 得 R0=`0.02`、R3=`0.025`，卻被計入機率差 `> 0.005`。`[0.300, 0.310, 0.335]` 也使任兩規則差的總計多一題。另一例是單線 `0.25`、凍結整合及 payload 均為 `0.250000001`，相差恰 `1e-9`，卻被排為 `r0_probability_mismatch`。建議統一門檻比較的數值精度，為兩個門檻各測等於、略低與略高。 [src/agg_backtest.py:248](<src/agg_backtest.py:248>)、[src/agg_backtest.py:289](<src/agg_backtest.py:289>)

## 二、非阻斷建議（Non-blocking）

- [tests/test_agg_backtest.py:128] 補測兩張成功 receipt 時間完全相同、只由後附加者勝出，以及稽核只指向 winning receipt 的 `record_id` 或 `submission_id`、只有 intent 帶旗標的案例｜目前實作涵蓋這些路徑，現有測試未逐一驗證｜non-blocking
- [tests/test_agg_backtest.py:193] 另用 `aggregate.apply_fallback` 建立保底案例，並以手算的小型題群核對 bootstrap｜現有保底案例直接加 `fallback_version`，只驗到分組標記；CI 預期值則由與受測程式相同的 helper 算出｜non-blocking
- [src/agg_backtest.py:125] 先驗證 receipt 的 `intent_id` 型別，再查字典｜即使是無關未結算題，`intent_id=[]` 也能讓整份回測因 `TypeError` 中止；`score.py:941` 已有字串檢查｜non-blocking
- [src/agg_backtest.py:61] 對同時追加中的多份帳冊使用一致的唯讀快照，或在偵測到變動時重讀｜單純追加不會改變已記錄的 intent 位移，缺尾端換行也會安全中止；目前跨檔掃描未固定同一個讀取邊界｜non-blocking
- [src/flab/jsonl.py:93] 共用 JSONL reader 應依實體換行切列，並補中文字串含 U+2028 的案例｜一般中文正常，但 writer 可合法寫入字串內的 U+2028，`str.splitlines()` 會把一筆拆成兩筆；這也影響回測使用 `read_complete` 的帳冊｜non-blocking

## 三、已確認無誤的項目

- §2.2 四條公式與登記算例相符。R0 和 `aggregate.combine` 使用相同的 `logit`、`fsum`、sigmoid 分支及截斷範圍。輸入取自實際連結嘗試的 `forecast_attempt.probability`。在 §3.3 容許誤差內，回測使用重算 R0，`score.py` 使用凍結 payload，兩者可有界內微差。
- Yes／No 的自然對數分數及 Brier 正確。固定同題、同一批其他參賽者時，兩個 spot peer score 的同儕基準相消，差值即為 \(100(\ln p_y^{(k)}-\ln p_y^{(0)})\)。
- 對正常稀疏 receipt，兩者都選截止前最新的 `forecast_ok`／`comment_ok`，同時刻取後附加者。結算事件也依 `observed_at_utc`、附加順序決勝。一般紀錄受 `as_of` 限制，事後稽核與子代理受 `analysis_at` 限制。另有一項規格明定的較嚴選樣：只有完整 receipt、找不到獨立 intent 時，`score.py` 可能仍可計分，D159 §2.1 要求連到 intent。
- 協調者加入的整合快照核對、整合／intent／receipt 旗標、事後 aggregate／submission ID 判定，在單一汙染原因下均有效。兩種汙染排除原因的加總正確。
- 題目與題群使用同一組同步抽樣套用至各規則。題群依序取 `event_cluster_id`、`post_id`、題號，與 `score.py` 一致。預設 1,000 次且可重現；種子前綴不同，兩支工具的個別抽樣結果不保證逐次相同。報告撞名時會保留原檔。

## 四、實際執行的測試指令與結果

```sh
PYTHONDONTWRITEBYTECODE=1 /Users/ucchengg/forecast-lab/.venv/bin/python -m pytest tests/test_agg_backtest.py tests/test_score.py tests/test_aggregate.py -q -p no:cacheprovider
```

**93 passed in 3.45s**。另以純記憶體合成帳冊重現上述選樣、解碼、汙染計數與數值門檻案例。未修改專案檔案，未讀取正式 `data/` 或 `reports/`。