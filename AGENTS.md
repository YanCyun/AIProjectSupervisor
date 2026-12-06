# AIProjectSupervisor 開發規則

- 此專案固定在已掛載的獨立 Volume。執行目錄、快取及測試工件應放在專案的 `.runtime/`。檢查掛載 UUID，根磁碟須保留 Arena U11 的 6.125 GiB 門檻與安全餘裕。
- Arena RC4 凍結。專案開發和測試只使用獨立 Fixture、Mock 或 Synthetic Repository。維持 Stock、Arena 服務、環境、資料及 Job 7／Job 8 的隔離。
- Codex 是主要開發 Agent。監督 Agent 透過統一介面替換。Provider 登入、配額及真實執行結果需獨立驗證。
- 在授權範圍內自主開發並測試。涉及正式部署、額外費用、不可逆資料刪除或超出版本範圍時須取得授權。
- 驗證後建立原子提交並正常推送。正式驗收通過後才建立版本 Tag。檢查差異與敏感資料，排除環境、快取及執行資料，保留使用者的未完成修改。
- 完成時以繁體中文回報版本、測試、Git SHA、Tag 及推送狀態。本次 V0.1 完成後等待審查。

## 報告複製

- 使用者表示目前使用 ChatGPT Remote，或要求可整段複製時，將完整繁體中文報告放入單一純文字程式碼區塊。報告內的連結使用完整 HTTPS 網址，方便隨整段文字複製。
- 自動化開發、測試或部署完成後，照常在對話貼出繁體中文報告，並沿用 ShellDrop iOS 的 OSC 52 流程。先執行 `tmux list-clients -F '#{client_tty} #{session_name}'` 確認使用者連線。可辨識唯一目標時，只將同一份報告以 OSC 52 寫入該 client 的 tty；若多個 client 無法辨識，先請使用者確認。若目前無 client，可把報告存入具名 tmux buffer，並回報尚未送出 OSC 52。
- 複製前排除 API Key、Token、密碼與憑證。只有實際寫入終端才回報已送出。
