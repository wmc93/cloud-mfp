# REST API

用途：所有 HTTP 與 WebSocket 端點、需要的權限、請求與回應欄位、設定鍵。新增或修改 API 時同步更新本檔。伺服器啟動後，互動式 OpenAPI 文件在 `/docs`。

## 共通規則

| 項目 | 規則 |
|---|---|
| 驗證 | `Authorization: Bearer <token>`。使用者 token 前綴 `mfpu_`（`/api/*`）；裝置 token 前綴 `mfpd_`（`/agent/*`） |
| 權限欄位 | **公開**＝不需 token；**使用者**＝任何登入者；**管理員**＝`role=admin`。一般成員只看得到自己的工作與掃描 |
| 錯誤格式 | `{"detail": "<繁體中文說明>"}`；401 token 無效，403 權限不足，404 找不到，409 狀態不允許，410 檔案已過保存期限，415 檔案格式不支援，422 參數錯誤，429 嘗試太多次 |
| 區網閘門 | 非本機（不是 127.0.0.1／::1）的 HTTP 與 WebSocket 連線，在設定 `lan_enabled=false` 時一律回 403 說明頁，與 token 無關 |
| 時間 | ISO 8601，UTC |

## 裝置

| 方法 | 路徑 | 權限 | 說明 |
|---|---|---|---|
| GET | `/api/devices` | 使用者 | 裝置清單：`online`、`status`（`state`、`reasons`、四色 `ink`） |
| GET | `/api/devices/{id}` | 使用者 | 單一裝置 |
| GET | `/api/devices/{id}/ink-history?limit=` | 使用者 | 墨量變化紀錄 |
| POST | `/api/devices/{id}/maintenance?kind=keep\|nozzle` | 使用者 | 印保養色塊（`keep`）或噴嘴檢查頁（`nozzle`） |
| POST | `/api/devices/{id}/identify` | 使用者 | 閃爍辨識（USB 連線不支援，會以事件回報） |
| POST | `/api/devices` | 管理員 | 新增裝置，回傳裝置 token（只顯示一次） |

## 列印

| 方法 | 路徑 | 權限 | 說明 |
|---|---|---|---|
| POST | `/api/jobs` | 使用者 | multipart：`file`、`options`（JSON 字串）、`title`、`hold`、`not_before`（ISO 時間）、`repeat`（`none`／`daily`／`weekly`）、`device_id`。回 201 與工作物件 |
| POST | `/api/jobs/text` | 使用者 | JSON：`text`、`title`、`options`、`hold`、`not_before`、`repeat` |
| GET | `/api/jobs?state=&limit=` | 使用者 | 工作清單 |
| GET | `/api/jobs/{id}` | 使用者 | 單一工作 |
| GET | `/api/jobs/{id}/preview?page=` | 使用者 | 頁面預覽 JPEG |
| POST | `/api/jobs/{id}/release` | 使用者 | 放行 `held` 工作（其他狀態回 409） |
| POST | `/api/jobs/{id}/cancel` | 使用者 | 取消 `held`／`queued` 工作 |
| POST | `/api/jobs/{id}/reprint` | 使用者 | 用同一份檔案與選項建立新工作；檔案已過保存期限回 410 |

`options` 欄位：

| 欄位 | 值 | 預設 |
|---|---|---|
| `copies` | 1–99 | 1 |
| `color` | `true`／`false` | `true` |
| `duplex` | `one-sided`／`long-edge`／`short-edge` | `one-sided` |
| `paper` | `A4`／`A5`／`A6`／`B5`／`Letter`／`Legal` | `A4` |
| `quality` | `normal`／`high` | `normal` |
| `fit` | `fit`／`fill`／`none` | `fit` |
| `page_from`、`page_to` | 頁碼（從 1 開始） | 全部 |

工作狀態：`held` → `queued` → `sent` → `spooled` → `printing` → `printed`／`failed`；`held`、`queued` 可轉為 `canceled`。詳見 [architecture.md](architecture.md)。

支援的檔案：PDF、PNG、JPG、BMP、GIF、TIFF、WebP、TXT、MD、CSV、LOG。

## 掃描與影印

| 方法 | 路徑 | 權限 | 說明 |
|---|---|---|---|
| POST | `/api/scans` | 使用者 | JSON：`options`（`dpi` 50–1200、`mode` `color`／`gray`／`bw`、`format` `pdf`／`png`／`jpg`、`autocrop`、`source` `auto`／`epson`／`escl`）、`batch_id`（接續同一份多頁文件） |
| GET | `/api/scans` | 使用者 | 掃描收件匣（只含 `purpose=scan`；`meta.ai` 有 `title`、`category`、`date`、`summary`、`sensitive`） |
| GET | `/api/scans/{id}` | 使用者 | 單一掃描；`state` 為 `requested`／`scanning`／`completed`／`failed`，`detail` 為中文進度或錯誤說明，`edited` 表示旋轉或剪裁過（可還原） |
| GET | `/api/scans/{id}/file?format=` | 使用者 | 下載 PDF／PNG／JPG |
| GET | `/api/scans/{id}/preview` | 使用者 | 預覽 JPEG |
| POST | `/api/scans/{id}/rotate` | 使用者 | JSON：`degrees`（`90`／`180`／`270`，順時針）。直接旋轉存好的影像（無損），預覽、下載與合成 PDF 都跟著變 |
| POST | `/api/scans/{id}/crop` | 使用者 | JSON：`left`、`top`、`right`、`bottom`（0–1，佔頁面寬高的比例，與預覽圖大小無關）。直接剪裁存好的影像；寬或高小於 3% 回 422 |
| GET | `/api/scans/{id}/content-box` | 使用者 | 建議的剪裁範圍（去掉掃描器白邊）：`left`、`top`、`right`、`bottom`（0–1）、`found`（空白頁為 `false`，回傳整頁） |
| POST | `/api/scans/{id}/restore` | 使用者 | 還原成原本掃描的影像（取消所有旋轉與剪裁）；沒修改過回 409 |
| GET | `/api/batches/{batch_id}/pdf?order=` | 使用者 | 多頁合成 PDF。`order`：逗號分隔的頁面 id，照這個順序輸出、只含列出的頁；省略時照掃描順序。含不屬於這份文件的 id 回 422 |
| DELETE | `/api/scans/{id}` | 使用者 | 刪除 |
| POST | `/api/copy` | 使用者 | JSON：`copies`、`color`、`dpi`、`enhance`。掃描完成後自動建立列印工作 |
| POST | `/api/idcopy` | 使用者 | JSON：`side`（`front`／`back`）、`session_id`（背面必填，用正面回傳的值）、`watermark`、`copies`、`color` |

## 影印色彩校正

| 方法 | 路徑 | 權限 | 說明 |
|---|---|---|---|
| GET | `/api/calibration?device_id=` | 使用者 | `enabled`（設定 `copy_color_calibration`）、`profile`（`created_at`、`delta_e_before`、`delta_e_after`、`patches`；沒校正過為 `null`） |
| POST | `/api/calibration/chart` | 管理員 | 印出 A4 色塊校正頁（80 格、四角定位方塊、原尺寸），回傳列印工作 |
| POST | `/api/calibration/scan` | 管理員 | 掃描玻璃上的校正頁並計算校正，回傳掃描；完成時 `detail` 寫出色差，失敗時寫出該怎麼重放 |
| DELETE | `/api/calibration` | 管理員 | 清除校正資料 |

## 區域網路分享與使用者

| 方法 | 路徑 | 權限 | 說明 |
|---|---|---|---|
| GET | `/api/lan` | 管理員 | `enabled`、`urls`（本機的區網網址）、`listening`（伺服器是否聽 `0.0.0.0`；不知道時 `null`）、`share`（開放時：`code`、`url`、`base`、`qr` PNG data URL）、`share_user_id` |
| POST | `/api/lan/share/rotate` | 管理員 | 更換共用連結與代碼；舊連結、代碼與共用成員的 token 立即失效。回傳新的 `share` |
| GET | `/j/{code}` | 公開 | 共用連結（代碼 6 字、不分大小寫）。正確：302 轉到 `/#token=<共用成員 token>`；錯誤：404；同一 IP 10 分鐘內錯 20 次：429 |
| POST | `/api/lan/invite` | 管理員 | JSON：`name`。建立一般成員，回傳 `id`、`name`、`url`（含 token 的登入連結，只顯示一次）、`qr` |
| GET | `/api/users` | 管理員 | 使用者清單（不含 token） |
| POST | `/api/users` | 管理員 | JSON：`name`、`role`（`admin`／`member`）。回傳 token（只顯示一次） |
| DELETE | `/api/users/{id}` | 管理員 | 移除使用者，token 立即失效；不能刪自己（409） |
| GET | `/api/me` | 使用者 | 目前使用者：`id`、`name`、`role` |

## 通知、設定與其他

| 方法 | 路徑 | 權限 | 說明 |
|---|---|---|---|
| GET | `/api/events?after=&limit=` | 使用者 | 事件紀錄（`after` 為上次最後一筆的 `seq`） |
| GET | `/api/settings` | 使用者 | 所有設定（推播主題只有管理員看得到） |
| PUT | `/api/settings` | 管理員 | 部分更新；不在下表的鍵會被忽略 |
| GET | `/api/email/report` | 使用者 | 日報內容（純文字），與每天寄出的相同 |
| POST | `/api/email/report` | 管理員 | 立即把日報送到所有已設定的管道 |
| POST | `/api/email/test` | 管理員 | 送測試通知到所有已設定的管道（Email、手機推播），回傳 `sent_to` |
| POST | `/api/ntfy/setup` | 管理員 | 建立推播主題（已有就沿用）；`{"rotate": true}` 換新主題；可帶 `server` |
| GET | `/api/ntfy` | 管理員 | 推播主題與訂閱網址 |
| GET | `/api/ntfy/qr?which=notify\|command` | 管理員 | 訂閱用 QR Code（PNG） |
| GET | `/api/webhooks` | 管理員 | Webhook 清單（不含密鑰） |
| POST | `/api/webhooks` | 管理員 | JSON：`url`、`events`（`*`、`job.*`、`ink.low`…）。回傳 `secret`（只顯示一次） |
| DELETE | `/api/webhooks/{id}` | 管理員 | 刪除 Webhook |
| GET | `/healthz` | 公開 | `{"ok": true, "devices_online": <數量>}` |

### 設定鍵（`/api/settings`）

| 鍵 | 型別 | 預設 | 用途 |
|---|---|---|---|
| `maintenance_enabled` | bool | `true` | 閒置時自動噴頭保養 |
| `maintenance_days` | int | `5` | 閒置幾天後保養 |
| `hold_by_default` | bool | `false` | 新工作預設保留，需要放行才印 |
| `retention_days` | int | `30` | 檔案保存天數 |
| `ai_naming` | bool | `true` | 用 AI 替掃描命名分類 |
| `copy_color_calibration` | bool | `true` | 彩色影印套用色彩校正 |
| `lan_enabled` | bool | `false` | 允許同一個網路的其他裝置連線 |
| `float_size` | int | `84` | 桌面漂浮方塊大小（56–140，邏輯像素） |
| `scan_save_dir` | str | `""` | 桌面程式下載檔案的存放資料夾；空白＝使用者的「下載」資料夾 |
| `email_allowed_senders` | list[str] | `[]` | 允許 Email 列印與指令的寄件者 |
| `email_commands_enabled` | bool | `true` | 接受 Email 指令並回信 |
| `email_notify_to` | list[str] | `[]` | 通知與日報收件者 |
| `email_notify_events` | list[str] | `["ink.low","device.status","job.failed","scan.failed"]` | 要通知的事件 |
| `email_report_enabled` | bool | `true` | 每天寄日報 |
| `email_report_hour` | int | `8` | 日報時間（伺服器時區，0–23） |
| `ntfy_server` | str | `https://ntfy.sh` | 推播伺服器 |
| `ntfy_topic` | str | `""` | 通知主題（等同密碼） |
| `ntfy_command_topic` | str | `""` | 指令主題（等同密碼） |

## 代理端點（裝置 token）

| 方法 | 路徑 | 說明 |
|---|---|---|
| WS | `/agent/ws` | 代理連線；訊息格式見 [architecture.md](architecture.md)「代理協定」 |
| GET | `/agent/jobs/{id}/file` | 下載工作檔案 |
| POST | `/agent/scans/{id}` | 上傳掃描（multipart：`file` PNG、`dpi`、`seconds`、`source`） |
