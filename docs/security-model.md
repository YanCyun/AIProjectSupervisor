# V0.2 安全邊界

| 邊界 | 限制 |
| --- | --- |
| Developer | 模型回傳完整文字替換或刪除提案。Supervisor 先驗證允許的路徑、操作與內容，再寫入自己的 Worktree 和 Git。角色沒有任意主機寫入權，也不繼承外層 Codex Full Access。 |
| Reviewer | 使用獨立 Candidate 及 diff、政策、驗收條件、測試證據。審查回覆是資料，最終決策由確定性 Gate 寫入。 |
| OS | Worktree 是版本隔離。Bubblewrap 才負責檔案與程序邊界。測試隔離網路；遠端 Provider 的推論需要網路，所以其受驗版本的工具停用設定是額外前提。 |
| Provider | 以已驗證版本的 CLI 做無工具提案，工作目錄為空白隔離目錄。角色憑證檔以唯讀方式掛入獨立程序。Supervisor 不轉送呼叫端的 API Key 或 GitHub 認證環境變數，也不搬移全域 Codex HOME、互動憑證或歷史。 |
| 稽核 | 歷史與 Evidence SHA-256 提供核對依據。持有主機儲存寫入權限的管理員可以改寫資料庫，這不是防竄改日誌。 |

提供固定範圍的 Vendor CLI、無工具提示與 OS 掛載隔離。通用對外網路政策、敵意工作負載的集中記憶體／CPU 控制及跨 Provider Fallback 留待後續獨立設計。本版只針對小型可信政策與 Synthetic Repository 驗收。

正式實機之前，請從前景終端用 `task login-role developer codex` 及 `task login-role reviewer copilot` 完成獨立授權。登入資料位於 `.runtime/role-auth/<role>/<provider>/`，由 Git 忽略。V0.1 的授權檔不會自動匯入。遇到缺少授權、隔離不支援、額度不足或未知的付費風險時保持阻擋。避免在聊天或報告貼入裝置代碼及憑證。

### 角色登入後的 Transport 負向複驗

使用兩個獨立的合成憑證及套用實際 Transport 掛載程式。兩個 Bubblewrap 執行均確認另一角色的合成憑證及 workspace 外的合成主機檔案不可見，角色憑證與唯讀工作目錄不可改寫。各角色能在自己的隔離 HOME 和暫存建立檔案，前一角色的測試檔不會出現在後一角色的環境。此次 Copilot 的憑證格式檢查仍阻擋實機推論，因此未以此結果判定真實 Provider 的工具面已驗證。

V0.2 角色的 Copilot 設定檔可以包含 CLI 產生的註解。解析發生在本機，仍執行原本的存放路徑、掛載及權限檢查。可解析的中繼資料不授予工具、寫入或額外的付費權限。真實 Developer 與 Reviewer 使用獨立的 Provider Transport，兩次均成功完成模型請求。Reviewer 的保存事件未出現工具執行事件；尚無真實模型負向工具嘗試紀錄。既有合成 Bubblewrap 跨角色及唯讀探測仍是隔離強制性的證據。 [Authentication](authentication.md)

V0.2 的 Response Evidence 在解碼前以專用權限寫入 Volume，保留精確 stdout/stderr 與稽核指紋。Evidence 目錄不進入 Provider namespace。偵測到疑似憑證時只記錄狀態與原因。離線重處理驗證原始綁定與內容雜湊；若證據缺漏、截斷或同一串流出現衝突完成訊息，停止貢獻驗收結果。 [Evidence Schema](evidence-schema.md)

Final Copilot Review 實機確認獨立 mount namespace、唯讀 workspace 和角色憑證、未掛入 Developer 憑證或主機 root，以及工具限制參數。沒有觀察到工具執行事件。真實模型負向工具嘗試沒有執行；合成負向隔離測試是拒絕跨角色存取與寫入的證據。
