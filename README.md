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
