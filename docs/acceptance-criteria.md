# V0.1 實作與驗收

1. 核對 Git 基準、Volume 及 Arena 隔離，持久化已確認規格。
2. 建立 Agent Interface、狀態型別、設定、工作區檢查及程序執行，再整合各 Adapter 與 Mock。
3. 測試成功、缺少 CLI、協定錯誤、登入限制、逾時及子程序回收。測試輸出限額、工作區隔離和日誌不含提示詞或原始 CLI 輸出。
4. 在獨立 Fixture 個別檢查真實 CLI 版本和非互動式結果。記錄登入及方案限制，分開列出 Mock、CLI Fixture 和真實 Provider 結果。
5. 紀錄主機資源、版本 SHA 和遠端狀態。兩個 Provider 的實機條件通過後才可標記正式版本。

## 本機驗收紀錄

- 離線驗收通過 15 項。使用 Mock 及本機 CLI Fixture，驗證介面、提示詞傳遞、能力探測、Provider 協定、錯誤分類、輸出限額、逾時、子程序回收、掛載與根磁碟防護、路徑隔離及日誌內容。
- Codex CLI 0.173.0 的 `exec` 非互動旗標與既有 ChatGPT 登入已核對。當前帳號方案與即時額度未驗證。 [Codex CLI 指令](https://learn.chatgpt.com/docs/developer-commands?surface=cli#codex-exec)
- Copilot CLI 1.0.120 已安裝在 Volume，版本及本版使用的非互動旗標已核對。隔離環境的登入、方案與實際模型回覆待驗證。 [GitHub Copilot CLI 程式化執行](https://docs.github.com/en/copilot/how-tos/copilot-cli/automate-copilot-cli/run-cli-programmatically)
- 實機 Adapter smoke 已由資源防護攔下。當時根磁碟可用約 6.00 GiB，低於 6.125 GiB 的 Arena 啟動門檻。真實 Provider 驗收待完成。沒有建立正式 Release Tag。
