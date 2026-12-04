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

## 2026-12-04 Resource Isolation & Provider Acceptance

| 項目 | 結果 |
| --- | --- |
| 容量稽核與回收 | 根磁碟一度只剩 6,443,745,280 B。識別出兩份未使用的 OpenAI Codex Linux npm tarball（0.172.0、0.173.0）。複製至 `.runtime/reclaimed-codex-npm/`，依 npm SHA-512 核對後才移除兩個來源 blob，合計 331,911,168 B。回收後根磁碟即時快照為 6,775,619,584 B。 |
| 執行門檻 | Arena U11 門檻仍為 6.125 GiB，監督器加 128 MiB 餘裕。Provider 複驗後根磁碟剩 6,775,046,144 B，Volume 剩 48,087,179,264 B。 |
| 離線回歸 | 18 項通過，包含新加的 HOME 與暫存路徑隔離、symlink 拒絕及同 UUID 巢狀掛載拒絕。測試牆鐘時間 2.22 秒、CPU 34%、峰值 RSS 約 25 MiB。獨立工作區 Mock CLI 也通過。 |
| 真實 Codex | CLI 0.173.0。透過既有 ChatGPT Plus 方案驗證兩個使用窗口為 66% 與 30%，並用隔離的 Synthetic Repository 完成單一非互動請求。退出碼 0，5.834 秒，回覆精確符合測試字串。短期登入資訊測後清除。 [Codex App Server](https://learn.chatgpt.com/docs/app-server) |
| 真實 Copilot | CLI 1.0.120。非互動式指令實測退出碼 1，stderr 為 `No authentication information found`。Adapter 修正後回傳 `auth_required`，沒有模型回覆或可驗證的方案額度。 |
| 最終狀態 | V0.1 離線回歸與 Codex 實機通過，Copilot 待使用者完成隔離 CLI 登入後重驗。未建版本 Tag。 |

全程使用獨立 Synthetic Repository。前後複核沒有測試子程序殘留。未修改 Arena、Stock、排程、服務、交易環境或安全門檻。

## Copilot Authentication & Final Acceptance 交接

- **狀態為 PARTIAL_PASS。** Copilot CLI 1.0.120 及非互動旗標相容性通過，GitHub 裝置授權待使用者完成。登入、方案、模型與實際執行額度尚未取得可驗證結果。
- 離線回歸更新為 24 項全數通過。新增 UUID 偏差、Volume 低容量、執行期間和執行後保護、憑證檔案權限及登入環境一致性測試。使用模擬容量值。
- 沿用 Codex 既有驗收。這次修改共用的資源檢查與 Copilot 登入部分，Codex 參數、環境與設定沿用。
- 正式 Tag 仍以兩個 Provider 的真實驗收為前提。 [儲存隔離檢查及登入步驟](resource-isolation.md)

## V0.1 最終驗收 — PASS

| 驗收項目 | 證據 |
| --- | --- |
| 基準與隔離 | 以 `895c2f8` 的交接基準完成驗收。實機測試前後確認指定 Volume、Arena 安全門檻及隔離的 Synthetic Repository，檔案 SHA-256 與 Git 狀態均一致。 |
| 介面、Mock 與離線回歸 | Python 3.14.4 下的 24 項測試全數通過。包含 Adapter 協定、錯誤分類、逾時、程序組回收、掛載驗證、容量檢查及憑證權限。 |
| 真實 Codex | 沿用 CLI 0.173.0 的既有 PASS 證據，退出碼 0、回覆精確符合測試字串，未執行額外推論。 |
| 真實 Copilot | 使用者完成 GitHub 裝置授權後，CLI 1.0.120 以隔離環境完成一次唯讀非互動請求。外層 CLI 與 Provider 退出碼均為 0，結構化狀態為 `succeeded`，回覆精確符合 `APS_COPILOT_SMOKE_OK`。本機 `assistant.message` 事件辨識模型為 `claude-haiku-4.5`。帳號可用權限經推論確認，方案名稱與剩餘配額為 UNKNOWN。 |
| 執行資源 | Copilot Adapter 耗時 4.580 秒，外層測量為 4.93 秒、CPU 40%、峰值 RSS 318,500 KiB。60 秒逾時保護保持啟用，實機正常結束，未發現殘留 Copilot 程序。 |
| 憑證與容量 | 隔離目錄 `0700`，設定檔 `0600` 且為單一連結正規檔，均由 Git 忽略。Copilot 前後的 Root 可用空間快照為 6,774,538,240 B → 6,774,530,048 B，Volume 為 48,086,929,408 B → 48,086,659,072 B。快照差值包含主機同時活動。 |
| 版本 | 已滿足 V0.1 發布條件，版本標記 `v0.1.0`。V0.2 等待獨立授權。 |

## V0.2

以 [V0.2 驗收紀錄](v0.2-acceptance.md) 為本版放行依據。離線回歸與真實 Provider 端對端兩者均需通過。
