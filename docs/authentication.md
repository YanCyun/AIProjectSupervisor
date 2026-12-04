# V0.2 角色登入與診斷

## 根因

Copilot CLI 1.0.120 保護的 V0.1 設定檔（577 B）及 V0.2 Reviewer 設定檔（530 B）均為非空、無 BOM 的 UTF-8 正規檔，擁有者 root、模式 `0600`、連結數 1。嚴格 JSON 均在第 1 行第 1 欄失敗。唯讀地略過兩處註解後，兩份檔案均解析為物件，包含本地登入帳號紀錄。診斷只輸出格式與中繼資料。最初登入程序的退出碼仍為 UNKNOWN。

V0.2 在安全預檢中自行採用嚴格 JSON，誤判 CLI 管理的註解格式。修復保留檔案與目錄權限、Volume、symlink、link count 及 Provider override 檢查。解析支援引號外的行註解和區塊註解，拒絕空檔、非物件、格式錯誤及重複鍵。所有正式憑證檔維持原樣。沒有重新登入、搬移、複製或改名。

## V0.1 與 V0.2

| 項目 | V0.1 | V0.2 |
| --- | --- | --- |
| CLI 與登入 | 同一個 Volume npm 安裝的 Copilot CLI 1.0.120，`copilot-login` 呼叫官方 `login --device-code` | `task login-role reviewer copilot` 呼叫同一官方流程 |
| 登入 HOME／XDG | `.runtime/copilot` 下的隔離 HOME 和 XDG，`COPILOT_HOME=.runtime/copilot` | `.runtime/role-auth/reviewer/copilot` 下的隔離 HOME 和 XDG，登入以該目錄為 `COPILOT_HOME` |
| 執行 | 使用相同 Copilot HOME，V0.1 只核對權限與檔案身分 | 每次呼叫在 Bubblewrap 中使用新的 `/agent` HOME／XDG，角色設定檔唯讀掛在 `/agent/vendor/config.json`，設定 `COPILOT_HOME=/agent/vendor` |
| 憑證來源 | CLI 管理的本機設定檔 fallback | 獨立角色的同種 fallback。角色登入目錄的其他檔案與 V0.1 憑證均未掛入 |
| 預檢 | 不解析 CLI 的應用程式設定格式 | 驗證存放路徑與權限、CLI 格式、帳號中繼資料及禁止 Provider override |

## 判定

- Credential absent 及 metadata invalid 各自回報原因。
- 本地格式與權限通過時為 `AUTHENTICATION_UNVERIFIED`。Copilot CLI 的 `config` 指令讀的是設定，且 1.0.120 的命令列表沒有非互動遠端 auth status。互動式 `/user list` 只能用來查本地帳號紀錄。 [GitHub 官方登入說明](https://docs.github.com/en/copilot/how-tos/copilot-cli/set-up-copilot-cli/authenticate-copilot-cli)
- 有真實模型請求成功時可確認該次遠端帳號授權。登入拒絕由 Provider 結果分類，與解析模型回覆的錯誤各自記錄。本次 Developer Codex 與 Reviewer Copilot 的真實請求各成功一次，兩者均無需重新登入。

Copilot 的設定與憑證可能由 CLI 在沒有 OS keychain 的環境儲存在角色專用目錄。一般日誌及報告只記錄狀態、退出碼及耗時。 [Copilot CLI 組態目錄](https://docs.github.com/en/copilot/reference/copilot-cli-reference/cli-config-dir-reference)
