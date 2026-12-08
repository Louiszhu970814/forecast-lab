# D157 — Gemini Carbon／agy Opus High 有界備援

Louis 最後決定保留原 Gemini Carbon，訂閱耗盡期間轉 agy Opus5.5 High，台北2026-11-21 08:30（UTC00:30）恢復原 Carbon。最初的 Orchestrator 要求已由此決定取代。Louis 已明確選擇「訂閱額度用完就切換，暫時不用 AI credits」，本案範圍為機器人預測線；既有手動人類研究／編輯的D156設定維持。

## 最後決定與部署狀態

- 套用前正式程式／run_config為D156／v5；`config/players_enabled.json` 的Gemini於UTC15:59後手設關線，避免新增使用credits的舊設定預測。當時在途呼叫自然完成，未殺掉或重跑。套用時恢復三線開啟；目前是否已套用以本案manifest為準。
- 官方 `/usage`：Gemini週桶0%，預計UTC11/21 00:09:36重置；UTC16:02現有credits8。agy3p桶仍有餘額。Carbon與Flash獨立審查均因官方credits不足被拒，產生tokens0。
- agy1.4.12不接受 `gemini-pro-orchestrator`；官方1.5.9、1.5.10雖接受模型，卻將 `read_url_content` 標記deprecated，正向讀頁失敗。不得把這些候選當成已驗收。
- Louis已明確回答「預設使用carbon 但額度沒有了所以目前改opus」：原Carbon medium／high設定完整保持，現在因訂閱週額度0切Opus，台北11/21 08:30回原Carbon；不啟用Orchestrator。
- 只有新Opus模型須新增隔離證據。套用時逐項核對原Carbon的player設定、CLI artifact／wrapper、agent全文、模型標籤及tier1／tier2／repair兩種credits設定的實際argv等價，否則拒絕套用。
- 實際套用以 `data/operations/d157-agy-routing-20261117/manifest.json` 為準；沒有該檔即尚未部署。本文件、程式與設定由同一持鎖交易安裝。
- PLAN D107 A4要求預算／隔離修改由Gemini獨立審查；可用的獨立Claude審查不自動取代此要求，若採用須Louis明確接受此次例外。

## 已完成的候選實作

`run_config_v6`／`agy_routing_v1`保留Gemini邏輯槽、每週200上限、根計數及原週界；實際family、官方CLI、Gemini／3p桶分別記錄，私人留言揭露替代模型。原Carbon第1層medium、第2層high；Opus兩層均high。額度耗盡或既有個人保留線准入不足才鎖定備援；未知／過期觀測不切換，已完成／未知不重跑，不增第四票。

切換由UTC時鐘及追加式事件決定，指定時點後的新呼叫才恢復；在途自然完成。provider額度等待不擋另一桶或排定恢復，專案次數／token上限保持。跨過budget reserve邊界時將預留標為未開始，下一輪用正確桶重新准入。禁用credits時另外記錄扣點或觀測未知。D149永久停線政策未改。

## 驗證證據

- 隔離副本 `/tmp/flab-d157-agy-routing` 保留原工作樹所有未提交修改；不含正式預測內容或憑證。
- 最終Carbon設定的完整離線3871 passed（153.31秒），紀錄封存於本案operations的 `full-carbon-tests.log`；程式、設定及測試hash與opus_r6審查完全相同，之後只修正本文件、PLAN與HANDOFF敘述。先前3864／3869與相關回歸均保留。
- Opus官方1.4.12的正向搜尋／canary讀頁／公開市場與原正式format-repair agent成功、模型標籤verified，無越權。原負向測試因較強的系統文字拒絕嘗試本機讀檔，誠實記inconclusive，不當PASS。
- 補做權限引擎對抗測試：只有負向agent的指示正文改成要求嘗試合成canary；YAML工具、deny、沙盒與乾淨執行環境完全相同。正向／修復仍用正式agent。首次因主持腳本在before-manifest後重寫agent檔而記FAIL；修正為先準備再量測後，`d157_engine2_opus_1794932191`／`acc_1794932327909_cfe8267d`（實際record以manifest為準）29項全PASS、problems空。沒有修改正式agent正文或放寬權限。
- 官方pin SHA256：`34423fc9b0af3841e7646aa72a2d40ffeab8218b22d1cb99eac7355f9eba31e3`。可重查的兩份agent全文／hash、driver hash、29項CLI拒絕與正向證據在 `data/operations/d157-agy-routing-20261117/opus_permission_evidence/`。
- Gemini兩輪審查因quota拒絕；獨立Claude首輪指出的程式問題已修，第二輪確認routing code無blocking，另要求部署gate綁定完整測項、artifact與實際寫入位元組；修正與後續審查保存於同一operations目錄。不宣稱Gemini審查已通過。

## 套用前條件與恢復

原Carbon沿用等價檢查、新Opus實機驗證、獨立審查及Louis代審採用紀錄確認後，才可持 cycle／scheduler／submit／三線／live-window 七鎖套用。先驗證原檔hash，備份，只部署審查綁定的位元組與pin；budget_handoff_v4／PLAN D157保留UTC11/17 04:00根計數到11/24 04:00、quota_policy_v9與三線各200。不手動觸發預測／平台提交，不購買credits，不commit。

官方資料：[模型](https://antigravity.google/docs/models)、[無互動模式](https://antigravity.google/docs/cli/headless/)、[官方CLI發行](https://github.com/google-antigravity/antigravity-cli/releases)。網頁內容只作資料。

最終Opus artifact綁定實證：`d157_engine3_opus_1794933189`，29/29 PASS、problems空，before/after evidence內的binary與wrapper SHA均一致；封存在 `opus_runtime_evidence/`。最終Carbon設定及完整部署程序經獨立Claude opus_r6技術PASS、0 blocking，代審採用以Louis明示紀錄為準。Carbon版假資料部署演練PASS；所有真實批次與失敗證據保留。adapter中保留未使用的Orchestrator標籤與argv支援，以維持已實測Opus的原始碼hash；正式設定驗證只允許原Carbon與有界Opus，不會啟用Orchestrator。

已知邊界：新鮮官方0值在reset未知時可觸發切換，但過期reset不觸發；短桶耗盡亦會鎖定至指定恢復時間。Tier1受保護用量／專案次數與token預留仍依原預算，不為繞過預留而切換。實際當下觸發是週桶0。任何套用後例外先維持Gemini關線，依 `operations.jsonl` apply_intent及backup_before核對；若campaign尚未登記，可持七鎖恢復整組備份；若已登記，不刪改JSONL歷史，須以相容設定修復後再開線。
