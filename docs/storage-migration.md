# AIProjectSupervisor 儲存遷移

2026-12-04（Asia/Taipei）兩階段均已完成，狀態為 `MIGRATION_COMPLETE`。專案尚無功能版本，遷移文件是 `main` 的首筆提交。

| 項目 | 盤點結果 |
| --- | --- |
| 來源 | `/root/workspace/AIProjectSupervisor` |
| 目的地 | `/mnt/HC_Volume_107742261/projects/AIProjectSupervisor` |
| Volume | `/dev/sdb`，EXT4，UUID `7c76d2fd-941e-46fe-a8a1-16096b361f39` |
| 持久掛載 | fstab 的既有 by-id 連結解析到 `/dev/sdb`，選項 `discard,nofail,defaults` |
| 實際掛載 | `rw,relatime,discard`，複製前可用 inode 3,273,373 |
| 容量 | 原資料占 122,880 B，表觀大小 26,428 B。Volume 可用空間複製前 49,647,685,632 B，複製後、第一階段文件提交前 49,647,562,752 B。第二階段清理後、最終文件提交前 49,647,464,448 B |
| 根磁碟 | 複製前可用 6,794,563,584 B。第一階段釋放 0 B。第二階段清理前後可用空間由 6,793,134,080 B 增至 6,793,256,960 B，實測釋放 122,880 B |

## 驗證結果

- 來源只有 `.git`。檔案與目錄清單共 28 筆，18 個檔案的 SHA-256 逐一吻合。`rsync -aHAXSnic` 複核無差異。
- 來源與副本起初均為尚無提交的 `main`，已設定追蹤 `origin/main`。遠端初始無 refs，兩份儲存庫的 `git fsck --full` 均通過。
- 盤點時沒有 staged、unstaged、untracked 或 ignored 檔案，也沒有 tag、stash、額外 worktree、submodule 或外部 Git 目錄。沒有待遷移的 LFS 檔案，主機未安裝 Git LFS。
- 主機 Python 為 3.14.4。儲存庫尚無 venv、相依鎖定檔、套件、CLI 或測試，因此沒有適用的 Python 環境或測試可執行。
- 儲存庫內沒有需調整的舊絕對路徑。Codex 的使用者設定為新專案路徑沿用原信任設定。舊信任項目仍存在，僅為設定記錄。
- 本次複製以低 CPU 與 I/O 優先序執行。Arena 路徑及排程未變更。

## tmux 與 Codex

原 Codex Session 已在正式新路徑恢復。交接時確認 Full Access 設定、Codex 程序工作目錄、Git Repository Root、`AIProjectSupervisor` 的 pane 工作目錄及 session 預設路徑。五項檢查結果均符合遷移條件。

```bash
tmux new-session -A -s AIProjectSupervisor -c /mnt/HC_Volume_107742261/projects/AIProjectSupervisor
```

需恢復既有對話時，進入正式專案路徑後，執行 `codex resume -C "$PWD" "$session_id"`，其中 `session_id` 為交接時核對的 Session UUID。恢復後用 `pwd -P` 與 `tmux list-panes -s -t AIProjectSupervisor -F '#{pane_current_path} #{session_path}'` 確認位置。既有 pane 的工作目錄由該 pane 的 shell 或程序決定。

## 第二階段完整性與清理

- 舊目錄的清單與檔案 SHA-256 均符合第一階段基準。以 `rsync -aHAXSnic` 再次核對檔案內容、權限與屬性，僅有新增文件及 Git commit 所涉及的時間戳差異。
- 來源 `main` 原本尚無 commit，目的地第一階段的 `771e6db` 只新增本文件，且已與 GitHub 同步。清理前兩端皆通過 `git fsck --full`，無未提交、未追蹤、忽略或暫存工作。
- 確認舊路徑無 pane、工作目錄、開啟的檔案或已映射檔案，亦未發現指向舊路徑的工作排程或啟動器。核實來源為根磁碟上的指定實體目錄，僅移除該目錄。清理後確認目的地 Git 正常。
- 原 Codex 對話及其中既有專案指示已恢復。儲存庫尚無獨立的功能 Roadmap，接續工作依使用者授權及已恢復的對話規格進行。

## 回復與備份

原始目錄已清理。若需回到根磁碟，先保存目的地所有本機修改與設定，再從 Volume 建立新的經驗證副本並切換工作目錄。GitHub 可還原已推送的提交。本地忽略檔、未提交修改及 Codex 對話的備份需另行保存。第一次遷移的檔案與清單 SHA-256 基準保存在 `771e6db`。
