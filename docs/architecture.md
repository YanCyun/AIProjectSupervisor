# 架構

V0.1 的依賴方向為 CLI 和工作流程 → Agent Interface ← Codex、Copilot、Mock。組裝層選擇 Adapter，工作流程透過統一介面查詢能力、可用性及執行請求。

Provider Adapter 轉換 CLI 參數及回應協定。共用程序執行器負責逾時、子程序終止和輸出限額。設定指定 Volume、工作區及執行參數。日誌記錄狀態與耗時。

本版實作選擇 Python 標準函式庫、TOML 設定、JSON 結果和 JSONL 日誌。實機驗證採用獨立 Synthetic Repository 及低權限的 Provider 模式。權限語義由各 Provider 提供，終止與資料邊界由本機執行層管理。
