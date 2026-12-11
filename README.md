# cloud-mfp — EPSON L4260 智慧事務機平台

讓一台用 USB 連接的 EPSON EcoTank L4260 多功能事務機，可以從**桌面程式、手機、同一個區域網路的其他裝置、Email、ntfy 推播、REST API 與 MCP（AI 助理）**操作列印、掃描與影印。所有元件都用 Python 3.13，跑在接印表機的那台 Windows 電腦上。

> AI Agent 請先讀 [AGENTS.md](AGENTS.md)。

## 文件地圖

| 文件 | 內容 |
|---|---|
| [AGENTS.md](AGENTS.md) | 給 AI Coding Agent：指令、程式碼地圖、必須遵守的規則、常見任務 |
| [docs/deploy.md](docs/deploy.md) | 安裝、桌面程式、區網分享、開機啟動、外部連線、AI、推播、Email、MCP、Webhook、環境變數 |
| [docs/architecture.md](docs/architecture.md) | 元件、資料流、代理協定、工作狀態機、設計決策、安全、已知限制 |
| [docs/api.md](docs/api.md) | REST／WebSocket 端點、權限、設定鍵 |
| [docs/poc-results.md](docs/poc-results.md) | 實機技術驗證紀錄 |

## 系統需求

| 項目 | 需求 |
|---|---|
| 作業系統 | Windows 10／11（64 位元） |
| 印表機 | EPSON EcoTank L4260（USB 連線，已安裝 Windows 驅動）；沒有印表機可用模擬模式 |
| 執行環境 | 下載版：不需安裝 Python；需要 Microsoft Edge WebView2（Windows 10／11 內建） |
| 從原始碼 | Python 3.13 |

## 安裝

### 方法 A：下載可執行檔（一般使用者）

1. 到 [Releases](../../releases) 下載 `CloudMFP-windows-x64.zip`。
2. 解壓縮到任意資料夾（例如 `C:\CloudMFP`）。
3. 雙擊 `CloudMFP\CloudMFP.exe`。資料存在 `%LOCALAPPDATA%\CloudMFP\data`；要指定其他位置，在捷徑加上 `--data <資料夾>`。
4. 第一次啟動會自動建立管理員身分與印表機連線，不需要輸入任何 token。

### 方法 B：從原始碼（開發者）

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\python.exe -m mfp.desktop                # 直接執行桌面程式（資料在專案的 data\）
.\scripts\build-desktop.ps1                              # 或打包成 dist\CloudMFP\CloudMFP.exe 並建立捷徑
```

沒有印表機也能試：`.\.venv\Scripts\python.exe scripts\demo.py`（模擬印表機＋伺服器，會印出登入連結），或 `python -m mfp.desktop --fake`。

伺服器與代理分開跑、雲端部署等進階方式見 [docs/deploy.md](docs/deploy.md)。

## 使用方式摘要

| 情境 | 操作 |
|---|---|
| 列印 | 主視窗「列印」分頁拖入或貼上檔案；或把檔案拖到漂浮方塊上 |
| 漂浮方塊 | 按視窗的 −（縮到最小）→ 右下角出現半透明方塊；拖檔案上去會稍微變大，放開後選彩色／黑白、單面／雙面、份數 |
| 收進背景 | 按 × → 收進右下角系統匣小圖示；右鍵小圖示選「結束」才會關閉 |
| 同網路的人使用 | 「設定 → 區域網路分享」打開開關，把共用連結、QR Code 或 6 字代碼給大家 |
| 開機自動啟動、方塊大小 | 「設定 → 桌面程式」 |
| 手機推播 | 「設定 → 手機推播」按「啟用」，用 ntfy App 掃 QR Code |

## 功能

| 類別 | 功能 |
|---|---|
| 列印 | PDF／圖片／純文字或直接輸入文字；份數、紙張、彩色／黑白、單雙面、品質、縮放、頁碼範圍；保留後放行；排程與每日／每週重複；頁面預覽；再印一次 |
| 工作追蹤 | 分「已送達印表機」與「已列印完成」兩段；缺紙、卡紙即時回報；離線時排隊、重連後自動派送 |
| 掃描 | 50–1200 dpi、彩色／灰階／黑白、PDF／PNG／JPG；多頁合成一份 PDF，完成前可預覽每一頁、旋轉、剪裁（拖曳框選或自動偵測，可還原原圖）、調整順序（拖曳或箭頭）、刪頁；自動裁邊；空白頁偵測；AI 命名、分類與摘要 |
| 影印 | 掃描後自動列印、可增強；證件正反面原尺寸印在同一張 A4 並加浮水印；色彩校正（印 80 格色塊校正頁 → 放上玻璃掃描 → 之後的彩色影印自動修正色差） |
| 設備 | 四色墨量與歷史、狀態與警示、閒置自動噴頭保養、噴嘴檢查頁 |
| 桌面程式 | 單一 `CloudMFP.exe`（內建伺服器與代理）；半透明漂浮方塊（不佔工作列、大小可調）；系統匣；開機自動啟動 |
| 區域網路 | 一個開關開放同網路的人使用；共用短連結（`/j/<代碼>`）＋ QR Code ＋ 6 字代碼，可隨時更換；也可替每個人產生專屬登入碼；未開放時其他電腦一律擋下 |
| 手機推播 | ntfy（免帳號）：警示、日報、掃描 PDF；通知上的「狀態／掃描／放行」按鈕；手機傳檔即列印 |
| Email | 寄信即列印；主旨指令（狀態、掃描、放行、列印內文、說明）；警示信；每日日報 |
| 整合 | REST API、HMAC 簽章 Webhook、MCP Server（13 個工具） |
| 帳號 | 管理員／成員權限、成員只看自己的工作、token 雜湊儲存、檔案保存期限 |

## 目錄

| 路徑 | 內容 |
|---|---|
| `mfp/server/` | 伺服器（API、資料庫、AI、推播、Email、Webhook）與網頁介面 `static/` |
| `mfp/agent/` | 邊緣代理（Windows 真機驅動、模擬印表機、連線主程式） |
| `mfp/desktop.py` | 桌面程式（視窗、漂浮方塊、系統匣、開機啟動） |
| `mfp/colorcal.py` | 影印色彩校正 |
| `mfp/mcp_server.py` | MCP Server |
| `mfp/imaging.py` `mfp/ipp.py` `mfp/models.py` `mfp/appicon.py` | 共用模組 |
| `tests/` | 自動測試（模擬印表機）與真機測試 |
| `scripts/` | 展示環境、打包、開機啟動、推播設定 |
| `poc/` | 早期技術驗證腳本 |
| `data/` | 執行資料（資料庫、token、檔案），不納入版控 |

## 測試

```powershell
.\.venv\Scripts\python.exe -m pytest -q                          # 73 項，使用模擬印表機
.\.venv\Scripts\python.exe -m pytest -m hardware -o addopts=""   # 真機：狀態與掃描
```

## 授權

[MIT](LICENSE)。EPSON、EcoTank 為 Seiko Epson Corporation 的商標；本專案與 Epson 無關。
