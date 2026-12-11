# 安裝、部署與整合

用途：從安裝到各種整合（桌面程式、區網、開機啟動、外部連線、AI、推播、Email、MCP、Webhook）的操作步驟與設定值。指令以 PowerShell、在專案根目錄執行為準；`<專案路徑>` 代表你 clone 的位置。環境變數總表在最後一節。

## 1. 安裝

只想使用、不想裝 Python：到 GitHub Releases 下載 `CloudMFP-windows-x64.zip`，解壓縮後執行 `CloudMFP.exe`，可以跳過本節與下一節的打包步驟。

```powershell
cd <專案路徑>
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
```

## 2. 桌面程式（建議）

一個程式包辦全部：伺服器、印表機代理、操作畫面都在同一個視窗裡，不用開終端機、不用開瀏覽器、不用管 token。

```powershell
.\scripts\build-desktop.ps1        # 打包成 dist\CloudMFP\CloudMFP.exe，並在桌面與開始功能表建立「雲端事務機」捷徑
```

或不打包、直接從原始碼執行：`.\.venv\Scripts\pythonw.exe -m mfp.desktop`（選項：`--data`、`--port`、`--printer`、`--fake`、`--float`）。

- **縮成漂浮方塊**：把視窗縮到最小（或按右上角「縮成方塊」），會變成螢幕右下角一個半透明、永遠在最上層的小方塊。把檔案拖到方塊上，方塊會稍微變大，放開後跳出列印設定（彩色／黑白、單面／雙面、份數），按「列印」就送出。雙擊方塊回到完整視窗。方塊不會出現在下方工作列（工具視窗樣式）。
- **按 ×**：不會結束，而是收進右下角通知區（系統匣）的小圖示，伺服器與印表機照常運作。點小圖示叫回視窗；右鍵選單有「開啟雲端事務機」「縮成漂浮方塊」「結束」，要真的關閉程式請選「結束」。第一次按 × 會跳一則通知提醒。
- **資料**：從原始碼執行時預設用專案的 `data\`，`build-desktop.ps1` 建立的捷徑也指向這裡；直接執行下載的 `CloudMFP.exe` 時預設是 `%LOCALAPPDATA%\CloudMFP\data`。都可以用 `--data` 指定。程式第一次啟動會在 `data\desktop.json` 存自己的登入碼與裝置 token；如果裝置 token 不在裡面，會替第一台印表機換一組新的，舊的裝置 token（例如 `first-run-tokens.txt` 裡的）就失效，另外啟動的代理會被斷線——桌面程式已經內建代理，不需要再另外跑。
- **設定 → 桌面程式**（只在桌面程式裡出現）：「開機時自動啟動」開關（寫入目前使用者的 `HKCU\Software\Microsoft\Windows\CurrentVersion\Run\CloudMFP`，不需管理員權限，開機後直接以漂浮方塊出現）；「漂浮方塊大小」滑桿（56–140，設定 `float_size`，拖動後方塊立即改變、右下角位置不動）；「掃描檔儲存位置」（設定 `scan_save_dir`，空白＝「下載」資料夾；選的資料夾不存在時自動改存「下載」並在設定頁提示）。
- **下載檔案**：桌面程式裡按「下載 PDF」等按鈕時，由程式直接把檔案存進「掃描檔儲存位置」（同名不覆蓋，自動加「 (2)」），提示框附「開啟」按鈕。原因：pywebview 內的 WebView2 無法儲存網頁產生的 blob 下載。
- **同時只能開一個**：連接埠 8080 被占用時會跳出提示。
- 需要 Microsoft Edge WebView2 執行階段（Windows 10／11 內建）。
- 紀錄檔：`data\desktop.log`。

## 3. 讓同一個網路的人使用

桌面程式的「設定 → 區域網路分享」：

1. 打開「允許同一個網路的人使用」。第一次開放時 Windows 防火牆可能會詢問，勾「私人網路」後允許。
2. 畫面上會出現**大家共用的連結**（例如 `http://192.168.1.23:8080/j/K7M2QX`）、它的 QR Code，以及 6 個字的**代碼**。同網路的人掃 QR Code、點連結，或打開 `http://192.168.1.23:8080` 在登入畫面輸入代碼，就直接進來（身分是一般成員，不能改設定）。連結外流時按「更換連結與代碼」，舊的連結、代碼與已登入的共用身分立刻失效。
3. 想分開管理：展開「替每個人產生專屬登入碼」，輸入名字產生個人 QR Code（只顯示一次），之後可在「已加入的人」個別移除。

代碼用不易混淆的 32 個字元（沒有 0/O/1/I），同一個 IP 10 分鐘內錯 20 次就暫停。共用連結的登入碼以明碼存在資料庫的 settings 內部鍵 `_lan_share`（才能隨時重新顯示），權限只有一般成員。

運作方式：桌面程式聽 `0.0.0.0:8080`，但伺服器的 `LanGate` 只放行本機連線，除非設定 `lan_enabled` 打開；關掉時其他電腦連進來只會看到「還沒開放」說明頁（WebSocket 也一律拒絕）。區網連線是 HTTP，請只在自己家或辦公室的網路開啟，公共 Wi-Fi 不要開。

## 4. 進階：伺服器與代理分開跑

```powershell
.\.venv\Scripts\python.exe -m mfp.server --data data init      # 印出管理員 token 與裝置 token（只顯示一次）
.\.venv\Scripts\python.exe -m mfp.server --data data run --port 8080
```

另開一個視窗啟動代理（裝置 token 用環境變數傳入，不要寫進指令稿）：

```powershell
$env:MFP_DEVICE_TOKEN = '<裝置 token>'
.\.venv\Scripts\python.exe -m mfp.agent --server http://127.0.0.1:8080
```

手機或電腦打開 <http://127.0.0.1:8080>，輸入管理員 token 登入。也可以把 `http://<伺服器>/#token=<token>` 做成 QR Code 給家人掃描，打開後 token 會存進瀏覽器並從網址移除。

伺服器分開跑時要讓區網連線，用 `run --host 0.0.0.0` 啟動，再到設定打開「區域網路分享」。

## 5. 開機自動啟動

```powershell
powershell -ExecutionPolicy Bypass -File scripts\install-autostart.ps1
```

最簡單是在桌面程式的「設定 → 桌面程式」打開「開機時自動啟動」；這支指令稿寫的是同一個登錄項目（`HKCU\...\Run\CloudMFP`），開機後直接以漂浮方塊出現（有打包就用 `CloudMFP.exe`，否則用原始碼）。舊版的排程工作（「CloudMFP Server」「CloudMFP Agent」「CloudMFP Desktop」）會一併移除。移除：`scripts\install-autostart.ps1 -Remove`。

## 6. 從外面（網際網路）連線

伺服器預設只聽本機。建議擇一：

- **Tailscale**：家人手機裝 Tailscale，連 `http://<這台電腦的 Tailscale 名稱>:8080`，不需開任何連接埠。
- **Cloudflare Tunnel**：`cloudflared tunnel --url http://127.0.0.1:8080`，取得 HTTPS 網址。
- **雲端主機**：把伺服器部署到 VPS（`--host 0.0.0.0`，前面放 Caddy / Nginx 的 HTTPS），代理用 `--server https://<網域>` 連過去；代理本來就是主動連出，不需要家裡開連接埠。

不要把 8080 直接暴露在網際網路上而不加 HTTPS。

## 7. AI 掃描命名

伺服器啟動前設定 Claude API 憑證（`ANTHROPIC_API_KEY`，或已用 `ant auth login` 登入）。預設模型 `claude-opus-5-5`，可用 `MFP_AI_MODEL` 改。沒有憑證時掃描照常完成，只是用時間當檔名。設定頁可以關閉這個功能。

## 8. 手機推播（ntfy，推薦，免帳號）

[ntfy](https://ntfy.sh) 是免費的推播服務，不用註冊帳號。手機裝 ntfy App（Android 從 Google Play 或 F-Droid 安裝，iPhone 從 App Store 安裝），訂閱主題就能收通知。

在伺服器電腦上執行一次（不需要管理員 token）：

```powershell
.\.venv\Scripts\python.exe scripts\setup-ntfy.py --data data
```

這個指令會：

- 在資料庫建立兩個隨機的祕密主題
- 產生兩張 QR Code：`data\ntfy-notify-qr.png`、`data\ntfy-command-qr.png`
- 送出一則歡迎推播

也可以在網頁設定頁按「啟用手機推播」，效果相同，頁面上也會顯示 QR Code。

| 主題 | 方向 | 用途 | 要不要訂閱 |
|---|---|---|---|
| 通知主題 `mfp-notify-…` | 伺服器 → 手機 | 警示、日報、指令回覆、掃描 PDF | 一定要 |
| 指令主題 `mfp-cmd-…` | 手機 → 伺服器 | 輸入指令、傳檔案列印 | 選用，可設為靜音 |

**訂閱方式**：ntfy App 右下角「＋」，主題名稱貼上（或用手機相機掃 QR Code 開網址，再按「Subscribe」）。

**使用方式**：

- **通知上的按鈕**：每則通知下方都有「狀態」「掃描」「放行」三個按鈕，一按就執行，不必訂閱指令主題。
- **在指令主題發送文字**：`狀態`、`掃描`、`掃描 300 灰階`、`放行`、`列印 要印的文字`、`說明`。
- **在指令主題附加 PDF、圖片或文字檔**：會直接列印，印完通知你。
- **回應時間**：伺服器每 5 秒讀一次指令主題。

**注意事項**：

- 主題名稱就是密碼，任何知道名稱的人都能看到通知、下指令。外洩時執行 `setup-ntfy.py --rotate`，或在設定頁按「更換主題」，再重新訂閱。
- 一般成員在 API 看不到主題名稱。
- 通知內容會經過 ntfy.sh 的伺服器。介意的話可以自架 ntfy，再用 `--server https://你的主機` 指定。
- ntfy.sh 的附件上限 15 MB，3 小時後過期。掃描 PDF 收到後請另存。

## 9. Email（選用：通知、日報、Email 指令）

Email 是選用的管道（主要管道是上一節的手機推播）：印表機主動寄警示與日報給你，你寄信給印表機就能列印、查狀態、掃描、放行。建議開一個專用信箱（例如 Gmail，開兩步驟驗證後建立「應用程式密碼」）。

```powershell
# 寄信（通知、日報、回信、掃描寄回）
$env:MFP_SMTP_HOST = 'smtp.gmail.com'
$env:MFP_SMTP_PORT = '465'            # 465 = SSL；587 = STARTTLS
$env:MFP_SMTP_USER = 'my-printer@gmail.com'
$env:MFP_SMTP_PASSWORD = '<應用程式密碼>'
# 收信（Email 列印與指令）
$env:MFP_IMAP_HOST = 'imap.gmail.com'
$env:MFP_IMAP_USER = 'my-printer@gmail.com'
$env:MFP_IMAP_PASSWORD = '<應用程式密碼>'
```

只想收通知不想用指令時，可以只設 SMTP。開發時設 `MFP_MAIL_OUTBOX=<資料夾>`，信件會存成 `.eml` 而不寄出。

設定頁（管理員）：

| 欄位 | 用途 |
|---|---|
| 允許 Email 列印與指令的寄件者 | 只有這些地址寄來的信會被處理；其他一律忽略、不回信 |
| 接受 Email 指令並回信 | 關掉後只列印附件，不回信 |
| 通知收件者 | 警示與日報寄給誰 |
| 要寄信通知的事件 | 預設：墨水偏低、缺紙／卡紙、列印失敗、掃描失敗；同一件事 30 分鐘內只寄一次 |
| 每天寄日報、寄送時間 | 預設每天 8 點（伺服器所在時區） |

設好後按「寄測試信」確認。

Email 指令（寄到印表機信箱，主旨第一個詞，回覆信的 `Re:` 會自動略過）：

| 主旨 | 動作 |
|---|---|
| （附上 PDF／圖片／文字檔） | 列印附件；先回信確認收到，印完再回信通知 |
| `列印` | 把信件內文當成文字列印（引用的舊信與簽名不印） |
| `狀態` | 回覆狀態、墨量、進行中與等待放行的工作 |
| `掃描`、`掃描 300 灰階` | 掃描玻璃上的文件，把 PDF 寄回（可加 dpi 與 灰階／黑白） |
| `放行` | 放行所有等待放行的工作 |
| `說明` 或其他主旨 | 回覆指令說明 |

安全：寄件者欄位可以偽造，請用會檢查 SPF/DKIM/DMARC 的信箱服務，並只把自己與家人加入允許清單。帶有 `Auto-Submitted` 標頭的自動回覆一律不處理，避免兩個機器人互相回信。

## 10. MCP Server（讓 Claude 操作印表機）

Claude Desktop 的 `claude_desktop_config.json`：

```json
{
  "mcpServers": {
    "epson-l4260": {
      "command": "<專案路徑>\\.venv\\Scripts\\python.exe",
      "args": ["-m", "mfp.mcp_server"],
      "cwd": "<專案路徑>",
      "env": { "MFP_SERVER": "http://127.0.0.1:8080", "MFP_API_TOKEN": "<使用者 token>" }
    }
  }
}
```

Claude Code：

```powershell
claude mcp add epson-l4260 -e MFP_SERVER=http://127.0.0.1:8080 -e MFP_API_TOKEN=<使用者 token> -- <專案路徑>\.venv\Scripts\python.exe -m mfp.mcp_server
```

HTTP 模式（端點 `/mcp`）：`python -m mfp.mcp_server --http --port 8765`。

工具：`printer_status`、`print_file`、`print_text`、`list_jobs`、`get_job`、`release_job`、`cancel_job`、`scan_document`、`list_scans`、`copy_document`、`printer_maintenance`、`ink_history`、`daily_report`（共 13 個）。

## 11. Webhook

在設定頁新增網址與事件（`*`、`job.*`、`ink.low`…）。每次呼叫帶：

- `X-MFP-Event`：事件名稱
- `X-MFP-Signature`：`sha256=` + HMAC-SHA256(新增時顯示的密鑰, 原始內容)

## 12. 測試

```powershell
.\.venv\Scripts\python.exe -m pytest                 # 單元 + 端到端（模擬印表機）
.\.venv\Scripts\python.exe -m pytest -m hardware -o addopts=""        # 真機：狀態與掃描
$env:MFP_HW_PRINT = '1'; .\.venv\Scripts\python.exe -m pytest -m hardware -o addopts=""   # 加上實際列印一張保養頁
.\.venv\Scripts\python.exe scripts\demo.py           # 模擬印表機的展示環境（印出登入連結）
```

## 13. 環境變數總表

全部選用；沒設時用右欄預設值。密碼類的值不要寫進指令稿或版控，用使用者層級環境變數或執行前設定。

| 變數 | 使用者 | 用途 | 預設 |
|---|---|---|---|
| `MFP_DATA_DIR` | 伺服器、桌面程式 | 資料資料夾 | 伺服器：`data`；桌面程式：原始碼為專案 `data`，exe 為 `%LOCALAPPDATA%\CloudMFP\data` |
| `MFP_PORT` | 桌面程式 | 監聽連接埠 | `8080` |
| `MFP_PRINTER` | 代理、桌面程式 | Windows 印表機名稱 | 自動偵測 |
| `MFP_SERVER` | 代理、MCP | 伺服器網址 | `http://127.0.0.1:8080` |
| `MFP_DEVICE_TOKEN` | 代理、桌面程式 | 裝置 token（`mfpd_…`）；桌面程式有 `data\desktop.json` 時不需要 | — |
| `MFP_AGENT_STATE` | 代理 | 代理狀態檔 | `data/agent-state.json` |
| `MFP_API_TOKEN` | MCP | 使用者 token（`mfpu_…`） | — |
| `ANTHROPIC_API_KEY` | 伺服器 | Claude API 憑證（或用 `ant auth login`） | — |
| `MFP_AI_MODEL` | 伺服器 | AI 命名模型 | `claude-opus-5-5` |
| `MFP_AI_DISABLED` | 伺服器 | 設為 `1` 停用 AI 命名 | — |
| `MFP_SMTP_HOST` `MFP_SMTP_PORT` `MFP_SMTP_USER` `MFP_SMTP_PASSWORD` `MFP_SMTP_FROM` | 伺服器 | 寄信 | 連接埠 `465` |
| `MFP_IMAP_HOST` `MFP_IMAP_USER` `MFP_IMAP_PASSWORD` `MFP_IMAP_FOLDER` | 伺服器 | 收信（Email 列印與指令） | 資料夾 `INBOX` |
| `MFP_MAIL_OUTBOX` | 伺服器 | 開發用：信件存成 `.eml` 不寄出 | — |
| `MFP_HW_PRINT` | 真機測試 | 設為 `1` 時真機測試會實際列印一張 | — |

命令列選項：`python -m mfp.desktop --help`、`python -m mfp.server --help`、`python -m mfp.agent --help`。
