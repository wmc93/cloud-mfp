# AGENTS.md — 給 AI Coding Agent 的工作指南

本檔是 AI Agent（Claude Code、Codex、Cursor 等）在這個儲存庫工作時的入口。先讀完本檔，再依「文件地圖」打開需要的文件。

## 1. 專案一句話

讓一台 USB 連接的 EPSON EcoTank L4260 多功能事務機，可以從手機、桌面程式、區域網路、Email、ntfy 推播、REST API 與 MCP 操作列印、掃描、影印。全部用 Python 3.13，跑在接印表機的那台 Windows 電腦上。

## 2. 文件地圖

| 檔案 | 內容 | 什麼時候讀 |
|---|---|---|
| `AGENTS.md`（本檔） | 指令、慣例、規則、常見任務 | 每次開始工作 |
| `README.md` | 功能總覽、安裝方式 | 需要對外說明時 |
| `docs/architecture.md` | 元件、資料流、代理協定、狀態機、設計決策、規則、已知限制 | 改任何伺服器、代理或桌面程式邏輯之前 |
| `docs/api.md` | 所有 HTTP／WebSocket 端點、權限、設定鍵 | 新增或修改 API、前端呼叫 API 時 |
| `docs/deploy.md` | 安裝、桌面程式、區網、開機啟動、外部連線、AI、推播、Email、MCP、Webhook、環境變數 | 部署、設定整合、找環境變數時 |
| `docs/poc-results.md` | 實機技術驗證紀錄（歷史資料） | 碰 IPP、WIA、GDI 列印的底層行為時 |

## 3. 環境與指令

作業系統：Windows 10／11（真機驅動用到 WinRT、WIA、GDI）。測試與模擬印表機不需要真機。Shell 範例為 PowerShell。

| 目的 | 指令 |
|---|---|
| 建立環境 | `py -3.13 -m venv .venv` 然後 `.\.venv\Scripts\python.exe -m pip install -e ".[dev]"` |
| 全部測試（模擬印表機，約 90 秒） | `.\.venv\Scripts\python.exe -m pytest -q` |
| 單一檔案測試 | `.\.venv\Scripts\python.exe -m pytest -q tests\test_lan.py` |
| 真機測試（需要接上 L4260） | `.\.venv\Scripts\python.exe -m pytest -m hardware -o addopts=""` |
| 展示環境（模擬印表機＋伺服器，印出登入連結） | `.\.venv\Scripts\python.exe scripts\demo.py --port 8090` |
| 桌面程式（原始碼） | `.\.venv\Scripts\python.exe -m mfp.desktop --fake --data <暫存資料夾> --port 8095` |
| 打包桌面程式 | `.\scripts\build-desktop.ps1 -NoShortcut` → `dist\CloudMFP\CloudMFP.exe` |
| 伺服器（單獨） | `.\.venv\Scripts\python.exe -m mfp.server --data data run` |
| 代理（單獨） | `$env:MFP_DEVICE_TOKEN='<裝置 token>'; .\.venv\Scripts\python.exe -m mfp.agent --server http://127.0.0.1:8080` |

完成任何程式修改後，至少跑一次全部測試。改到 `mfp/server/static/` 的介面時，用 `scripts/demo.py` 開起來實際看過。

## 4. 程式碼地圖

| 路徑 | 職責 |
|---|---|
| `mfp/server/app.py` | FastAPI：所有 REST 路由、代理 WebSocket 中樞、工作派送、掃描後處理、通知、`LanGate` 區網閘門 |
| `mfp/server/db.py` | SQLite 結構、`DEFAULT_SETTINGS`、token 雜湊、內部狀態 `state()` |
| `mfp/server/static/` | 網頁介面（PWA）：`index.html`、`app.js`、`style.css`、`float.html`（桌面漂浮方塊）、`sw.js`（快取） |
| `mfp/server/ai.py` | Claude 掃描命名（可停用） |
| `mfp/server/ntfy.py` `mailer.py` `emailprint.py` `webhooks.py` | 推播、寄信、收信指令、Webhook |
| `mfp/agent/runner.py` | 代理主迴圈：WebSocket 連線、列印、掃描、狀態回報、自動保養 |
| `mfp/agent/windows.py` | 真機驅動：WinRT IPP 狀態、GDI 列印、WIA 掃描 |
| `mfp/agent/driver.py` | `PrinterDriver` 介面與 `FakePrinter` 模擬印表機 |
| `mfp/desktop.py` | 桌面程式：pywebview 視窗、漂浮方塊、系統匣、開機啟動、內建伺服器與代理 |
| `mfp/colorcal.py` | 影印色彩校正：校正頁、量測、擬合、套用 |
| `mfp/imaging.py` `mfp/ipp.py` `mfp/models.py` `mfp/appicon.py` | 頁面轉換、IPP 解析、Pydantic 選項模型、程式圖示 |
| `mfp/mcp_server.py` | MCP Server（FastMCP） |
| `tests/` | `conftest.py` 的 `stack` fixture 啟動真的 HTTP 伺服器＋代理＋`FakePrinter` |
| `scripts/` | `demo.py`、`build-desktop.ps1`、`install-autostart.ps1`、`setup-ntfy.py`、`make_icon.py` |
| `poc/` | 早期技術驗證腳本（不屬於產品程式碼） |

## 5. 必須遵守的規則

1. **不要提交 `data/`**：裡面有 SQLite 資料庫、token、推播主題（等同密碼）、掃描檔。`.gitignore` 已排除，不要強制加入。
2. **不要在程式碼、文件、測試、log 中寫入真實 token**：使用者 token 前綴 `mfpu_`，裝置 token 前綴 `mfpd_`，推播主題前綴 `mfp-notify-`、`mfp-cmd-`。資料庫只存 token 的 SHA-256 雜湊。
3. **新增設定鍵**：必須加進 `mfp/server/db.py` 的 `DEFAULT_SETTINGS`，否則 `PUT /api/settings` 會靜默忽略該鍵。內部狀態（不讓使用者改）用 `db.state("名稱", 值)`，實際存成 `_名稱`。
4. **權限**：管理員限定的路由用 `Depends(admin_auth)`；一般成員只能看到自己的工作與掃描（`own_job`、`own_scan`）。
5. **工作狀態只能照狀態機前進**（見 `docs/architecture.md`）。只有代理最後一則 `job_update` 可以把工作標成 `printed`。
6. **改了 `mfp/server/static/` 任何檔案**：把 `sw.js` 的 `SHELL` 版本號加一（例如 `mfp-shell-v6` → `v7`），否則手機會一直用舊快取。
7. **檔案編碼一律 UTF-8**。Windows PowerShell 5.1 讀取沒有 BOM 的 `.ps1` 時會把中文當成 ANSI，所以含中文的 `.ps1` 要存成 UTF-8 **含 BOM**；其他檔案不要加 BOM（`manifest.webmanifest`、`sw.js` 加了 BOM 會出錯）。
8. **介面文字用繁體中文**，程式識別名稱與程式碼註解用英文。
9. **區網安全**：非本機連線一律經過 `LanGate`；新的公開路由（不需 token）要確認在 `lan_enabled` 關閉時也安全。
10. **改完功能要同步更新文件**：API 變動改 `docs/api.md`，行為或設計改 `docs/architecture.md`，安裝與設定改 `docs/deploy.md`，功能清單改 `README.md`。

## 6. 常見任務

### 新增一個 REST 端點
1. 在 `mfp/server/app.py` 的 `create_app()` 內加路由；請求模型放在檔案上方的 `# request models` 區。
2. 依權限選 `Depends(user_auth)` 或 `Depends(admin_auth)`。錯誤用 `HTTPException(狀態碼, "中文說明")`。
3. 在 `tests/` 加測試：用 `stack` fixture（真的伺服器＋代理）或 `starlette.testclient.TestClient`（見 `tests/test_lan.py`）。
4. 在 `docs/api.md` 對應的表格加一列。

### 修改網頁介面
1. 改 `mfp/server/static/index.html`、`app.js`、`style.css`。
2. 把 `sw.js` 的 `SHELL` 版本號加一。
3. `scripts/demo.py` 開起來實際操作；深色模式與 `prefers-reduced-transparency` 也要看。

### 修改桌面程式
1. 視窗邏輯在 `mfp/desktop.py` 的 `Bridge`；頁面呼叫 Python 用 `window.pywebview.api.<方法>()`，`_` 開頭的屬性不會暴露給頁面。
2. 漂浮方塊的外觀在 `static/float.html`；圓角與半透明靠 Win32（`shape_window`），不是 CSS 透明。
3. 驗證：寫一個小腳本呼叫 `desktop.run_windows(..., on_start=函式)`，在 `on_start` 裡操作 `bridge` 並檢查視窗狀態；結束時呼叫 `bridge.quit()`（按 × 只會收進系統匣，不會結束）。
4. 打包：`.\scripts\build-desktop.ps1 -NoShortcut`。新增的動態匯入要在腳本加 `--hidden-import`。

### 新增一種掃描後處理
在 `Platform.on_scan_uploaded()` 依 `scan["purpose"]` 分派；掃描收件匣只顯示 `purpose='scan'`，其他用途不會出現在收件匣。

## 7. 已知的坑

| 情況 | 說明 |
|---|---|
| Windows 佇列顯示 Completed | 只代表資料送到印表機，不代表已印出；完成要看 IPP `printer-state` 回到 idle |
| WIA 回報裝置忙碌（0x80210006） | 印表機有未完成工作（例如缺紙）時無法掃描；代理會重試 3 次 |
| WinRT 整數屬性 | Python 投影的型別存取器對整數會失敗，所以 IPP 走原始緩衝區＋自寫解析器 `mfp/ipp.py` |
| pywebview 透明背景 | 在 WebView2 上無效；漂浮方塊改用 `SetWindowRgn`＋分層視窗透明度 |
| 桌面程式裡的下載 | WebView2 無法儲存 blob 下載；`app.js` 的 `download()` 在桌面程式裡改呼叫 `pywebview.api.save_download()`，由 Python 存進 `scan_save_dir`。新增下載按鈕時一律走 `download()` |
| 高 DPI | pywebview 的 `x`、`y`、`width`、`height` 是邏輯像素；`webview.screens` 回傳的是實體像素 |
| PyInstaller 輸出到 stderr | 在 PowerShell 5.1 不能用 `$ErrorActionPreference='Stop'`，要檢查 `$LASTEXITCODE` |
