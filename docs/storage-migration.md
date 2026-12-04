# AIProjectSupervisor 儲存遷移

2026-12-04（Asia/Taipei）第一階段完成，狀態為 `MIGRATION_PENDING_CLEANUP`。專案尚無功能版本，遷移文件是 `main` 的首筆提交。

| 項目 | 盤點結果 |
| --- | --- |
| 來源 | `/root/workspace/AIProjectSupervisor` |
| 目的地 | `/mnt/HC_Volume_107742261/projects/AIProjectSupervisor` |
| Volume | `/dev/sdb`，EXT4，UUID `7c76d2fd-941e-46fe-a8a1-16096b361f39` |
| 持久掛載 | fstab 的既有 by-id 連結解析到 `/dev/sdb`，選項 `discard,nofail,defaults` |
| 實際掛載 | `rw,relatime,discard`，複製前可用 inode 3,273,373 |
| 容量 | 原資料占 122,880 B，表觀大小 26,428 B。Volume 可用空間複製前 49,647,685,632 B，複製後、文件提交前 49,647,562,752 B |
| 根磁碟 | 複製前可用 6,794,563,584 B。來源仍保留，第一階段釋放 0 B |

## 驗證結果

- 來源只有 `.git`。檔案與目錄清單共 28 筆，18 個檔案的 SHA-256 逐一吻合。`rsync -aHAXSnic` 複核無差異。
- 來源與副本起初均為尚無提交的 `main`，已設定追蹤 `origin/main`。遠端初始無 refs，兩份儲存庫的 `git fsck --full` 均通過。
- 盤點時沒有 staged、unstaged、untracked 或 ignored 檔案，也沒有 tag、stash、額外 worktree、submodule 或外部 Git 目錄。沒有待遷移的 LFS 檔案，主機未安裝 Git LFS。
- 主機 Python 為 3.14.4。儲存庫尚無 venv、相依鎖定檔、套件、CLI 或測試，因此沒有適用的 Python 環境或測試可執行。
- 儲存庫內沒有需調整的舊絕對路徑。Codex 的使用者設定保留舊路徑的信任項目供回復，並以新專案路徑使用相同信任設定。
- 本次複製以低 CPU 與 I/O 優先序執行。Arena 路徑及排程未變更。

## tmux 與 Codex 交接

既有 `AIProjectSupervisor` session 的 pane 和 session 啟動路徑仍在來源。先在既有 pane 正常退出 Codex，再於 shell 切換目錄。從 tmux 外部重新連線時，可用 `attach-session -c` 更新既有 session 的預設路徑。若 session 已自然關閉，使用 `new-session -A -s AIProjectSupervisor -c` 加上新路徑建立 session。

```bash
cd /mnt/HC_Volume_107742261/projects/AIProjectSupervisor
pwd -P
codex resume -C "$PWD" <SESSION_ID>
```

請以上一個 Codex 交接提供的 UUID 替換 `<SESSION_ID>`，並在恢復後驗證 Codex 工作目錄與 tmux pane 路徑。使用 session UUID 可指定原對話。`--last` 依目前工作目錄選取，跨路徑交接應以 UUID 指定。

## 清理與回復

接續開發前，先在新路徑委託 Codex 完成第二階段。確認新 session 正常，且所有程序均已離開舊路徑。重新比對來源與目的地，並檢查目標端獨立的遷移文件與 Git 提交。可用以下指令驗證舊來源是否仍符合第一階段的檔案基準。

```bash
(cd /root/workspace/AIProjectSupervisor &&
  find . -type f -print0 | LC_ALL=C sort -z | xargs -0 sha256sum | sha256sum)
(cd /root/workspace/AIProjectSupervisor &&
  find . -printf '%y %m %U %G %n %p -> %l\n' | LC_ALL=C sort | sha256sum)
```

檔案基準為 `ab791a952c97240077ff65979adc0fd7830d43cdef2bd201bd945d698a7bbe2e`，清單基準為 `383ce49fb6c3b4a7289d5ced960ef455f58443ab382180d5a5b111a203b26bfb`。若有差異，先盤點兩端修改並保全各自變更。確認無遺漏後才移除已驗證的來源，並重新量測根磁碟可用容量。清理前若需回復，可在先核對並保全目的地新增工作後，回到保留的來源啟動 Codex。下一步是確認交接並完成清理，之後依使用者指示接續開發。
