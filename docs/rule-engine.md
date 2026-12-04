# Rule Engine

- 路徑以相對於 repository 的完整路徑或目錄前綴為準。保留目錄、憑證副檔名及 Forbidden Paths 優先否決。加入、修改、刪除及 rename 分別核對。Git 規則檢查 staged 與 committed diff，記錄 mode、binary 及 rename 雙端。
- Supervisor 檢查 Worktree 是否有未預期的 untracked、ignored 或 staged 變更。編輯前檢查目標及父目錄，拒絕 traversal、symlink、hard link、非正規檔，及異常掛載。拒絕 symlink 或 submodule 的變更。新增或修改二進位檔可由 Git 規則辨識，但目前 Agent 提案只支援 UTF-8 文字替換及刪除。
- 憑證掃描涵蓋常見 GitHub、OpenAI、私鑰與字串模式。這是有限的啟發式檢查。測試輸出與一般 Provider 診斷只保存必要的結構化欄位與摘要。
- Policy Snapshot 保存受信任的 Task Policy、全域 AGENTS.md，以及 Baseline 中所有正規的 AGENTS.md。Repository 文件及 Agent 回覆是審查輸入，授權由外部 Task Policy 及 Supervisor 規則決定。
- 測試規格包含 argv、cwd、timeout、預期退出碼、required、預期輸出及允許的環境設定。程序直接接收 argv。以 Agent 自述的命令或結果作為輸入，不會執行這些命令。
- 修正前先處理越權與安全條件，越權直接停止。驗收要求必要測試實跑、Reviewer APPROVE、無 CRITICAL/HIGH，預設 MEDIUM 也阻擋。Semantic Rules 交由 Reviewer，Manual Rules 保留待確認並阻擋自動通過。
