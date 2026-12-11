# POC 技術驗證結果

用途：開發初期在真機上驗證底層技術的紀錄（歷史資料，不會隨程式更新）。目前的實作以 [architecture.md](architecture.md) 為準；本檔說明「為什麼這樣做」，碰 IPP、WIA、GDI 列印的底層行為時參考。腳本在 `poc/`，輸出檔（`poc/out/`）不納入版控。

測試日期：2026-12-08　測試機：EPSON L4260 Series（USB 連線，韌體 05.16.XJ05Q2）　主機：Windows 11（build 26300）

| # | 驗證項目 | 結果 | 腳本 |
|---|---|---|---|
| 1 | 透過 IPP 讀取狀態與墨量 | 通過 | `poc/01_ipp_attributes.ps1`、`poc/ipp_parse.py` |
| 2 | 程式化掃描 | 通過 | `poc/02_wia_scan.ps1`、`poc/scan_stats.ps1` |
| 3 | 程式化列印（PrintTicket + 工作追蹤） | 通過（已實際列印 1 張）；實體完成偵測待下次列印驗證 | `poc/03_print_test.ps1` |
| 4 | Wi-Fi 直連 IPP / eSCL 比較 | 未進行（印表機尚未連上 Wi-Fi） | — |
| 5 | 墨水覆蓋率計算 | 通過（不需 Ghostscript） | `poc/03_print_test.ps1 -DryRun` |
| 6 | 面板掃描鍵事件 | 未進行（需要現場按鍵） | — |
| 7 | 噴嘴檢查頁 AI 判讀 | 未進行（需要先列印） | — |
| 8 | EPSON Utility 介面讀取廢墨計數 | 未進行 | — |

## 1. IPP 屬性（IPP over USB）

- 方法：WinRT `Windows.Devices.Printers.IppPrintDevice.FromPrinterName()`，透過 Windows 的 IPP Class Driver 對 USB 上的印表機發 Get-Printer-Attributes。不需網路、不需原廠驅動。
- `GetPrinterAttributesAsBuffer(['all','media-col-database'])` 取回 73 KB、111 個屬性。回傳緩衝區直接從屬性群組（tag `0x04`）開始，沒有 IPP 標頭；`ipp_parse.py` 兩種格式都能解析。
- PowerShell 5.1 會把 `IBuffer` 當成 `__ComObject`，需要用反射呼叫 `WindowsRuntimeBufferExtensions.ToArray` 才能轉成 byte[]。

平台會用到的屬性：

| 屬性 | 實測值 | 用途 |
|---|---|---|
| `marker-names` / `marker-levels` | Black/Cyan/Magenta/Yellow = 98/99/99/99（%） | 墨量儀表板、補墨提醒 |
| `marker-low-levels` | 15/15/15/15 | 低墨門檻 |
| `printer-state` / `printer-state-reasons` | 3（idle）/ none | 即時狀態 |
| `printer-alert-description` | idle | 錯誤與警示 |
| `printer-input-tray` | Rear Auto Sheet Feeder，A4 | 進紙匣 |
| `printer-output-tray` | Face-up Tray，容量 30 張 | 出紙匣 |
| `media-ready` / `media-col-ready` | A4、普通紙，有邊界 / 無邊界 | 目前紙張 |
| `media-col-database` | 236 組紙張組合 | 紙張選單 |
| `printer-resolution-supported` | 360×360、720×720、1440×720、360×720 dpi | 品質選項 |
| `sides-supported` | 單面、長邊、短邊 | 雙面 |
| `print-color-mode-supported` | color、monochrome、auto-monochrome、process-monochrome、auto | 色彩 |
| `document-format-supported` | octet-stream、PWG Raster、URF、JPEG、ESC/P-R | **不接受 PDF** |
| `identify-actions-supported` | flash | 讓指定機器閃爍面板（多機辨識） |
| `operations-supported` | 2,4,5,6,8,9,10,11,59,60 | Print-Job、Validate-Job、Create-Job、Send-Document、Cancel-Job、Get-Job(s)、Get-Printer-Attributes、Close-Job、Identify-Printer |
| `printer-current-time` | 印表機時鐘（UTC） | 時間校正 |
| `printer-up-time` | 開機秒數 | 健康監控 |
| `mopria-certified` / `ipp-features-supported` | 2.0 / wfds-print-1.0、airprint-1.8 | 相容性 |

設計影響：

1. **墨量可直接讀取**，墨水預估改成「以印表機回報值為主，覆蓋率估算為輔」，手機拍照校正降為選配。
2. **印表機不接受 PDF**。列印路徑改為：雲端把文件轉成 PDF → 邊緣代理交給 Windows 驅動（XPS 列印路徑）列印；日後走網路 IPP 時，由代理把每頁轉成 JPEG 或 PWG Raster。
3. 印表機自帶網頁伺服器（`printer-supply-info-uri` 指向 `http://localhost/PRESENTATION/HTML/TOP/PRTINFO.HTML`），USB 連線時無法直接存取；改用 Wi-Fi 後可再評估。
4. `printer-device-id` 與 `printer-uuid` 含機器序號，平台存放與顯示時需遮蔽。

## 2. 掃描（WIA 2.0）

Windows 提供兩條掃描路徑，兩者都能完整掃 A4（8.5 × 11.7 吋）：

| 路徑 | 裝置 | 解析度 | 其他控制 |
|---|---|---|---|
| Epson WIA 驅動 | `\\.\Usbscan0` | 50–1200 dpi 任意值 | 亮度、對比、旋轉、門檻 |
| Microsoft eSCL（IPP-USB） | `SWD\EsclUsb\…` | 100 / 200 / 300 / 600 / 1200 dpi | 支援 JPEG 壓縮 |

實測（空白玻璃，全幅 A4）：

| 路徑 | 模式 | 尺寸（px） | 耗時 | 檔案 |
|---|---|---|---|---|
| Epson | 150 dpi 彩色 | 1275 × 1755 | 23.9 s（含燈管暖機） | 2.4 MB PNG |
| eSCL | 200 dpi 彩色 | 1700 × 2340 | 25.1 s | 84 KB PNG |
| Epson | 300 dpi 灰階 | 2550 × 3510 | 10.6 s | 3.7 MB PNG |

注意事項：

- eSCL 裝置在 WIA 的 `Type` 是 65535 而不是 1，要用 DeviceID 篩選。
- WIA 屬性要用 `Properties.Item("<ID>")` 設定；驅動會忽略要求的 PNG 格式而回傳 BMP，改用 System.Drawing 轉檔。
- 掃描結果平均亮度 252–255，確認是空白玻璃，影像正常。

設計影響：預設用 Epson 驅動路徑（解析度可任意調、暖機後較快）；eSCL 路徑作為不裝原廠驅動時的備援，也和日後 Wi-Fi 直連使用同一套協定。

## 3 + 5. 列印與覆蓋率

- 測試頁用 WPF `DrawingVisual` 繪製，以 `System.Printing` 的 PrintTicket 指定 A4、普通紙、單／雙面、色彩、品質，經 `XpsDocumentWriter` 送到 Windows 佇列，再輪詢 `GetPrintJobInfoCollection()` 追蹤工作，前後各讀一次 IPP 墨量。
- 覆蓋率：把頁面以 72 dpi 點陣化，逐像素 RGB → CMYK，加總後除以頁面面積。測試頁結果 C/M/Y = 0.146%、K = 0.38%（ISO 標準頁約 5%）。不需要 Ghostscript。
- 實際列印（2026-12-08 13:54，A4 普通紙、單面彩色、Normal）：送出後 0.6 s 進入 `Printing`，2.6 s 變成 `Completed`，頁數 1。前後墨量都是 98/99/99/99（%），覆蓋率太低，整數百分比看不出變化。

注意事項：

- 工作帶有 `Retained` 旗標，完成後仍留在佇列中，追蹤迴圈要在 `Completed` 或 `Error` 時結束，不能等工作消失。
- 佇列的 `Completed` 只代表資料已交給印表機，不代表紙已經出來。實體完成改看 IPP `printer-state`（4 = 列印中 → 3 = 閒置）；腳本已改成同時輪詢兩者，尚待下次列印驗證。
- PowerShell 5.1 用 `['key']` 索引 WinRT 的 `IMapView` 會得到 null，要用 `foreach` 列舉。

設計影響：邊緣代理回報給雲端的工作狀態分兩段：「已送達印表機」（佇列）與「已列印完成」（IPP 狀態回到閒置）。

後續實機觀察（2026-12-08 15:00）：IPP 狀態顯示 `processing`、`queued-job-count` = 1、`printer-is-accepting-jobs` = false、`media-needed-warning`。也就是 13:54 的測試頁被 Windows 回報為 Completed，實際上仍在印表機內等紙，證實了上面的兩段式設計。此時 WIA 掃描回傳「裝置忙碌」（0x80210006），代理已改為重試後回報清楚的中文錯誤。

## 尚未驗證

- **4 Wi-Fi 直連**：印表機目前不在區網（ARP 查無其 MAC）。接上 Wi-Fi 後可測試 `ipp://<IP>/ipp/print` 與 `/eSCL/ScannerCapabilities`。
- **6 面板掃描鍵**：需要現場按鍵，測試 WIA 事件是否能通知代理程式。
- **7 噴嘴檢查**：需要先列印檢查頁再掃描回來。
- **8 廢墨計數**：EPSON Utility USB 介面使用原廠私有協定，評估風險後再決定是否進行，只讀不寫。
