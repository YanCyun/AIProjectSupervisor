# Worktree 與隔離

在專案 Volume 的 `.runtime/workspaces/` 選定受授權、獨立的 Git repository。目前 CLI 支援乾淨的最小 Git 本機設定集合，含 Remote、外部 Git dir 或特殊 Git 設定的 repository 需要先做受控的獨立副本。Arena 不在此範圍。

Supervisor 在 `.runtime/tasks/<id>/repository` 建立任務專用 Git repository，讀取原始 Baseline。Developer 使用 `task-candidate` 分支的獨立 Worktree；Reviewer 每輪用 detached Worktree 固定到 Candidate SHA。驗證前後檢查 Reviewer 工作樹與 Candidate。原始 repository 只讀，不做 commit、branch、merge 或推送。可在接受後以 Task ID 查詢 Candidate，再另行取得手動交付授權。

測試在 Bubblewrap PID、mount、network 等隔離下執行，僅有唯讀系統程式、唯讀候選工作樹與 Volume 上的獨立暫存。候選工作樹的 Git 管理目錄不掛入 sandbox。由於角色 Worker 使用不同程序與工作環境，Reviewer 不直接取得 Developer 會話，兩者即使選相同 Provider 仍然分離。

`task cleanup <id>` 檢查任務狀態、掛載、repository identity、Worktree 狀態及可見程序的 cwd 和檔案引用後執行 Git 非強制移除。Git 歷史、Task SQLite 和 Evidence 仍保留。發現不明修改或工作樹使用者時停止。
