# V0.1 需求

- 統一 Agent Interface，支援 Codex、Copilot 與可重現測試的 Mock。
- 檢查 Agent Capability 與 Availability。分辨安裝狀態、登入狀態和真實執行。
- 提供結構化結果、執行狀態、錯誤、逾時及子程序生命週期管理。
- 獨立設定及日誌。核心透過介面呼叫 Agent，監督 Adapter 可獨立替換。
- 文件和測試保留真實 Agent 與 Mock 的差異。CLI、方案和當下配額各自驗證。
- 運行和測試限獨立 Volume 上的 Fixture。維持 Arena U11 隔離及根磁碟安全空間。

現有對話與 Git 基準可核對上述需求與版本方向。原始規格中無法核對的 CLI 命令名稱、狀態欄位、逾時預設值、模型選擇、日誌保留政策和部署身份為 TBD。實作可以採用可調整的本版預設值。

## V0.2

以 `v0.1.0`（`c25802318fd91e322527e0a730f18d9d2a686e14`）為基準，新增持久 Task、確定性政策、獨立 Developer 與 Reviewer 工作樹、必要測試與 Acceptance Gate。原始工作樹與遠端交付權限留在使用者手上。角色可獨立配置，預設 Codex 和 Copilot。

V0.1 的 Codex 只有唯讀能力。V0.2 採 Supervisor 驗證後代寫結構化文字修改，避免將外層 Codex 的 Full Access 傳給子程序。測試使用獨立 Linux namespace。真實 Provider 如無法證明符合執行邊界或額度條件，保留阻擋狀態。AI 審查處理語意規則，人工確認規則另行追蹤。
