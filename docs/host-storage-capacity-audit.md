# Host Storage Capacity Audit — Arena U11 Protection

2026-12-05 Asia/Taipei。稽核只讀取主機容量、路徑及必要 metadata。沒有清理、遷移、變更設定或服務、執行 Provider 或測試。報告與掃描暫存寫在已驗證的 Volume。Supervisor 保持凍結。

## Root 與 Volume

| 項目 | Root | Volume |
| --- | ---: | ---: |
| 裝置、掛載點 | /dev/sda1，/ | /dev/sdb，/mnt/HC_Volume_107742261 |
| df 總容量 B | 39,964,635,136 | 52,521,566,208 |
| df 已使用 B | 31,635,738,624 | 3,517,726,720 |
| df 可用 B | 6,639,714,304 | 46,302,707,712 |
| inode 已使用／總量 | 499,215／2,456,320 | 17,999／3,276,800 |

Root 與 Volume 為 EXT4，Volume UUID 為 `7c76d2fd-941e-46fe-a8a1-16096b361f39`。Root 原始 EXT4 共 9,934,331 個 4,096 B block。設定保留 408,302 block（1,672,404,992 B）。statvfs 的 free 減 available 為 1,689,182,208 B，另有 16,777,216 B 未以本次唯讀資料歸因。EXT4 回報 177,340 個 overhead cluster（726,384,640 B），與原始 block 容量減 df 總量一致，已從 df 總量扣除。保留量與 metadata 均未重複計入下列路徑。Root 的兩個 Swap File 合計配置 4,294,975,488 B，均在用；前置 Swap 使用 496 MiB，可用 RAM 2,715 MiB，負載 2.29／1.77／1.52。

掃描以 Root 裝置與 mount table 排除所有子掛載。目錄為子樹合計，有父子重疊；同 inode 的硬連結只由排序遍歷遇到的第一條路徑計入。共略過 144 個重複連結，已計的多連結 inode 配置 4,031,414,272 B。檔案列同時給出 logical 與 st_blocks × 512。93 個觀測到的稀疏檔邏輯容量超出配置約 29,756,238,856 B。/tmp 為 tmpfs，Volume 與 Snap loop mount 不在 Root 統計中；Snap backing files 只算一次。

Root 可尋址配置合計 31,629,942,784 B，未發現遍歷錯誤。df 已使用額多 5,795,840 B；在 /proc 的 fd 與可見映射共觀測到 7 個不重複的 deleted-open Root inode，配置 4,304,896 B。扣除後剩 1,490,944 B，歸因 UNKNOWN；觀測非原子，掃描期間 df 已使用額改變 131,072 B。

## Root 第一層
| 路徑 | 配置 B |
| --- | --- |
| `/root` | 11,784,228,864 |
| `/var` | 8,906,256,384 |
| `/usr` | 4,056,788,992 |
| `/home` | 1,710,690,304 |
| `/opt` | 730,980,352 |
| `/boot` | 137,109,504 |
| `/etc` | 8,814,592 |
| `/snap` | 61,440 |
| `/lost+found` | 16,384 |
| `/cdrom` | 4,096 |
| `/media` | 4,096 |
| `/mnt` | 4,096 |
| `/srv` | 4,096 |

Root 直屬非目錄另計 4,294,975,488 B，主要為兩個在用的 Swap File；Root inode 本身計入總額。

## 最大 30 個目錄

| 排名 | 路徑 | 配置 B |
| --- | --- | --- |
| 1 | `/root` | 11,784,228,864 |
| 2 | `/var` | 8,906,256,384 |
| 3 | `/root/workspace` | 5,636,263,936 |
| 4 | `/root/workspace/Stock` | 5,475,078,144 |
| 5 | `/var/lib` | 4,393,414,656 |
| 6 | `/var/lib/snapd` | 4,096,905,216 |
| 7 | `/var/lib/snapd/cache` | 4,092,809,216 |
| 8 | `/usr` | 4,056,788,992 |
| 9 | `/root/workspace/Stock/.cache` | 4,003,323,904 |
| 10 | `/var/backups` | 3,466,440,704 |
| 11 | `/var/backups/arena-v01.C3BGrYQy` | 3,462,397,952 |
| 12 | `/root/.vscode-server` | 2,763,055,104 |
| 13 | `/usr/lib` | 1,993,617,408 |
| 14 | `/root/.codex` | 1,756,483,584 |
| 15 | `/home` | 1,710,690,304 |
| 16 | `/home/ryan` | 1,710,686,208 |
| 17 | `/var/backups/arena-v01.C3BGrYQy/restore-check` | 1,702,785,024 |
| 18 | `/var/backups/arena-v01.C3BGrYQy/restore-check/Stock` | 1,702,760,448 |
| 19 | `/root/.vscode-server/cli` | 1,473,187,840 |
| 20 | `/root/.vscode-server/cli/servers` | 1,473,007,616 |
| 21 | `/root/.codex/packages` | 1,437,986,816 |
| 22 | `/root/.codex/packages/app-server-daemon` | 1,437,982,720 |
| 23 | `/root/.codex/packages/app-server-daemon/releases` | 1,437,966,336 |
| 24 | `/root/workspace/Stock/.git` | 1,346,834,432 |
| 25 | `/root/workspace/Stock/.git/objects` | 1,346,514,944 |
| 26 | `/var/backups/arena-v01.C3BGrYQy/restore-check/Stock/.git` | 1,345,335,296 |
| 27 | `/var/backups/arena-v01.C3BGrYQy/restore-check/Stock/.git/objects` | 1,345,064,960 |
| 28 | `/home/ryan/.cache` | 1,297,223,680 |
| 29 | `/home/ryan/.cache/google-chrome` | 1,293,983,744 |
| 30 | `/home/ryan/.cache/google-chrome/Default` | 1,293,979,648 |

## 最大 30 個一般檔案

| 排名 | 路徑 | 配置 B | 邏輯 B | 類別 | 連結 | UID |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | `/swapfile2` | 2,147,487,744 | 2,147,483,648 | M | 1 | 0 |
| 2 | `/swapfile` | 2,147,487,744 | 2,147,483,648 | M | 1 | 0 |
| 3 | `/var/backups/arena-v01.C3BGrYQy/workspace.tar` | 1,759,555,584 | 1,759,549,440 | J | 1 | 0 |
| 4 | `/var/backups/arena-v01.C3BGrYQy/restore-check/Stock/.git/objects/pack/tmp_pack_ZbFFiw` | 1,075,269,632 | 1,075,264,146 | J | 1 | 0 |
| 5 | `/root/workspace/Stock/.git/objects/pack/tmp_pack_ZbFFiw` | 1,075,269,632 | 1,075,264,146 | L | 1 | 0 |
| 6 | `/var/lib/snapd/cache/377c491407b08cd03a9947b769497089e68cf67dab7a63dcd29dd0b0273cb2ec87b5a90ea8a6d8ce90ea47288e2d18da` | 645,955,584 | 645,951,488 | C | 2 | 0 |
| 7 | `/var/lib/snapd/cache/0e99938fd412cec5852ed680bcbc536e1929ff31315a57224aa7cb03867f2505bada1452bcbe1ac6c9f2e35101c4612f` | 644,386,816 | 644,382,720 | C | 2 | 0 |
| 8 | `/var/lib/snapd/cache/047a487ef90909c05a3a10306179f6a9eef87a82d9e443d4fa1e82b9522b42faf5e924d0f08ee54c8da3afc3fec77c88` | 496,107,520 | 496,103,424 | C | 2 | 0 |
| 9 | `/var/lib/snapd/cache/ed88c7e2667470c6ecd94487cb965a1edd19f660bc7367893f6efb57fcfb7a0f289a3b1f3f360e35a423a8baf283654f` | 496,095,232 | 496,091,136 | C | 2 | 0 |
| 10 | `/var/lib/snapd/cache/a3fcb78bdd2ae6317297f6d1682a177b517dca74e21f431fd5fd1c0aef48ee2284112997ab4f853b0723aa29860f41fa` | 421,511,168 | 421,507,072 | C | 2 | 0 |
| 11 | `/root/.codex/packages/app-server-daemon/releases/0.172.0-x86_64-unknown-linux-musl/bin/codex` | 321,249,280 | 321,244,472 | F | 1 | 0 |
| 12 | `/usr/local/lib/node_modules/@openai/codex/node_modules/@openai/codex-linux-x64/vendor/x86_64-unknown-linux-musl/bin/codex` | 302,645,248 | 302,638,264 | B | 1 | 0 |
| 13 | `/root/.codex/packages/app-server-daemon/releases/0.173.0-x86_64-unknown-linux-musl/bin/codex` | 302,645,248 | 302,638,264 | F | 1 | 1001 |
| 14 | `/root/.codex/packages/app-server-daemon/releases/0.174.0-x86_64-unknown-linux-musl/bin/codex` | 292,089,856 | 292,071,096 | F | 1 | 1001 |
| 15 | `/opt/google/chrome/chrome` | 290,775,040 | 290,770,248 | B | 1 | 0 |
| 16 | `/root/.cache/ms-playwright/chromium-1234/chrome-linux64/chrome` | 290,619,392 | 290,614,600 | N | 1 | 0 |
| 17 | `/root/.vscode-server/extensions/openai.chatgpt-26.810.52044-linux-x64/bin/linux-x86_64/codex` | 257,110,016 | 257,103,392 | N | 1 | 0 |
| 18 | `/root/.vscode-server/data/CachedExtensionVSIXs/openai.chatgpt-26.810.52044-linux-x64` | 228,806,656 | 228,806,437 | N | 1 | 0 |
| 19 | `/var/lib/snapd/cache/bc6e66cc9031ae8e95dab731371d6dee100a9eecef90cad4d5f27dbe5a790ee518c305b206738a5b4d1f89b7c7942a42` | 215,199,744 | 215,195,648 | C | 2 | 0 |
| 20 | `/root/.cache/ms-playwright/chromium_headless_shell-1234/chrome-headless-shell-linux64/chrome-headless-shell` | 196,976,640 | 196,975,952 | N | 1 | 0 |
| 21 | `/var/lib/snapd/cache/63abc9fa0646c7e9993f293af9cdd8a61d7708a6ceffe7460334a4af5e9bfd6cec71829d47384a5e1c694d664db3aafc` | 194,908,160 | 194,904,064 | C | 2 | 0 |
| 22 | `/var/lib/snapd/cache/4437c7b2e2f725f55e34dd4f83216f153657826b63c2b85d5c7a236e2f89611da1ba9b4227e22f863845751603b0abee` | 194,908,160 | 194,904,064 | C | 2 | 0 |
| 23 | `/root/.cache/copilot/pkg/linux-x64/1.0.120/prebuilds/linux-x64/runtime.node` | 181,035,008 | 181,028,264 | N | 1 | 0 |
| 24 | `/var/backups/arena-v01.C3BGrYQy/restore-check/Stock/.cache/history_trade_data/TMFR1_1min_20200101_20260810.csv` | 148,926,464 | 148,919,594 | J | 1 | 0 |
| 25 | `/root/workspace/Stock/.cache/history_trade_data/TMFR1_1min_20200101_20260810.csv` | 148,922,368 | 148,919,594 | K | 1 | 0 |
| 26 | `/var/log/syslog.1` | 148,447,232 | 148,441,672 | D | 1 | 102 |
| 27 | `/home/ryan/google-chrome-stable_current_amd64.deb` | 141,164,544 | 141,157,492 | N | 1 | 1000 |
| 28 | `/root/.vscode-server/cli/servers/Stable-a44adf7f53e00964ab890f9f8758a334f1fc15bc/server/node_modules/@github/copilot-linux-x64/prebuilds/linux-x64/runtime.node` | 138,948,608 | 138,942,544 | N | 1 | 0 |
| 29 | `/root/.vscode-server/cli/servers/Stable-520fb30b2d3d324b4cb2342f6e88e2cd93751de1/server/node_modules/@github/copilot-linux-x64/prebuilds/linux-x64/runtime.node` | 138,944,512 | 138,942,544 | N | 1 | 0 |
| 30 | `/usr/lib/x86_64-linux-gnu/libLLVM.so.21.1` | 138,567,680 | 138,567,144 | B | 1 | 0 |

## 超過 100 MiB 的檔案

按配置或邏輯容量達門檻，合計 93 個。下列前 50 按實際配置排序；同一 inode 僅列一次，含零配置的稀疏檔。

| 排名 | 路徑 | 配置 B | 邏輯 B | 類別 | 連結 | UID |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | `/swapfile2` | 2,147,487,744 | 2,147,483,648 | M | 1 | 0 |
| 2 | `/swapfile` | 2,147,487,744 | 2,147,483,648 | M | 1 | 0 |
| 3 | `/var/backups/arena-v01.C3BGrYQy/workspace.tar` | 1,759,555,584 | 1,759,549,440 | J | 1 | 0 |
| 4 | `/var/backups/arena-v01.C3BGrYQy/restore-check/Stock/.git/objects/pack/tmp_pack_ZbFFiw` | 1,075,269,632 | 1,075,264,146 | J | 1 | 0 |
| 5 | `/root/workspace/Stock/.git/objects/pack/tmp_pack_ZbFFiw` | 1,075,269,632 | 1,075,264,146 | L | 1 | 0 |
| 6 | `/var/lib/snapd/cache/377c491407b08cd03a9947b769497089e68cf67dab7a63dcd29dd0b0273cb2ec87b5a90ea8a6d8ce90ea47288e2d18da` | 645,955,584 | 645,951,488 | C | 2 | 0 |
| 7 | `/var/lib/snapd/cache/0e99938fd412cec5852ed680bcbc536e1929ff31315a57224aa7cb03867f2505bada1452bcbe1ac6c9f2e35101c4612f` | 644,386,816 | 644,382,720 | C | 2 | 0 |
| 8 | `/var/lib/snapd/cache/047a487ef90909c05a3a10306179f6a9eef87a82d9e443d4fa1e82b9522b42faf5e924d0f08ee54c8da3afc3fec77c88` | 496,107,520 | 496,103,424 | C | 2 | 0 |
| 9 | `/var/lib/snapd/cache/ed88c7e2667470c6ecd94487cb965a1edd19f660bc7367893f6efb57fcfb7a0f289a3b1f3f360e35a423a8baf283654f` | 496,095,232 | 496,091,136 | C | 2 | 0 |
| 10 | `/var/lib/snapd/cache/a3fcb78bdd2ae6317297f6d1682a177b517dca74e21f431fd5fd1c0aef48ee2284112997ab4f853b0723aa29860f41fa` | 421,511,168 | 421,507,072 | C | 2 | 0 |
| 11 | `/root/.codex/packages/app-server-daemon/releases/0.172.0-x86_64-unknown-linux-musl/bin/codex` | 321,249,280 | 321,244,472 | F | 1 | 0 |
| 12 | `/usr/local/lib/node_modules/@openai/codex/node_modules/@openai/codex-linux-x64/vendor/x86_64-unknown-linux-musl/bin/codex` | 302,645,248 | 302,638,264 | B | 1 | 0 |
| 13 | `/root/.codex/packages/app-server-daemon/releases/0.173.0-x86_64-unknown-linux-musl/bin/codex` | 302,645,248 | 302,638,264 | F | 1 | 1001 |
| 14 | `/root/.codex/packages/app-server-daemon/releases/0.174.0-x86_64-unknown-linux-musl/bin/codex` | 292,089,856 | 292,071,096 | F | 1 | 1001 |
| 15 | `/opt/google/chrome/chrome` | 290,775,040 | 290,770,248 | B | 1 | 0 |
| 16 | `/root/.cache/ms-playwright/chromium-1234/chrome-linux64/chrome` | 290,619,392 | 290,614,600 | N | 1 | 0 |
| 17 | `/root/.vscode-server/extensions/openai.chatgpt-26.810.52044-linux-x64/bin/linux-x86_64/codex` | 257,110,016 | 257,103,392 | N | 1 | 0 |
| 18 | `/root/.vscode-server/data/CachedExtensionVSIXs/openai.chatgpt-26.810.52044-linux-x64` | 228,806,656 | 228,806,437 | N | 1 | 0 |
| 19 | `/var/lib/snapd/cache/bc6e66cc9031ae8e95dab731371d6dee100a9eecef90cad4d5f27dbe5a790ee518c305b206738a5b4d1f89b7c7942a42` | 215,199,744 | 215,195,648 | C | 2 | 0 |
| 20 | `/root/.cache/ms-playwright/chromium_headless_shell-1234/chrome-headless-shell-linux64/chrome-headless-shell` | 196,976,640 | 196,975,952 | N | 1 | 0 |
| 21 | `/var/lib/snapd/cache/63abc9fa0646c7e9993f293af9cdd8a61d7708a6ceffe7460334a4af5e9bfd6cec71829d47384a5e1c694d664db3aafc` | 194,908,160 | 194,904,064 | C | 2 | 0 |
| 22 | `/var/lib/snapd/cache/4437c7b2e2f725f55e34dd4f83216f153657826b63c2b85d5c7a236e2f89611da1ba9b4227e22f863845751603b0abee` | 194,908,160 | 194,904,064 | C | 2 | 0 |
| 23 | `/root/.cache/copilot/pkg/linux-x64/1.0.120/prebuilds/linux-x64/runtime.node` | 181,035,008 | 181,028,264 | N | 1 | 0 |
| 24 | `/var/backups/arena-v01.C3BGrYQy/restore-check/Stock/.cache/history_trade_data/TMFR1_1min_20200101_20260810.csv` | 148,926,464 | 148,919,594 | J | 1 | 0 |
| 25 | `/root/workspace/Stock/.cache/history_trade_data/TMFR1_1min_20200101_20260810.csv` | 148,922,368 | 148,919,594 | K | 1 | 0 |
| 26 | `/var/log/syslog.1` | 148,447,232 | 148,441,672 | D | 1 | 102 |
| 27 | `/home/ryan/google-chrome-stable_current_amd64.deb` | 141,164,544 | 141,157,492 | N | 1 | 1000 |
| 28 | `/root/.vscode-server/cli/servers/Stable-a44adf7f53e00964ab890f9f8758a334f1fc15bc/server/node_modules/@github/copilot-linux-x64/prebuilds/linux-x64/runtime.node` | 138,948,608 | 138,942,544 | N | 1 | 0 |
| 29 | `/root/.vscode-server/cli/servers/Stable-520fb30b2d3d324b4cb2342f6e88e2cd93751de1/server/node_modules/@github/copilot-linux-x64/prebuilds/linux-x64/runtime.node` | 138,944,512 | 138,942,544 | N | 1 | 0 |
| 30 | `/usr/lib/x86_64-linux-gnu/libLLVM.so.21.1` | 138,567,680 | 138,567,144 | B | 1 | 0 |
| 31 | `/var/backups/arena-v01.C3BGrYQy/restore-check/Stock/.cache/history_trade_data/TMFR1_1min_20200101_20251231.csv` | 134,918,144 | 134,916,129 | J | 1 | 0 |
| 32 | `/root/workspace/thsr-ticket-bot/.venv/lib/python3.14/site-packages/playwright/driver/node` | 123,662,336 | 123,656,816 | N | 1 | 0 |
| 33 | `/root/.vscode-server/cli/servers/Stable-a44adf7f53e00964ab890f9f8758a334f1fc15bc/server/node` | 123,662,336 | 123,656,816 | N | 1 | 0 |
| 34 | `/root/.vscode-server/cli/servers/Stable-520fb30b2d3d324b4cb2342f6e88e2cd93751de1/server/node` | 123,662,336 | 123,656,816 | N | 1 | 0 |
| 35 | `/root/.vscode-server/cli/servers/Stable-a44adf7f53e00964ab890f9f8758a334f1fc15bc/server/extensions/copilot/node_modules/@github/copilot/sdk/prebuilds/linux-x64/runtime.node` | 112,295,936 | 112,290,984 | N | 1 | 0 |
| 36 | `/root/.vscode-server/cli/servers/Stable-520fb30b2d3d324b4cb2342f6e88e2cd93751de1/server/extensions/copilot/node_modules/@github/copilot/sdk/prebuilds/linux-x64/runtime.node` | 112,295,936 | 112,290,984 | N | 1 | 0 |
| 37 | `/root/workspace/Stock/.cache/validation-run.jmTmrr/tool/r1-r6-tmp/test_capture_or_replay_budget0/capture` | 0 | 520,093,696 | I | 1 | 0 |
| 38 | `/root/workspace/Stock/.cache/arena-volume-migration-20261204/daily/r1-r6-tmp/test_capture_or_replay_budget0/capture` | 0 | 520,093,696 | I | 1 | 0 |
| 39 | `/root/workspace/Stock/.cache/arena-validation-report.BM3tMI/tool/r1-r6-tmp/test_capture_or_replay_budget0/capture` | 0 | 520,093,696 | I | 1 | 0 |
| 40 | `/root/workspace/Stock/.cache/arena-validation-report.BM3tMI/daily/r1-r6-tmp/test_capture_or_replay_budget0/capture` | 0 | 520,093,696 | I | 1 | 0 |
| 41 | `/root/workspace/Stock/.cache/arena-validation-release.pdTBl4/tool/r1-r6-tmp/test_capture_or_replay_budget0/capture` | 0 | 520,093,696 | I | 1 | 0 |
| 42 | `/root/workspace/Stock/.cache/arena-validation-release.pdTBl4/daily/r1-r6-tmp/test_capture_or_replay_budget0/capture` | 0 | 520,093,696 | I | 1 | 0 |
| 43 | `/root/workspace/Stock/.cache/arena-validation-final.zyVRyT/tool/r1-r6-tmp/test_capture_or_replay_budget0/capture` | 0 | 520,093,696 | I | 1 | 0 |
| 44 | `/root/workspace/Stock/.cache/arena-validation-final.zyVRyT/daily/r1-r6-tmp/test_capture_or_replay_budget0/capture` | 0 | 520,093,696 | I | 1 | 0 |
| 45 | `/root/workspace/Stock/.cache/arena-validation-evidence.26DcVZ/tool/r1-r6-tmp/test_capture_or_replay_budget0/capture` | 0 | 520,093,696 | I | 1 | 0 |
| 46 | `/root/workspace/Stock/.cache/arena-v13-v20.sRkEbF/verified-repeat/tool-03/r1-r6-tmp/test_capture_or_replay_budget0/capture` | 0 | 520,093,696 | I | 1 | 0 |
| 47 | `/root/workspace/Stock/.cache/arena-v13-v20.sRkEbF/verified-repeat/tool-02/r1-r6-tmp/test_capture_or_replay_budget0/capture` | 0 | 520,093,696 | I | 1 | 0 |
| 48 | `/root/workspace/Stock/.cache/arena-v13-v20.sRkEbF/verified-repeat/tool-01/r1-r6-tmp/test_capture_or_replay_budget0/capture` | 0 | 520,093,696 | I | 1 | 0 |
| 49 | `/root/workspace/Stock/.cache/arena-v13-v20.sRkEbF/verified-repeat/daily-10/r1-r6-tmp/test_capture_or_replay_budget0/capture` | 0 | 520,093,696 | I | 1 | 0 |
| 50 | `/root/workspace/Stock/.cache/arena-v13-v20.sRkEbF/verified-repeat/daily-09/r1-r6-tmp/test_capture_or_replay_budget0/capture` | 0 | 520,093,696 | I | 1 | 0 |

| 類別 | 檔案數 | 配置 B | 邏輯 B |
| --- | --- | --- | --- |
| B | 3 | 731,987,968 | 731,975,656 |
| C | 8 | 3,309,072,384 | 3,309,039,616 |
| D | 1 | 148,447,232 | 148,441,672 |
| F | 3 | 915,984,384 | 915,953,832 |
| I | 57 | 0 | 29,645,340,672 |
| J | 4 | 3,118,669,824 | 3,118,649,309 |
| K | 1 | 148,922,368 | 148,919,594 |
| L | 1 | 1,075,269,632 | 1,075,264,146 |
| M | 2 | 4,294,975,488 | 4,294,967,296 |
| N | 13 | 2,169,184,256 | 2,169,123,641 |

## 互斥資料分類

分類依路徑歸屬，未知資料不作回收候選。Arena 備份及明確歷史行情優先獨立歸類，Git metadata 從 Arena／Stock 類扣除。套件類是 /usr 與 /opt 的路徑估算，沒有逐一比對實際 package manifest。所有改動均須另行授權。

| 類別 | 配置 B | 所有權 UID | 活動情況 | 可重建 | 可遷移性 | 需停服務 | 重登入 | U11 影響 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| A Operating System | 361,148,416 | 0, 42, 110, 978, 998 | 系統在用 | 否 | 僅基礎設施方案 | 是 | 可能 | 高 |
| B Installed Packages | 4,787,769,344 | 0, 1, 999 | 已安裝，有使用者 | 來源確認後 | 重裝優先 | 可能 | 通常否 | 高 |
| C Snap Runtime | 4,100,284,416 | 0 | 多個 revision 已掛載，部分停用 | 精確 revision 確認後 | 停用版可評估 | 可能 | 通常否 | 中 |
| D System Logs | 869,609,472 | 0, 102, 104, 110, 989, 994, 999 | 活動及歷史混合 | 歷史不可 | 封存副本 | 活動日誌可能 | 否 | 證據風險 |
| E Rebuildable Package Cache | 334,909,440 | 0, 42 | APT 候選無可見持檔；其餘未知 | 依套件可用性 | 可評估 | 候選免停 | 否 | 候選低 |
| F Codex Runtime | 1,650,253,824 | 0, 1001 | 有活動 Codex | 部分 | U11 後評估 | 是 | 可能 | 資源競用 |
| G Codex Session History | 106,229,760 | 0 | 有活動 Session | 否 | 受保護備份後評估 | 是 | 通常否 | 間接 |
| H Supervisor | 0 | — | Root 無已知專案檔 | 不適用 | 已在 Volume | 否 | 否 | 低 |
| I Arena / Stock | 4,390,547,456 | 0 | 正式與歷史混合，保護 | 部分 | U11 後限確定歷史 | 可能 | 可能 | 高 |
| J Historical Backups | 3,466,440,704 | 0 | 含 Arena 備份與 restore-check | 不可假設 | U11 後可評估 | 確認無使用才能免停 | 否 | 高 |
| K Historical Market Data | 148,926,464 | 0 | 僅明確辨識資料；活躍性待核對 | 不可假設 | U11 後驗證消費端 | 可能 | 通常否 | 高 |
| L Git Repositories | 1,347,203,072 | 0 | 含 Stock Git 資料 | 不可假設 | U11 後整體規劃 | 可能 | 否 | 高 |
| M Swap | 4,294,975,488 | 0 | 兩檔皆活動 | 不適用 | 需另行基礎設施規劃 | 需要維護 | 否 | 高 |
| N Other User Data | 5,671,067,648 | 0, 1000 | 含家目錄、IDE、全域工具與其他工作區 | 部分 | 需歸屬與活躍性確認 | 可能 | 可能 | 間接 |
| O Unknown | 100,577,280 | 0, 1, 6, 42, 101, 102, 103, 104, 108, 109, 978, 981, 985, 989, 994, 999, 1000, 64055 | 未知 | 未知 | 待辨識 | 未知 | 未知 | 未知 |

## 容量目標與選項

| 目標 | 門檻 B | 尚需回收 B | 目前餘裕 B |
| --- | --- | --- | --- |
| Arena 6.125 GiB | 6,576,668,672 | 0 | 63,045,632 |
| Supervisor 6.25 GiB | 6,710,886,400 | 71,172,096 | 0 |
| 短期 8 GiB | 8,589,934,592 | 1,950,220,288 | 0 |
| 建議 10 GiB | 10,737,418,240 | 4,097,703,936 | 0 |
| 長期 15 GiB | 16,106,127,360 | 9,466,413,056 | 0 |

### Plan A — U11 前限精確候選

可考慮單一 `/var/cache/apt/archives/tailscale_1.104.5_amd64.deb`。root 擁有，單連結，配置 40,771,584 B，安裝版本及封存 metadata 相符，稽核時未觀測可見程序持有該檔。回收上限 40,771,584 B，預估 Root 6,680,485,888 B。Volume 備份約 40.8 MB。執行前須另行授權，重檢套件管理鎖與精確下載來源，備份並對照 SHA-256、metadata、可恢復性後才評估移除。可從已驗證副本還原，預期免中斷服務，適合 U11 前單獨評估。它能增加 Arena 餘裕，仍不足 Supervisor 6.25 GiB 或 8 GiB。其他系統、Snap、共用快取未確認有同等低風險候選。

### Plan B — U11 後分批遷移

| 範圍 | 已觀測配置／Volume 新增估算 | Root 可回收與預估 | 風險／可逆性／中斷 | 驗證 |
| --- | --- | --- | --- | --- |
| Arena 歷史備份及 restore-check | 特定備份子樹約 3.46 GB，Volume 暫按同額另留空間 | UNKNOWN；若驗證整個子樹可釋放，上限情境約 10.10 GB 可用 | U11 後另授權。驗證無持檔時有機會免停服務；保留獨立可復原備份 | SHA-256、檔數、權限、硬連結、試還原 |
| Arena 歷史行情與舊 Python 環境 | 已明確辨識行情約 149 MB；多個版本環境約 0.1–0.33 GB 各 | UNKNOWN，禁止以候選大小推定可回收 | 路徑或 venv shebang 可能失效；需確認使用端及維護時窗 | 搜尋引用、重建 venv、唯讀資料與消費端驗證 |
| Codex History 與 Runtime | History 約 106 MB，Runtime 約 1.65 GB，不含外部 Credential 遷移範圍 | UNKNOWN；先確認可支援的配置與歷史區分 | 需結束或交接相關 Session，可能需重新登入。保留可復原副本 | Session ID、唯讀檔案清單、權限與 CLI 相容性 |
| 停用 Snap revisions | 已辨識 chromium 3590、cups 1272、gnome-46-2404 164、gnome-core26 35 為 disabled；backing inode 與 cache 連結需逐一核對 | UNKNOWN；Volume 視保留備份而定 | 使用受支援的 revision 管理流程，可能失去快速回滾版本；不在 U11 前處理 | 版本清單、程序占用、全部 inode aliases、可重裝來源 |
| 其他 IDE／快取／非 Arena venv | 先確認具名所有者與活動程序，再逐項估算 | UNKNOWN | 依應用程式可能需停用或重新登入；原路徑與副本驗證後可回滾 | manifest、SHA-256、既有工作流與還原驗證 |

8 GiB 有機會靠核准的備份遷移達成。以特定備份子樹的全額上限情境，Root 約 9.41 GiB，10 GiB 還需其他驗證過的候選。15 GiB 需較大的組合方案或基礎設施調整，目前沒有可證明安全且能回收足額的清單。

### Plan C — 基礎設施

Hetzner Cloud 主磁碟與方案綁定。擴充須核對 Console 中實際可選的機型、地區、價格、備份、停機及分割區／檔案系統擴展。現有機型與供應量為 UNKNOWN。擴充 Root 可增加直接可用空間，淨增量與擴容後 Root 可用量依實際方案及 EXT4 保留比例決定。Volume 不需為 Root 擴容增加用量。主磁碟增大後無法直接 Rescale 回較小磁碟，須另有完整還原計畫。安排在 U11 後，先驗證備份及恢復路徑，完工再核對裝置、分割表、EXT4、UUID、服務與 df。 [Hetzner Server FAQ](https://docs.hetzner.com/cloud/servers/faq/)

目前 Volume 尚有約 43.1 GiB 可用，可分批承接獲准且驗證過的冷資料。這能在確認源副本可移除後釋放 Root。Hetzner Server Backup／Snapshot 不包含附掛 Volume，長期遷移需另做獨立備份。將冷資料放在現有 Volume 的容量成本為實際新增資料及所需還原副本，不必先購買資源。 [Hetzner Volume Overview](https://docs.hetzner.com/cloud/volumes/overview/)

## Arena U11 Readiness 與 Supervisor Freeze

唯讀 `atq` 確認 root Job 7 仍在 2026-12-07 08:25，Job 8 仍在 08:41，主機時區 Asia/Taipei。未讀取排程內容或啟動工作。Root 於掃描後高於 Arena 門檻 63,045,632 B，狀態為 **ABOVE_MINIMUM，餘裕很薄**。低於 6.125 GiB 時應標記 **Arena RESOURCE_BLOCKED**。最大觀測程序個別 RSS 約 210 MiB，Chrome 有活動負載，另有多個 Codex 程序；未觀測到需即時干預的巨量 RSS 程序。單次快照無法確認 U11 執行時的資源。

Supervisor 仍為 **V0.3 PARTIAL_PASS／RESOURCE_BLOCKED／Native Agent SECURITY_BLOCKED**。原基準 131 項 PASS；本次沒有重跑測試或消耗 Developer／Reviewer 預算。沒有建立 v0.3.0 或進入 V0.4。需使用者明確選擇 APT 單檔、U11 後的具名 Copy → Verify → Switch → Cleanup 範圍，或基礎設施變更。此次沒有執行上述操作。
