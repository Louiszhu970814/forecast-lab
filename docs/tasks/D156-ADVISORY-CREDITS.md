# D156 — Gemini credits 與人類賽缺線補全

Louis 於 2026-11-17 補充已開放 Gemini credits，要求修改舊限制，讓 Gemini 加入既有人類賽預測以完成三線研究。本輪由 GPT 整合。

## 根因與範圍

前次人類研究的 quota snapshot 並未過期：取得時間為 UTC 04:37:17.486，credits 餘額為 2152，stale=false；但 Gemini 五小時桶 reset_time=null，舊 fresh() 一併拒絕備援。舊批次的英文編輯腳本另寫死 allow_ai_credits=false，且只看訂閱餘額。

- quota_policy_v9：新鮮且有限正值的 credits 只要求觀測時效、合法數值與已知布局，不依賴訂閱 reset。0／未知／負值／非有限或超過 90 秒、未來時間、stale 觀測不放行；非 credits 路徑維持原訂閱檢查。官方 CLI 使用 useG1Credits，訂閱優先、耗盡才使用既有 credits；不自動購買或儲值。
- budget_handoff_v8／PLAN D156：只接續 policy hash，不改模型、prompt、caps、根計數、場地、預留、排程或原窗口截止。正式套用在七鎖與零在途／未知狀態下進行。
- advisory_v3：同一 batch 用 --complete-missing 與明確理由補上未准入且未開始的缺少模型。保留原 request、每模型一次／總共三次、舊答案與整合；題目內容／截止／題型有變就拒絕合併。已准入、失敗、未知或已開始不能藉此重跑。現有 Claude／GPT 不重跑。
- advisory_editing_v1：最新整合與英文報告 hash 綁定，Gemini 一次無工具英文編輯（只可 finish）、600 秒、訂閱耗盡可用 credits。獨立 editing usage 帳納入共用 budget，保留 22 次 bot reserve、200 cap；不當預測樣本。CLI 呼叫結果未知不關帳、不重跑。編輯輸出由主持人核對，再由本人手動貼上。

## 驗證與部署

隔離副本 /tmp/flab-d156-advisory-credits 由本輪工作樹建立，不包含正式資料或憑證。依 D107 A4 進行 Gemini 官方 CLI 獨立程式審查；審查僅帶入程式、合成測試、規格，不提供開放或即將開放的機器人答案。實際驗證、審查及部署結果完成後追加；操作證據在 data/operations/d156-advisory-credits-20261117/。

## 使用方式

```sh
PATH="$PWD/launchd/bin:$PATH" .venv/bin/python src/human_advice.py research \
  --batch data/advisory/gta6_20261117 --post 46100 --question 46337 --tournament 33108 \
  --complete-missing --update-reason 'Louis D156：以既有 credits 補全從未開始的 Gemini，保留 Claude 與 GPT'
# 主持人先產生新英文報告與 reports.jsonl manifest，綁定最新 aggregate。
PATH="$PWD/launchd/bin:$PATH" .venv/bin/python src/advisory_comment.py \
  --batch data/advisory/gta6_20261117 --report reports/advisory/<新版本英文報告>.md
```

六鎖、即時機器人優先、共同預算與截止仍由既有入口檢查。原始兩線報告保留；新三線報告另外存檔並追加 manifest。不自動人類提交、通知或排程重試。

## 離線驗證實證

- 相關 541 案例：首輪 540 passed、1 個 launchd 模板測試因隔離副本未複製 launchd 目錄而失敗；補入原設定材料後該項 1 passed，沒有修改產品程式來規避。
- 另 162 項 practice／live window／budget handoff／main launch 帳務與隔離案例通過。
- 2 項完整缺線補全入口案例通過：實際快照與 aggregate 模組保留原 request、Claude／GPT 位元組，只呼叫 Gemini 並形成三線整合；題目內容有變拒絕合併。初版合成快照漏 type 欄位的測試材料已補正。
- 合計 705 個互異案例通過；完整輸出保留於 operations 的 targeted-r2、targeted-fixture、completion-accounting、completion-r2 日誌。
- Gemini 審查 r1 沒有啟用 credits，官方 CLI 回 quota_exhausted、0 tokens，故不算審查通過；r2 依 Louis 本輪 credits 授權明確啟用既有點數，範圍限必要獨立程式審查，不含預測答案。

## 獨立審查與修正

- r2：Gemini 4 Carbon Medium 官方 log verified，工具只 finish；FAIL，指出英文編輯缺共用 quota／model safety 退避投影與來源端 quota 退避檢查。沒有套用正式環境。
- 修正：編輯結果先追加 advisory_editing_guards.jsonl，由 external_usage.guards 供既有 forecast／scheduler／human 路徑讀取；實際 quota_exhausted 沿原 1800 秒退避，實際 mismatch 沿原限時機制。編輯前檢查正式與外部帳的 quota 退避；永久 exposure 停線仍依 D149 的 PERSISTENT_STOPS=false，不重新啟用已撤銷的規則。未驗證型號的輸出拒絕採用，但不虛構實際 mismatch。
- 修正後 194 項相關測試通過，包含新增 8 項雙向退避、metadata projection、期限到自動放行及 advisory_v3 記帳案例。連同前述互異案例，共 713 項通過；此次沒有新增模型或平台提交測試呼叫。
- 非阻擋事項：H.run 已明確讀取傳入專案的 config，缺原 aggregate 時有明確拒絕；跨批先前已准入的模型仍保守拒絕，此次限定原始批次缺線。三鏈 live metadata 副本 dry register 通過，根計數 UTC 2026-11-17 04:00、期限 UTC 11/24 04:00、各200；不提高 MAX_CONFIG_LINKS。
- r3：對完整修訂與 r2 意見做官方 Gemini 獨立複審，結果完成後追加。

- r3 實際結果：PASS、blocking=[]，Gemini 4 Carbon Medium／log verified、只使用 finish。兩項 non-blocking：未來 adapter 若回非標準 model_check 字串可正規化為 unverified；完整入口與 v3 admission 分別有測試，目前未在同一合成呼叫內串接。此輪維持受審原碼，不為非阻擋建議再改行為。證據 review_result_r3.json 與 review-r3.jsonl。

## 正式套用

UTC 2026-11-17T05:17:22.044Z 持七鎖、確認零未結模型與送出回執後套用；campaign d156_advisory_credits_20261117，quota_policy_v9，根計數 2026-11-17T04:00Z、期限 2026-11-24T04:00Z、三線各200與22次預留不變。帳冊前綴保留，未呼叫預測或平台提交。manifest 與完整備份見 data/operations/d156-advisory-credits-20261117/。

## 人類研究補全實證

兩次即時入口因正式 cycle 持鎖而在任何模型呼叫前退出；第一個十分鐘等待窗口未找到空檔、沒有呼叫模型，第二個等待窗口於正式工作自然結束後只執行一次入口。Gemini 於 UTC 05:32:18.805–05:44:49.363 完成一個 valid、adoptable、error=null 的研究。新 aggregate ready、missing_players=[]，Claude／GPT 各一次原始研究與原 report 的雜湊保持，request 仍只有原一筆；沒有自動重試或人類提交。

Gemini CLI log 型號驗證 verified，但整體 model_check=undetermined（同時觀察到 agy IDE 活動）；維持既有可觀測性政策，沒有改寫該標籤。預測前後 credits 1747／1660 為共用餘額觀測，不能把差額當作本次呼叫成本。新報告 reports/advisory/2026-11-17_46337_en_v2.md 綁定新 aggregate 與完整三線等權 CDF，原兩線報告保留。舊批次 edit_comment.py 留作歷史，新入口使用 src/advisory_comment.py。

## 最終交付與核對

Gemini 英文編輯一次完成，工具只有 finish，reported model Gemini 4 Carbon (Medium)、log verified，無工具違規；已單獨計入共用用量並關帳，不作預測樣本。324 字、5 個來源連結，主持人核對機率／分位數／日期／條件式結算；只調整段落空行，保留原草稿。完成時間 2026-11-17T05:49:55.920Z。

- 完整三線英文報告：reports/advisory/2026-11-17_46337_en_v2.md
- 可貼上英文留言：reports/advisory/2026-11-17_46337_comment_en.md
- UTC 05:50:55 最終 verify_delivery 通過：每模型一次、獨立編輯一次、原資料與舊報告保留、三條 CDF 等權平均、manifest SHA、根週計數與截止均正確，無人類答案進入正式預測帳，無本流程平台提交。完整證據 delivery_verification.json。git diff --check 通過。
- 舊兩線交付狀態保留，reports.jsonl 已追加完整三線與 Gemini 留言交付狀態；由 Louis 於台北 11/18 08:00 前自行判斷與手動送出。依 AGENTS 分工，本輪未執行 commit。
