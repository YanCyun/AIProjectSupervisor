# V0.2 Provider 能力矩陣

依據本機 CLI help、官方文件及既有事件元資料。沒有新增真實模型請求。`SUPPORTED` 表示該版本提供介面，端到端驗收仍依實測結果判定。

| 能力 | Codex CLI 0.173.0 | Copilot CLI 1.0.120 |
| --- | --- | --- |
| 原生任務 JSON Schema | SUPPORTED，`exec --output-schema`。本版角色採用 | UNSUPPORTED，已驗證命令面沒有任意 JSON Schema；實驗性 decision 為 boolean／choice |
| 獨立模型 JSON Mode | UNKNOWN，已確認 Schema 模式 | UNKNOWN，`--output-format=json` 控制 CLI 傳輸 |
| Machine-readable event stream | SUPPORTED，`exec --json` | SUPPORTED，`--output-format=json` |
| Final message extraction | SUPPORTED，`item.completed` 的 `agent_message` 與 `turn.completed` | SUPPORTED 的公開事件契約與歷史本機事件含 `assistant.message`、`assistant.turn_end`。此版本角色改用 JSONL 後的 stdout 完整契約仍需真實驗收 |
| Streaming delta | V0.2 使用完成的 `agent_message`；其他 delta 格式 UNKNOWN | SUPPORTED，公開事件使用 `messageId` 與 `deltaContent`。離線驗證有 final message 指認後的組合 |
| 非互動 | SUPPORTED，`exec` 與 stdin | SUPPORTED，stdin prompt |
| 工具限制參數 | SUPPORTED，既有 Shell／Unified Exec 停用、唯讀 sandbox | SUPPORTED，既有 allowlist、deny 與 sandbox 旗標。全面禁止工具的真實負向行為仍 UNKNOWN |
| 角色隔離 | SUPPORTED，`--ephemeral`、角色 HOME/XDG 與 Bubblewrap | SUPPORTED，每次獨立的角色程序與 HOME，`--sync-session=off`、不使用 resume |
| CLI 原生位元輸出上限 | UNKNOWN，Supervisor Runner 提供總 stdout／stderr 限額 | UNKNOWN，Supervisor Runner 提供總 stdout／stderr 限額 |
| 完成確認 | SUPPORTED，CLI 退出狀態、`turn.completed`／`turn.failed` | SUPPORTED，CLI 退出狀態、已知匹配 `assistant.turn_end`。新 JSONL stdout 在此主機上的實測仍 UNKNOWN |

[Codex 原生 Structured Outputs](https://developers.openai.com/cookbook/examples/codex/build_code_review_with_codex_sdk) · [Copilot CLI 程式化輸出](https://docs.github.com/en/copilot/reference/copilot-cli-reference/cli-programmatic-reference) · [Copilot 事件型別](https://docs.github.com/en/copilot/how-tos/copilot-sdk/features/streaming-events)

## 獨立 Codex Reviewer

同時使用 Codex Developer 和 Reviewer 時，角色憑證、HOME、XDG、呼叫工作目錄、上下文及 Task Policy 的兩項角色計數均分離。Reviewer 保持唯讀工作目錄、無工具、Bubblewrap 及原生 Schema，Envelope 相容分支只有 Copilot 使用。同一帳號可受同一個上游訂閱配額限制，角色分離不代表訂閱額度按角色分開。

Reviewer 專用目錄已離線預備，尚無專用登入檔。需要實驗時請在 tmux 前景執行：

```bash
cd /mnt/HC_Volume_107742261/projects/AIProjectSupervisor && PYTHONDONTWRITEBYTECODE=1 python3 -m aiprojectsupervisor task login-role reviewer codex
```

從瀏覽器完成終端顯示的裝置登入，回到終端確認成功。保留各自的角色憑證，不在對話貼出一次性代碼。最低實機方案為一個明確授權的 Codex Reviewer 呼叫、零次新增 Developer，讀取已驗證固定 Candidate 與既有測試證據，獨立記錄回覆及模型用量。若以 Codex 替換 Copilot，必須另行授權對應的 Reviewer Policy 與 Task 預算。原 Copilot Task 沒有自動 Fallback。
