# V0.1 實作與驗收

1. 核對 Git 基準、Volume 及 Arena 隔離，持久化已確認規格。
2. 建立 Agent Interface、狀態型別、設定、工作區檢查及程序執行，再整合各 Adapter 與 Mock。
3. 測試成功、缺少 CLI、協定錯誤、登入限制、逾時及子程序回收。測試輸出限額、工作區隔離和日誌不含提示詞或原始 CLI 輸出。
4. 在獨立 Fixture 個別檢查真實 CLI 版本和非互動式結果。記錄登入及方案限制，分開列出 Mock、CLI Fixture 和真實 Provider 結果。
5. 紀錄主機資源、版本 SHA 和遠端狀態。兩個 Provider 的實機條件通過後才可標記正式版本。
