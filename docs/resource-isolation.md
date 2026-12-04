# V0.1 資源隔離與 Provider 驗收

## 主機與容量

正式專案位於 `/mnt/HC_Volume_107742261/projects/AIProjectSupervisor`。專案檢查 Volume UUID `7c76d2fd-941e-46fe-a8a1-16096b361f39` 與讀寫掛載，根磁碟保留 6.125 GiB Arena U11 門檻和 128 MiB 餘裕。專案 Volume 至少保留 128 MiB。

| 驗收點 | 驗證方式 |
| --- | --- |
| 掛載保護 | 以 Fixture 模擬掛載不存在、對應掛載 UUID 錯誤、同 UUID 巢狀掛載。均拒絕執行。 |
| 容量保護 | 分別模擬根磁碟與 Volume 低容量。非互動 subprocess 執行前、期間約每秒、回收後再次確認；模擬中途不足時回收程序組，模擬執行後不足時取消成功結果。 |
| 暫存、快取及憑證 | HOME、XDG、CLI 專用狀態及暫存指向 Volume。專用目錄驗證擁有者、掛載與 symlink。Copilot fallback 設定必須是擁有者專用正規檔，禁止 hard link。 |
| 程序生命週期 | Fixture 驗證逾時、輸出管線先關閉及資源不足時的程序組回收。 |
| npm 快取回收 | 上一階段回收兩份 Codex Linux tarball 共 331,911,168 B，Volume 保留副本。重新以公開 npm 精確版本 metadata 核對 SHA-512，兩份一致。其他根磁碟變動的完整歸因為 UNKNOWN。 |

## Copilot 登入交接

在 tmux 的前景 shell 執行：

```bash
cd /mnt/HC_Volume_107742261/projects/AIProjectSupervisor && PYTHONDONTWRITEBYTECODE=1 python3 -m aiprojectsupervisor copilot-login
```

這會使用 Supervisor 的 Copilot CLI 1.0.120 與隔離環境執行官方 `login --device-code`。終端顯示網址和一次性代碼後，以有既有 Copilot Pro 權限的 GitHub 帳號在瀏覽器完成授權。若系統 keychain 不可用，CLI 可能詢問是否接受本機明文 fallback。使用者自行決定後，CLI 使用權限受限的 `.runtime/copilot/config.json`。前景登入以 300 秒為限，輸出只顯示在前景終端。請勿在聊天貼上一次性代碼或憑證。 [GitHub Copilot CLI 官方登入說明](https://docs.github.com/en/copilot/how-tos/copilot-cli/set-up-copilot-cli/authenticate-copilot-cli)

登入後再次檢查資源、檔案權限及隔離，再以既有方案在 Synthetic Repository 發出一次最小唯讀請求。以真實回覆、退出碼、延遲及程序回收做驗收，模型及額度未揭露時列為 UNKNOWN。

## 最終驗收

使用者已完成隔離環境的 GitHub 裝置授權。驗收時 Copilot 設定檔為單一連結正規檔，權限 `0600`，隔離目錄 `0700`。唯讀非互動 Copilot 推論已通過，兩個 Provider 的最終結果與資源快照收錄於[驗收紀錄](acceptance-criteria.md)。Arena U11 門檻、餘裕及 Arena RC4 凍結範圍維持不變。

## V0.2 任務隔離

Task SQLite、Git repository、Worktree、角色暫存與測試暫存皆位於指定 Volume。根磁碟與 Volume 門檻沿用 V0.1。Task 與程序執行前、中、後仍會核對掛載及容量。共用鎖限制同時執行的 Supervisor／Provider 作業。

本版使用小型 Fixture 串行驗收。預設 3 個修正回合，Developer 與 Reviewer 各最多 4 次呼叫，任務上限 60 分鐘，個別 Provider 逾時上限 600 秒，Evidence 預設 1 MiB。V0.2 真實驗收 Policy 將兩種角色的呼叫各限制在 2 次。沒有自動購買額度、API Key 傳遞或 Provider Fallback。
