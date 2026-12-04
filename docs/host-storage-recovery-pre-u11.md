# U11 前限定儲存回收

基準 `1268199390623b156b65c6d9e6e9af3b379b164f`。2026-12-05 Asia/Taipei。只清理三個明確授權的 Chrome 快取子目錄，另備份並移除指定 APT 安裝封存。其他候選維持唯讀。

## 容量及 Arena

| 觀測 | 前置 | 完成後 |
| --- | ---: | ---: |
| Root 可用 B | 6,646,005,760 | 7,978,561,536 |
| Volume 可用 B | 46,302,638,080 | 46,261,846,016 |
| RAM 可用 MiB | 2,931 | 2,944 |
| Swap 已使用 MiB | 298 | 298 |

Root 淨增 1,332,555,776 B，約 1.24 GiB，達到本次 U11 前回收量目標。Arena 門檻餘裕 1,401,892,864 B，Supervisor 門檻餘裕 1,267,675,136 B。Root 約 7.43 GiB，距 8 GiB 尚差 611,373,056 B。Volume /dev/sdb 已讀寫掛載，UUID `7c76d2fd-941e-46fe-a8a1-16096b361f39`。Job 7／8 均在 2026-12-07 08:25／08:41，Asia/Taipei。Tailscale 與 SSH 服務 active，tmux 及 Codex 活動 PID 持續存在，同一 ShellDrop 終端仍連線。未操作 Arena、Stock、券商、LINE、備份、服務或排程。U11 啟動仍依當時資源與既有 Gate 判斷。

## Chrome 快取清理 Manifest

Chrome 152.0.7977.82 在前置及最終檢查時，目標 Browser／Child 程序均為 0。未送訊號，也未重啟。Cache 與 Profile 的 lsof 掃描沒有持檔，沒有發現作用中的 Chrome 自動化實例或已知 autostart 指向。掃描範圍內的檔名及索引形態、Chrome 版本與來源用途共同確認分類。僅清理 `Default` 下的 HTTP disk cache 和 JS／Wasm 產生碼快取。 [Chromium cache types](https://chromium.googlesource.com/chromium/src/+/main/net/base/cache_type.h) · [Chromium 152 generated code cache](https://sources.debian.org/src/chromium/152.0.7977.82-1/content/browser/code_cache/generated_code_cache.h)

| Exact Path | 類型 | Owner | 配置／預估回收 B | 邏輯 B | Files | Hardlinks | Active Usage／可重建 |
| --- | --- | --- | ---: | ---: | ---: | ---: | --- |
| `/home/ryan/.cache/google-chrome/Default/Cache/Cache_Data` | HTTP disk cache | ryan | 1,093,943,296 | 734,031,406 | 103,351 | 0 | 無可見持檔／可重建 |
| `/home/ryan/.cache/google-chrome/Default/Code Cache/js` | generated JS cache | ryan | 199,950,336 | 196,605,398 | 983 | 0 | 無可見持檔／可重建 |
| `/home/ryan/.cache/google-chrome/Default/Code Cache/wasm` | generated Wasm cache | ryan | 16,384 | 72 | 2 | 0 | 無可見持檔／可重建 |

授權子目錄共清除 1,293,910,016 B 配置、104,336 個一般檔案，三個子目錄清理後皆不存在。Chrome Cache 根目錄由 1,294,008,320 B 降至 98,304 B。Chrome 階段 Root 可用由 6,644,887,552 B 到 7,938,748,416 B，實測增 1,293,860,864 B。檔案配置量與 df 觀測差額受同時主機活動影響，無法逐項歸因。

`/home/ryan/.config/google-chrome` 的 1,152 筆路徑、inode、mode、owner、大小、mtime／ctime metadata 指紋完全一致。未讀取 Cookie、History、密碼或網頁內容。Chrome Cache 根的 Storage、No_Vary_Search 及任何 Profile、Service Worker、CacheStorage 與登入資料均未操作。由於未啟動 Chrome，登入可用性未做實機驗證。

## APT 封存

單一來源 `/var/cache/apt/archives/tailscale_1.104.5_amd64.deb`。來源為 root:root、0644、單連結，套件與已安裝版本均為 Tailscale 1.104.5 amd64。三個 package manager lock 可取得且作業期間持有；移除前再次確認無持檔且來源 inode／時間戳未改。複製至 0700 Volume 私有目錄，檔案維持 root:root、0644 與 40,768,068 B。來源、備份與本機 Tailscale APT 索引 SHA-256 均為 `1f972f2c3e1343042e62eb203310d12970014d7823a081ef16550a4553b5f876`。已確認備份可讀並同步資料與父目錄，來源封存已移除。APT 階段 Root 增 40,771,584 B。未變動安裝套件或 Tailscale 服務。

備份位置 `.runtime/pre-u11-recovery-2yLYRN5J/apt-archive/tailscale_1.104.5_amd64.deb`。如需復原封存，先檢查 APT 鎖，再複製回原路徑並驗證相同 SHA-256 與 metadata。沒有執行 restore 或安裝。

## 其他大型候選，唯讀

| 候選 | 配置 B | 版本、引用、活動及復原 |
| --- | ---: | --- |
| VS Code Stable `a44adf7f53e00964ab890f9f8758a334f1fc15bc` | 736,522,240 | 1.136.1，root 持有。未見此樹 executable、cwd 或 open FD。保留相同 commit 安裝來源與 Remote SSH 客戶端引用核對後才評估。 |
| VS Code Stable `520fb30b2d3d324b4cb2342f6e88e2cd93751de1` | 736,477,184 | 1.136.0，root 持有。未見 active executable 或 open FD，較舊但客戶端可能仍會使用。精確可回收 UNKNOWN。 |
| VS Code `CachedExtensionVSIXs` | 344,698,880 | 16 個檔案。復原可依精確 publisher、extension、version、platform 從 Marketplace 下載或用原封存，逐項可用性 UNKNOWN。沒有辨識到活動 Remote SSH Server，現有 Shell SSH 不受影響。 |
| Ryan Chrome .deb | 141,164,544 | `/home/ryan/google-chrome-stable_current_amd64.deb`，ryan:ryan 0664，logical 141,157,492 B、單連結、無可見持檔。封存和已裝版本同為 152.0.7977.82-1。SHA-256 `4d25e4a028c78a7ae910683551c2f234792cc5595e7e3e34939f599342ada446`。一般 Google 下載端提供目前 Stable，此精確舊版遠端供應 UNKNOWN。可另行授權將此已驗證檔複製至 Volume，再核對刪除來源。 |
| Codex daemon 0.172.0 | 449,478,656 | root 目錄，package metadata 符合 x86_64 musl。未見此版本 executable／open FD。可評估舊包，精確下載來源、引用及可回收量 UNKNOWN。 |
| Codex daemon 0.173.0 | 501,256,192 | root 目錄。Supervisor 已驗收 CLI 0.173.0，PATH 仍回報 0.173.0，兩者均保護。 |
| Codex daemon 0.174.0 | 487,227,392 | root 目錄。`current` 指向此版本，PID 2143、58952、78694 的 executable 在此。 |
| Playwright | 687,362,048 | Chromium 1234 配置 407,887,872 B、headless shell 1234 配置 274,325,504 B、FFmpeg 1011 配置 5,136,384 B。存在 thsr-ticket-bot 的安裝引用，當下無可見瀏覽器 executable 或持檔；排程或未來使用不能排除。可評估用專案設定 `PLAYWRIGHT_BROWSERS_PATH` 在 Volume 重建並驗證版本。 [Playwright Browsers](https://playwright.dev/docs/browsers) |
| Copilot 全域 Cache | 348,557,312 | `pkg/linux-x64/1.0.120`。未見活動 executable 或持檔。已知 Supervisor 有 Volume 上的獨立 CLI。其他使用端、精確版本再下載與支援遷移設定 UNKNOWN。 |

四個停用 Snap Revision 仍有 loop mount，且各 backing 檔有同 inode 的一份 cache alias。單刪一路徑預估釋放 0 B，整組實際回收 UNKNOWN。下表為各 inode 的配置上限，停用狀態本身不證明可安全移除。日後應用受支援的 Snap revision 流程驗證活動程序、引用和回滾來源，精確歷史 revision 可裝性尚未確認。

| 停用／作用中 revision | /var/lib/snapd/snaps backing | 配置 B | Links |
| --- | --- | ---: | ---: |
| chromium_3590／3593 | `chromium_3590.snap` | 194,908,160 | 2 |
| cups_1272／1277 | `cups_1272.snap` | 53,207,040 | 2 |
| gnome-46-2404_164／177 | `gnome-46-2404_164.snap` | 644,386,816 | 2 |
| gnome-core26_35／40 | `gnome-core26_35.snap` | 496,095,232 | 2 |

## EXT4 Reserved Blocks 模擬

以完成後的 Root Available B 與目前 408,302 個保留 block 為基準。以 9,934,331 blocks × 比例向下取整，block 4,096 B。假設同時期使用量和其他保留項不變。此處只模擬，未調整檔案系統。

| 比例 | Reserved blocks | Reserved B | 預估 Available B | Arena 餘裕 B | Supervisor 餘裕 B | 風險 |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| 3% | 298,029 | 1,220,726,784 | 8,430,239,744 | 1,853,571,072 | 1,719,353,344 | 緊急保留減少 |
| 2% | 198,686 | 813,817,856 | 8,837,148,672 | 2,260,480,000 | 2,126,262,272 | 低容量維護餘裕更窄 |
| 1% | 99,343 | 406,908,928 | 9,244,057,600 | 2,667,388,928 | 2,533,171,200 | 緊急寫入與碎片化餘裕最小 |

## U11 後規劃與凍結

另行授權後可依序核對 Arena 歷史備份、restore-check、歷史行情，以及舊 Python 環境、停用 Snap、舊 Codex／VS Code Runtime、Playwright／Copilot 快取。Stock 的 `tmp_pack_ZbFFiw` 需 Git integrity、持檔、物件可達性及可還原備份驗證，再評估處理。EXT4 保留比例變更也需要明確授權及低容量影響評估。8 GiB 目標尚未達到，10–15 GiB 需另行規劃。沒有執行這些候選操作。

Supervisor 最新容量觀測通過 6.25 GiB，**開發仍凍結**。V0.3 PARTIAL_PASS、Native Agent SECURITY_BLOCKED、131 項基準回歸 PASS。Developer／Reviewer 各保留 1 次。不執行完整回歸、Provider Acceptance、v0.3.0 或 V0.4。
