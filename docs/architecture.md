# 架構與設計

用途：說明系統由哪些元件組成、資料怎麼流動、哪些行為是刻意設計且不能改壞。修改伺服器、代理或桌面程式的邏輯之前先讀本檔。API 細節見 [api.md](api.md)，安裝與設定見 [deploy.md](deploy.md)。

## 執行型態

| 型態 | 行程 | 說明 |
|---|---|---|
| 桌面程式（預設） | 1 個：`mfp.desktop` 或 `CloudMFP.exe` | 伺服器（uvicorn 執行緒，聽 `0.0.0.0`）、代理（另一個執行緒）、視窗（pywebview 主執行緒）全在同一個行程 |
| 分開執行 | 2 個：`mfp.server` ＋ `mfp.agent` | 伺服器可放在雲端主機，代理主動連出 WebSocket |
| MCP | 另外 1 個：`mfp.mcp_server` | 透過 REST API 操作，不直接碰資料庫 |

## 元件

| 元件 | 位置 | 責任 |
|---|---|---|
| 邊緣代理 | `mfp/agent/` | 跑在接印表機的電腦上；主動連出 WebSocket 到伺服器；讀狀態、列印、掃描、自動保養 |
| Windows 驅動 | `mfp/agent/windows.py` | IPP 狀態（WinRT `IppPrintDevice`）、GDI 列印（DEVMODE）、WIA 掃描 |
| 模擬印表機 | `mfp/agent/driver.py` `FakePrinter` | 測試與展示用，行為與真機相同（墨量、缺紙、份數、雙面） |
| 雲端伺服器 | `mfp/server/app.py` | REST API、代理 WebSocket 中樞、工作排程與派送、掃描後處理、Webhook、Email 指令與通知、日報 |
| Email 收信 | `mfp/server/emailprint.py` | IMAP 讀未讀信；附件 → 列印，主旨 → 指令（狀態、掃描、放行、列印內文、說明） |
| Email 寄信 | `mfp/server/mailer.py` | SMTP（或 `.eml` 輸出資料夾）；警示、日報、指令回覆、掃描 PDF 寄回 |
| 手機推播 | `mfp/server/ntfy.py` | ntfy（預設 ntfy.sh，免帳號）：通知主題推送警示／日報／回覆／PDF，通知附「狀態／掃描／放行」按鈕；指令主題每 5 秒輪詢 |
| 資料庫 | `mfp/server/db.py` | SQLite；token 只存 SHA-256 雜湊 |
| 掃描 AI | `mfp/server/ai.py` | Claude 視覺模型替掃描命名、分類、摘要；沒有憑證時退回時間戳記命名 |
| PWA 控制台 | `mfp/server/static/` | 手機優先的網頁（液態玻璃風格）。五個分頁：首頁（狀態與處理建議、一鍵放行、快捷操作、墨量）、列印（拖放／貼上檔案或文字）、掃描（掃描、影印、證件三合一，常用預設）、紀錄（列印工作、掃描檔案）、設定（分組摺疊） |
| 桌面程式 | `mfp/desktop.py` | pywebview（Edge WebView2）視窗；同一個行程內跑伺服器（uvicorn 執行緒，聽 `0.0.0.0`）與代理（另一個執行緒），自己用 `data/desktop.json` 的登入碼開 PWA。按 × 時攔下關閉、隱藏到系統匣（pystray 圖示，右鍵「結束」才真的關閉）；縮到最小時改顯示漂浮方塊（`static/float.html`）：無邊框、永遠在最上層、工具視窗樣式（不佔工作列），用視窗區域（`SetWindowRgn`）切圓角、分層視窗透明度做半透明；拖檔時視窗以右下角為基準放大，放開後展開列印設定，直接呼叫 `POST /api/jobs`。PyInstaller 打包成 `CloudMFP.exe`（`scripts/build-desktop.ps1`） |
| 區域網路閘門 | `mfp/server/app.py` `LanGate`、`lan_share()` | ASGI 中介層：非本機的 HTTP／WebSocket 在 `lan_enabled` 關閉時回 403。開放時提供共用短連結 `/j/<代碼>`（共用成員帳號「區網共用連結」），或用 `/api/lan/invite` 替每個人建立一般成員 |
| MCP Server | `mfp/mcp_server.py` | FastMCP 4；讓 AI 助理透過同一套 API 操作印表機 |
| 影印色彩校正 | `mfp/colorcal.py` | 校正頁產生、掃描量測、色彩修正擬合與套用（見下方專節） |
| 共用 | `mfp/imaging.py` `mfp/ipp.py` `mfp/models.py` `mfp/appicon.py` | 頁面轉換、覆蓋率、證件合成、IPP 解析、選項模型、程式圖示 |

## 資料流

```
手機 PWA / MCP / Email / API ──HTTPS──▶ 雲端伺服器 ◀──WebSocket（代理主動連出）── 邊緣代理 ──USB──▶ L4260
                                         │                                         │
                                         └─ 工作檔案：代理用 GET /agent/jobs/{id}/file 下載
                                            掃描影像：代理用 POST /agent/scans/{id} 上傳
```

## 代理協定（JSON over WebSocket，`/agent/ws`，`Authorization: Bearer <裝置 token>`）

| 方向 | type | 內容 |
|---|---|---|
| 代理 → 伺服器 | `hello` | `printer`、`recent_jobs`（重連時對帳） |
| 代理 → 伺服器 | `status` | `mfp.ipp.summarize` 的結果，每 15 秒與每次工作後 |
| 代理 → 伺服器 | `job_update` | `spooled` / `printing` / `printed` / `failed`，完成時附 `pages`、`sheets`、`coverage` |
| 代理 → 伺服器 | `scan_update` | `scanning` / `failed`（完成時改走 HTTP 上傳） |
| 代理 → 伺服器 | `event` | 保養、辨識等 |
| 伺服器 → 代理 | `config` | `maintenance_enabled`、`maintenance_days` |
| 伺服器 → 代理 | `print` / `scan` / `maintenance` / `identify` / `ping` | 指令 |

## 列印工作狀態

```
held ──放行──▶ queued ──派送──▶ sent ──▶ spooled ──▶ printing ──▶ printed
  └──取消──▶ canceled ◀──取消── queued              └──────────▶ failed
```

- 一台印表機一次只派送一個工作；`queued` 工作還要等 `not_before`。
- `spooled` 只代表資料已交給印表機；`printed` 要等 IPP `printer-state` 回到 idle（POC 3 發現 Windows 佇列的 Completed 會在缺紙時誤報）。
- 只有代理最後一則 `job_update`（含頁數與覆蓋率）可以把工作標成 `printed`。
- 每天／每週重複的工作印完後，複製出下一次的工作。
- 代理重連時：`recent_jobs` 有結果的照實更新；`sent` 退回排隊；`spooled`/`printing` 標成 `failed` 並提醒檢查出紙匣，避免重複列印。

## 掃描後處理

| purpose | 完成後 |
|---|---|
| `scan` | 判斷空白頁；AI 命名分類（可在設定關閉）；同 `batch_id` 的頁面可合成一份 PDF。網頁在「完成並下載」前顯示整份文件的頁面：旋轉（`/rotate`）與剪裁（`/crop`，比例座標）直接改存好的影像；第一次修改前把原圖另存為 `<id>.orig.png`，`/restore` 還原，刪除掃描或過期清理時一併刪除。順序與刪頁由網頁記住，下載時以 `?order=` 傳給 `batch_pdf` |
| `copy` | 彩色影印先套用色彩校正（有校正且開啟時）；依掃描解析度放到 A4，轉成列印工作 |
| `idcopy` | 正面先存著；背面完成後兩面各自套用色彩校正、自動裁切、原尺寸排在同一張 A4、加浮水印，送出列印 |
| `calibrate` | 量測色彩校正頁、計算校正並存起來；不進掃描收件匣 |

## 影印色彩校正（`mfp/colorcal.py`）

影印是「掃描 → 列印」。印出顏色已知的色塊再掃回來，就量得到這台印表機（透過掃描器看到的）把每個顏色印成什麼樣子；反過來擬合「想要印出 X，要送出什麼值」，影印前先套用，印出來就會接近原稿。

```
校正頁（80 格：16 階灰、六原色深淺、膚色天空等參考色、隨機色；四角 8 mm 黑色定位方塊）
   └─ 人工放上玻璃掃描（150 dpi）──▶ 找四角方塊 → 仿射對位（容許歪斜、偏移，倒放會自動判斷）
        └─ 每格取中央 8 mm 中位數 ──▶ 擬合：每色版一條色調曲線（灰階）＋ 3×4 色彩矩陣（全部色塊，向單位矩陣正則化）
             └─ 存成 settings 內部鍵 `_color_profile:<device_id>` ──▶ 彩色影印、證件影印前套用（Pillow point + convert matrix）
```

- 色差用 CIE76 ΔE（Lab 距離）：校正前為量到的平均色差，「預估」為擬合後的殘差。模擬印表機測試中，實際重印量測從 15.5 降到約 5。
- 找不到四角方塊、印成縮小、掃到的不像校正頁、灰階量不出差異（墨水或噴嘴問題）時，掃描標為失敗，`detail` 寫出該怎麼做。
- 黑白影印不套用；設定 `copy_color_calibration` 可整個關閉。印表機本身的驅動色彩設定不受影響。

## 通知與遠端指令的管道

所有通知走 `broadcast()`：有設定 Email 收件者就寄信，有設定 ntfy 主題就推播，兩者可並存。指令（Email 或手機推播）都轉成同一個 `MailIn` 交給 `handle_mail()`，回覆走 `deliver()`：來源是 `ntfy` 就推播，其他就寄信。`mail_followups` 的 `address` 欄位因此可能是 Email 地址或 `ntfy`。

```
手機 ntfy App ──按鈕／文字／附件──▶ 指令主題 ──每 5 秒輪詢──▶ check_ntfy ──▶ handle_mail
手機 ntfy App ◀───────────── 通知主題 ◀── push()（警示、日報、回覆、掃描 PDF）
```

- 手機推播指令不檢查寄件者，安全性靠主題名稱（隨機 24 字元）；輪詢游標存在 settings 的 `_ntfy_since`，第一次啟用時從當下開始，不處理舊訊息。

## Email 雙向

```
你 ──寄信（附件／主旨指令）──▶ 印表機信箱 ──IMAP 每分鐘──▶ handle_mail ──▶ 列印／掃描／放行／狀態
你 ◀──────────────── SMTP ──────────────── 回信確認、印完通知、掃描 PDF、警示、日報
```

- 指令只接受 `email_allowed_senders` 上的寄件者；不在清單上的信只記一筆 `email.rejected` 事件，不回信。
- 收到列印或掃描指令時，在 `mail_followups` 表記下「工作或掃描 id → 寄件者、主旨、Message-ID」；工作印完／失敗、掃描完成／失敗時回信（同一個討論串），然後刪掉這筆紀錄。開了 AI 命名時，掃描會等命名完成再寄。
- 警示：`emit()` 產生的事件若在 `email_notify_events` 裡就寄給 `email_notify_to`。`job.updated` 依狀態對應成 `job.printed`／`job.failed`；`device.status` 只在有需要處理的原因（缺紙、卡紙、墨水用盡、蓋子未關…）時寄。同一件事 30 分鐘內只寄一次。
- 日報：背景迴圈每分鐘檢查，過了 `email_report_hour` 且今天還沒寄就寄（寄過的日期存在 settings 表的內部鍵 `_report_date`）。內容：墨量（有 7 天以上歷史時估計可用天數）、24 小時用量、警示、待放行工作。
- 寄出的信都帶 `Auto-Submitted: auto-generated`；收到帶這個標頭的信不處理，避免和自動回覆互相回信。

## 安全

- 使用者與裝置用不同的 bearer token；資料庫只存雜湊，token 只在建立時顯示一次。
- 一般成員只看得到自己的工作與掃描；設定、Webhook、新增使用者與裝置需要管理員。
- Webhook 以 HMAC-SHA256 簽章（`X-MFP-Signature`）。
- Email 列印與指令只接受允許清單上的寄件者，且只收 PDF、圖片、純文字附件；不回信給清單外的地址。
- IPP 狀態不存 `printer-device-id`、`printer-uuid`（含機器序號）。
- 檔案依 `retention_days` 自動刪除（預設 30 天）。
- 桌面程式聽 `0.0.0.0`，但只有打開「區域網路分享」後其他電腦才連得進來（`LanGate`），且每個人都要自己的登入碼；區網是 HTTP，只適合信任的家用／辦公室網路。
- 桌面程式自己的登入碼與裝置 token 存在 `data/desktop.json`（和資料庫同一個資料夾，與資料庫同等保護）。
- 伺服器（單獨執行時）預設只聽 127.0.0.1；要從外面連，請放在 HTTPS 反向代理或 Tailscale / Cloudflare Tunnel 後面（見 [deploy.md](deploy.md)）。

## 規則（改程式時不能打破）

| # | 規則 | 位置 |
|---|---|---|
| 1 | 一台印表機同時只派送一個工作 | `Platform.dispatch()` |
| 2 | 只有代理最後一則 `job_update` 能把工作標成 `printed` | `Platform.on_job_update()` |
| 3 | 代理重連時，`spooled`／`printing` 的工作標成 `failed`，不重送（避免印兩次） | `Platform.on_agent_hello()` |
| 4 | token 只存 SHA-256 雜湊；明碼只在建立當下回傳一次（例外：區網共用連結的成員 token 存在 `_lan_share`，才能重新顯示） | `db.py`、`lan_share()` |
| 5 | 非本機連線在 `lan_enabled` 關閉時一律 403（HTTP 與 WebSocket） | `LanGate` |
| 6 | 設定鍵必須列在 `DEFAULT_SETTINGS`；`_` 開頭的是內部狀態，不會出現在 `GET /api/settings` | `db.py` |
| 7 | IPP 狀態不保存含序號的 `printer-device-id`、`printer-uuid` | `mfp/ipp.py` |
| 8 | 桌面程式按 × 只隱藏到系統匣；真正結束要走 `Bridge.quit()` | `mfp/desktop.py` |

## 設計決策

| 項目 | 決策 | 原因 |
|---|---|---|
| 狀態與墨量 | WinRT `IppPrintDevice` 取原始 IPP 緩衝區，再用自寫解析器 | Python 投影的型別存取器讀整數會失敗（POC 1） |
| 列印路徑 | GDI＋DEVMODE 經 Windows 佇列；頁面在代理端轉成點陣 | 印表機不接受 PDF（POC 1、3） |
| 完成判定 | 以 IPP `printer-state` 回到 idle 判定印完 | Windows 佇列的 Completed 在缺紙時也會出現（POC 3 實機案例） |
| 掃描路徑 | 預設 Epson WIA 驅動，eSCL 為備援；忙碌時重試 | 解析度可任意設定、暖機後較快（POC 2） |
| 墨水用量 | 以印表機回報值為主，自算覆蓋率為輔 | 不需要 Ghostscript（POC 1、5） |
| 連線方式 | 代理主動連出 WebSocket | 家裡不需要開連接埠 |
| 語言 | 代理、伺服器、MCP、桌面程式都用 Python 3.13 | 單一語言、共用模組 |
| 資料庫 | SQLite | 家用／小辦公室規模足夠；之後可換 PostgreSQL |
| 通知與遠端指令 | 主要用 ntfy；Email（SMTP／IMAP）為選用 | 免帳號、通知可帶按鈕、可傳檔；不需申請聊天機器人帳號 |
| AI | Claude（`claude-opus-5-5`，JSON schema 輸出）；沒有憑證時退回時間戳記命名 | 掃描命名與分類；離線也能運作 |
| 桌面程式 | pywebview（WebView2）＋同行程的伺服器與代理，PyInstaller 打包 | 沿用同一套網頁介面，不另寫原生介面；單一程式、不用開終端機 |
| 漂浮方塊外觀 | `SetWindowRgn` 切圓角＋分層視窗透明度；`WS_EX_TOOLWINDOW` 不佔工作列 | pywebview 的透明背景在 WebView2 上無效 |
| 開機啟動 | 寫入 `HKCU\...\Run\CloudMFP` | 不需要管理員權限，設定頁可直接開關 |
| 區域網路分享 | 伺服器聽 `0.0.0.0`，`LanGate` 依設定放行；共用短連結＋代碼，或每人專屬登入碼 | 預設安全（未開放時擋下），開放時不用分享管理員 token |
| 影印色彩校正 | 80 格色塊＋四角定位，每色版色調曲線＋3×4 色彩矩陣；純 Pillow | 不需要色度計或 numpy；只影響影印，不改一般列印 |
| 網頁介面 | 液態玻璃風格（CSS `backdrop-filter`，不支援時改實色）；5 個分頁 | 手機優先、常用操作一鍵完成 |

## 已知限制

- USB 連線時無法使用 IPP Identify-Printer（閃爍辨識）；改用 Wi-Fi 後可加。
- 相片紙材、無邊界列印的 DEVMODE 設定依驅動而定，目前透過 GDI 只保證紙張、色彩、雙面、品質、份數。
- MFP 有未完成的列印工作（例如缺紙）時，WIA 會回報忙碌、無法掃描；代理會重試 3 次後回報清楚的錯誤。
- Office 檔（Word、Excel）需要先轉成 PDF。
