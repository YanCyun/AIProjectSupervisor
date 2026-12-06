# AIProjectSupervisor

AIProjectSupervisor 提供可替換的 AI Agent 介面。V0.1 以 Codex 為主要開發 Agent，並提供 Copilot 監督 Adapter。核心可在相同介面下使用 Mock 進行離線驗證。

V0.1（`v0.1.0`）已通過離線回歸以及 Codex、Copilot 實機驗收。

- [需求](docs/requirements.md)
- [架構](docs/architecture.md)
- [驗收條件](docs/acceptance-criteria.md)
- [版本規劃](docs/roadmap.md)
- [儲存遷移](docs/storage-migration.md)

## V0.1 使用方式

使用 Python 3.14.4 與 Linux。Python 端只用標準函式庫。啟動時會驗證掛載及 UUID，並在根磁碟剩餘低於 6.25 GiB（U11 門檻加 128 MiB）時停止。執行檔路徑、逾時及輸出限制可在 [supervisor.toml](supervisor.toml) 設定。

在已確認掛載且保有安全餘裕的專案根目錄執行：

```bash
export PYTHONDONTWRITEBYTECODE=1
mkdir -p .runtime/workspaces/synthetic
python3 -m aiprojectsupervisor probe mock
printf '測試提示詞\n' |
  python3 -m aiprojectsupervisor run mock --workspace .runtime/workspaces/synthetic
python3 -m unittest discover -s tests -v
```

可將 `mock` 替換為 `codex` 或 `copilot`。以 `probe` 查看版本、CLI 旗標相容性及可取得的登入狀態。`authenticated: null` 表示未知。執行結果是 JSON，退出碼 0 表示成功、1 表示 Agent 未成功、2 表示設定或資源錯誤、130 表示操作中斷。

Codex CLI 由 PATH 尋找，以 ephemeral、read-only 模式啟動。兩個 Provider 都有 Volume 上獨立的 HOME、XDG 目錄及狀態。Codex 由 `.runtime/codex/home/.codex` 讀取專用登入狀態。Copilot 使用 `.runtime/copilot`。如需登入，請在對應的隔離環境操作 Provider 官方 CLI。程式不會自動匯入互動開發環境的登入資訊。可在 Volume 上使用 Node.js 22+ 安裝已盤點的版本：

```bash
mkdir -p .runtime/npm .runtime/tmp
TMPDIR="$PWD/.runtime/tmp" npm_config_cache="$PWD/.runtime/npm" \
  npm install --prefix .runtime/provider-cli --no-audit --no-fund --save-exact @github/copilot@1.0.120
```

Supervisor Task 的 Codex 角色使用 [專案唯讀 Runtime Lock](docs/v0.3-runtime-pinning.md)，固定 CLI 0.173.0，安裝缺失或指紋不符時停止。上面的 `probe`／`run` 是獨立的 V0.1 smoke 路徑。

使用合成資料。提示詞經 stdin 傳入外部 Provider，Provider 回覆可能含敏感內容。監督器的 `.runtime/runs.jsonl` 只保存狀態、耗時、退出碼及時間。Copilot CLI 仍可能在自己的 Volume 目錄存放對話紀錄。

## 目錄結構

```text
.
├── AGENTS.md
├── README.md
├── supervisor.toml
├── aiprojectsupervisor/
│   ├── __init__.py
│   ├── __main__.py
│   ├── adapters.py
│   ├── agent.py
│   ├── process.py
│   └── settings.py
├── docs/
│   ├── acceptance-criteria.md
│   ├── architecture.md
│   ├── requirements.md
│   ├── roadmap.md
│   └── storage-migration.md
└── tests/
    └── test_supervisor.py
```

### Copilot 裝置登入

在前景 shell 由專案根目錄執行 `PYTHONDONTWRITEBYTECODE=1 python3 -m aiprojectsupervisor copilot-login`。指令與 Adapter 共用 Volume 上的 Copilot 執行檔與隔離環境。請由使用者在瀏覽器完成 GitHub 裝置授權。 [資源隔離與登入交接](docs/resource-isolation.md)

## V0.2 使用方式

使用 `python3 -m aiprojectsupervisor task --help` 查看工作流。V0.2（`v0.2.0`）已通過離線回歸及 Codex Developer／Copilot Reviewer 真實端對端驗收。

1. 以受信任的 JSON Policy 指定 `repository`、完整 `baseline`、`project_id`、`title`、`requirements`、`acceptance_criteria`、`allowed_paths` 和 `tests`。測試至少有一項 required，指令使用 argv 陣列。
2. 執行 `python3 -m aiprojectsupervisor task create --policy <file>`，然後用 Task ID 執行 `task preflight` 及 `task run`。
3. 使用 `task status`、`task history`、`task findings`、`task acceptance` 或 `task report` 查核結果。要輸出單行 JSON，將 `--json` 放在 `task` 與子命令之間。
4. 用 `task cancel` 發出停止要求、用 `task resume` 續做可恢復的檢查點，或用 `task cleanup` 清理驗證通過的安全 Worktree。
5. 離線 Task 可設定 Developer 與 Reviewer 均為 `mock`，並提供 `fixtures.developer` 與 `fixtures.reviewer` 的結構化結果序列。預設實機搭配為 Codex 及 Copilot。角色登入方式見安全邊界文件。

[Task 生命週期](docs/task-lifecycle.md) · [Rule Engine](docs/rule-engine.md) · [Worktree 與隔離](docs/worktree-isolation.md) · [安全邊界](docs/security-model.md) · [V0.2 驗收](docs/v0.2-acceptance.md)

原 Task 以既有 Candidate 完成最後一次 Copilot Reviewer 驗收。回傳 `APPROVE`、零項 Finding，Acceptance Gate 判定為 `ACCEPT`。 [Authentication](docs/authentication.md) · [V0.2 最終驗收](docs/v0.2-acceptance.md)

## V0.3 開發與驗收

新 Task 預設 Codex Developer 與獨立 Codex Reviewer。以 `task capabilities`、`task credential-status <role> <provider>`、`task quota-status <provider>` 和 `task usage <task-id>` 查看能力、登入、額度及執行帳本。額度只有可靠來源的數值可以進入路由，未知值仍受有限 Task 預算約束。V0.3 Release Tag 等待確認。 [V0.3 Release Readiness](docs/v0.3-readiness.md)

### V0.3 Brokered Agent 支援範圍

Brokered Agent 可修改既有且獲授權的普通 UTF-8 檔案。新增、刪除、Binary 修改、symlink／hardlink 操作、Native Shell、Native File Tools 與任意網路工具未支援。多檔修改可能部分完成。外部實機受網路隔離條件阻擋。 [安全驗收與能力矩陣](docs/v0.3-production-security.md)
