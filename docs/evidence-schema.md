# Response Evidence Schema

每次角色呼叫先追加 `invocation`，以 Task ID、Invocation ID、角色、Provider、預期 CLI 版本、Baseline、Candidate、政策 SHA、實際 Prompt SHA、Prompt／Schema／Decoder 版本與起始時間綁定。原始 Prompt 不另存於 Supervisor 稽核紀錄。

Provider 回來後，在解碼前先封存原樣 stdout/stderr。受保護的 Volume 路徑為 `.runtime/tasks/<id>/response-evidence/`。檔案權限 `0600`，目錄只允許擁有者存取，未掛入 Provider。使用專用檔名及獨占建立，寫入並同步檔案與目錄，再追加 `raw_response` 事件。事件包含結束時間、CLI 退出碼、捕獲狀態、是否確認版本、截斷資訊及檔案／stdout／stderr SHA-256。中斷、疑似秘密或容量不足的回覆標為證據不完整。秘密掃描檢查常見樣式及本機已知角色秘密值；仍屬啟發式，疑似命中時不保存內容。

之後 `response_analysis` 保存同一 Invocation ID 的 Model Identity（若可辨識）、Decoder 版本、Normalized SHA、stream／parser／validation 狀態及分類。一般輸出不呈現 raw stdout/stderr。格式有效、規則驗證及 Gate 決策各有獨立紀錄。

`task reprocess <task-id> <invocation-id>` 以本機資料離線重處理。核對原始綁定、檔案權限、SHA、截斷與完整狀態後，追加新解析結果、版本、時間與舊分析指紋。此操作不增加 Provider 呼叫數，也不將結果自動套入 Task 的 Acceptance Gate。不會替早期未綁定的本機事件檔新造歷史指紋。SHA-256 與 append-only 稽核有助核對，不抵抗具主機寫入權限的管理員。
