# 架構

V0.1 的依賴方向為 CLI 和工作流程 → Agent Interface ← Codex、Copilot、Mock。組裝層選擇 Adapter，工作流程透過統一介面查詢能力、可用性及執行請求。

Provider Adapter 轉換 CLI 參數及回應協定。共用程序執行器負責逾時、子程序終止和輸出限額。設定指定 Volume、工作區及執行參數。日誌記錄狀態與耗時。

本版實作選擇 Python 標準函式庫、TOML 設定、JSON 結果和 JSONL 日誌。實機驗證採用獨立 Synthetic Repository 及低權限的 Provider 模式。權限語義由各 Provider 提供，終止與資料邊界由本機執行層管理。

## Agent Interface 與執行邊界

| 介面 | 行為 |
| --- | --- |
| `name`、`capability` | Adapter 識別及非互動、結構化結果、工作區寫入能力 |
| `availability() -> Availability` | 檢查 CLI 是否存在、相容版本與旗標、已知登入狀態 |
| `run(Request) -> Result` | 接收 prompt、workspace、timeout。回傳 Agent、狀態、耗時、退出碼、回覆和錯誤類型 |

組裝新的 Agent 時提供相同介面，工作流程可以沿用。Codex Adapter 從 JSONL 取得完成回合與最終訊息。Copilot Adapter 將 CLI 文字回覆轉成統一結果，使用隔離設定、讀取工具白名單、沙箱及停用同步。Provider 授權與配額由各 CLI 管理。

本機執行一律使用 argv，stdin 檔案及快取設在 Volume。CLI 以鎖限制同時執行數，預設逾時 60 秒，stdout 和 stderr 共享 1 MiB 上限。結束時回收子程序組。刻意脫離程序組的程序不受這個回收機制涵蓋。工作區限定在 `.runtime/workspaces/`，V0.1 的 Provider 測試僅使用受控 Fixture。

Provider 啟動時分別設定 Volume 上的 HOME、XDG cache/config/data/state、CLI 狀態和暫存。設定不轉送呼叫端的 API 或 GitHub 認證環境變數。執行目錄建立前驗證其父目錄，建立後查核實際掛載；相同 UUID 的巢狀掛載及執行目錄 symlink 均視為不合規。

## V0.2 設計

Task CLI → SQLite Task/Audit → Supervisor → Policy、Worktrees、Role Ports、Test Runner、Acceptance Gate。每輪證據綁定 Baseline、Candidate、Policy 及雜湊。Reviewer 使用獨立的 Candidate 工作樹和提示詞；Developer 的聲明及會話不會交給 Reviewer。接受決策只在 Supervisor 產生。

Git 寫入限於 Volume 上的任務專用 Git repository，測試額外使用 OS sandbox。V0.1 的 CLI、Adapter 與資源門檻維持相容。

Supervisor 用角色介面從預設組裝層選擇 Provider；測試可注入 Role Port。Developer 產生受控文字提案，Supervisor 檢查後提交 Candidate。Reviewer 使用獨立的輸入和 Candidate。測試沙箱與受限的 Provider Transport 是兩條獨立路徑，V0.1 Adapter 原有入口仍可用。

### V0.2 Structured Output 與 Evidence

原始輸出放在 Volume 上的受限 Evidence 目錄。角色以 Provider-specific decoder 擷取完成訊息，再做無歧義正規化及 Schema／語意驗證，最後才交給 Gate。本機 reprocess 可追加新解析及狀態，保留原始回覆及失敗證據。 [Structured Output](structured-output.md) · [Evidence Schema](evidence-schema.md)
