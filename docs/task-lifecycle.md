# Task 生命週期

```text
CREATED → PREFLIGHT → DEVELOPING → DEVELOPED → VALIDATING → REVIEWING
                                                   REVIEWING → ACCEPTED
                                                   REVIEWING → CHANGES_REQUESTED → FIXING → DEVELOPED
```

任務執行中可進入 `BLOCKED`、`FAILED`、`INTERRUPTED` 或 `CANCELLED`。修正回合用完則為 `REJECTED`。開發 Agent 只提供聲明和修改提案。Supervisor 核對實際 Git 狀態，建立 Candidate，再交給獨立測試與審查。

SQLite 同時提交任務更新與 Audit Event。事件保存原因、時間、流水號與 Evidence SHA-256。Audit Trail 採 append-only 語意，主機管理員仍可改寫資料庫。紀錄保留角色呼叫計數、Provider 狀態、測試退出碼、預期輸出比對、stdout/stderr 雜湊、候選版與 Finding。

中斷後使用 `task resume <id>`。Supervisor 重新核對 repository identity、Baseline、Policy、工作樹及驗收證據。已保存的 Candidate 可沿用，未完成的測試可重跑。若外部呼叫或 Candidate 寫入在崩潰時仍處於未確認狀態，保留現場並標記 `BLOCKED`，避免重複呼叫或提交。未發出 Provider 請求的登入阻擋可在登入後 Resume。取消以持久旗標通知執行中的程序監控，並與最終 ACCEPTED 轉移做原子檢查。

`task acceptance` 會複核 Candidate 和 Audit Evidence。已接受的 Candidate 或 Policy 變動時，既有決策失效。驗收不包含合併、推送或部署。

## 經授權延長期限

已因 Wall Time 耗盡而阻擋的 Task，在沒有不明 in-flight 呼叫或取消時，操作者可用 `task extend-deadline <id> --seconds <1–3600> --reason "<授權原因>" --authorize` 加開期限。新窗口從授權生效時間起算。指令在同一筆 SQLite 交易追加原始、前一個和新期限、Task／Candidate／Policy 身分、原本的預算用量與阻擋轉移雜湊。Task 仍為 BLOCKED，接著需用 `task resume <id>` 驗證檢查點後恢復。Stage、歷史、Provider 呼叫數、原始預算及起始時間均保留。

可用 `task extend-reviewer-budget <id> --reason "<授權原因>" --authorize` 追加一次 Copilot Reviewer 呼叫。僅接受已有候選、已確認上次 Reviewer 程序成功完成但結構遭拒、且舊 Reviewer 預算已用完的 Task。追加事件綁定同一 Task、Candidate 與 Policy，保留原始角色上限與計數，Developer 預算維持原值。若需要額外時間，另外追加期限事件。最後一次審查要求修正時保留 Finding 並停止，不消耗剩餘 Developer 預算。
