# Roadmap

| 版本 | 已確認方向 |
| --- | --- |
| V0.1 | Codex、Copilot Adapter、統一 Agent Interface |
| V0.2 | Rule Engine、獨立驗收、Git Worktree |
| V0.3 | Claude Adapter、Agent 切換、Fallback 與內部 MCP Tool Broker |
| V0.4 | 外部 MCP 整合、LINE、遠端任務提交與服務管理 |
| V0.5 | 多專案管理、AI 額度調度 |
| V1.0 | 完整 AI 專案監督平台 |

V0.1 已發布。V0.2 工作流及離線驗收已完成，真實端對端待角色登入。V0.3 待獨立授權。

## 後續設計項目

- 將 Task 的 Active Execution Time、Total Wall Time、Provider Timeout、Human Approval Wait 與 Authorized Deadline Extension 分開建模。
- 管理 Provider 憑證的建立、檢查、更新及撤銷生命週期。
- 定義結構化回覆相容性及 Parser 版本，將 Provider 請求結果與 Parser Failure 分開。
- 設計不可變的原始回覆證據，綁定 Task、Candidate、Policy 與 Invocation。以可稽核的 Reprocessing 重用有完備來源的回覆。

上述設計的版本歸屬待個別規劃。本次只新增有明確授權及稽核的期限延長。

結構化輸出與 Evidence 強化已完成離線驗證。後續需在授權範圍內實驗 Copilot JSONL stdout 的版本相容性及模型輸出一致性，驗證 Codex 角色的原生 Schema 路徑，並另行規劃防竄改保管與審核後的 Gate 匯入機制。

使用者不續訂 Copilot Pro 時，Codex Developer + 獨立 Codex Reviewer 是長期 P0 搭配。V0.2 完成角色目錄、唯讀隔離、原生 Schema 及 Evidence Binding 的離線準備。實機驗證須另行授權。

V0.3 採 Codex-first。新任務預設 Codex Developer 和獨立 Codex Reviewer，Copilot 仍可由政策選擇，Claude 先保留實驗性 transport。 [V0.3 Release Readiness](v0.3-readiness.md)

V0.3 的 Developer Tool Execution 以 Brokered Agent 為驗收路徑。Native Agent 維持 SECURITY_BLOCKED。 [內部 MCP Tool Broker 驗收](v0.3-mcp-broker.md)

## V0.3 App Server 與提前執行的 V0.4 Gateway P0

| 階段 | 範圍 |
| --- | --- |
| V0.3 App Server | 維持 PARTIAL_PASS／Freeze。保留 P1 協定、P2 RPC／OS 隔離、P3 結構化證據、P4 取消／Crash、P5 正式整合；完整 Offline Validation、Real Acceptance、Release Closure 仍待授權。 [設計](v0.3-app-server-production-integration-design.md) |
| V0.4 P0 | 提前獨立執行官方支援調查、Plus／iOS、最小 Gateway PoC、多專案合成、安全與實際帳號驗收。 [P0 報告](v0.4-collaboration-gateway-p0.md) |
| V0.4 P1 | Read-only Collaboration。Project 狀態、Git Diff、Evidence、驗收與資源 |
| V0.4 P2 | Controlled Task Collaboration。提交、回饋、取消、授權及受控執行 |
| V0.4 P3 | Autonomous Collaboration。修復迴圈、非同步任務、事件、斷線恢復及持久化 |
| V0.4 後續 | Remote MCP、LINE、systemd、遠端任務控制 |
| V0.5 | 多專案排程、共用資源、優先級、Provider Quota、跨專案協調 |
| V1.0 | 自主開發、獨立監督、驗收及跨專案管理 |
