"""Windows driver for the USB-connected EPSON L4260.

* status : IPP Get-Printer-Attributes over IPP-USB through WinRT ``IppPrintDevice`` (raw buffer + mfp.ipp parser;
           the typed accessors of the Python projection fail for integer/enum values).
* print  : GDI through the Windows queue with a DEVMODE (paper, colour, duplex, quality); job tracking in two
           stages — Windows queue (data handed to the device) then IPP printer-state (paper out of the device).
* scan   : WIA 2.0 — the Epson WIA driver (50-1200 dpi, any step) or the Microsoft eSCL class driver.

All methods must run on a thread that called ``pythoncom.CoInitialize()`` (see mfp.agent.runner).
"""
from __future__ import annotations

import io
import logging
import time
from typing import Any

from PIL import Image

from mfp import imaging, ipp
from mfp.agent.driver import NotSupported, PrinterDriver, PrintResult, Progress, ScanResult
from mfp.models import PrintOptions, ScanOptions

log = logging.getLogger(__name__)

# wingdi.h
DMPAPER = {"A4": 9, "A5": 11, "A6": 70, "B5": 13, "Letter": 1, "Legal": 5}
DM_ORIENTATION, DM_PAPERSIZE, DM_COPIES = 0x1, 0x2, 0x100
DM_PRINTQUALITY, DM_COLOR, DM_DUPLEX = 0x400, 0x800, 0x1000
DMCOLOR_MONOCHROME, DMCOLOR_COLOR = 1, 2
DMDUP = {"one-sided": 1, "long-edge": 2, "short-edge": 3}
DMRES_MEDIUM, DMRES_HIGH = -3, -4
HORZRES, VERTRES, LOGPIXELSX = 8, 10, 88
# winspool.h job status bits
JOB_STATUS_ERROR, JOB_STATUS_OFFLINE, JOB_STATUS_PAPEROUT = 0x2, 0x20, 0x40
JOB_STATUS_PRINTED, JOB_STATUS_DELETED, JOB_STATUS_USER_INTERVENTION = 0x80, 0x100, 0x400
JOB_STATUS_COMPLETE = 0x1000

WIA_FORMAT_BMP = "{B96B3CAB-0728-11D3-9D7B-0000F81EF32E}"
WIA_DATATYPE = {"color": 3, "gray": 2, "bw": 0}
WIA_BPP = {"color": 24, "gray": 8, "bw": 1}
ESCL_DPI = (100, 200, 300, 600, 1200)
WIA_ERROR_BUSY = -2145320954         # 0x80210006
WIA_ERROR_PAPER_EMPTY = -2145320957  # 0x80210003

ATTENTION_TEXT = {
    "media-empty": "缺紙，請補紙", "media-needed": "缺紙，請補紙", "media-jam": "卡紙",
    "marker-supply-empty": "墨水用盡", "door-open": "蓋子未關", "cover-open": "蓋子未關",
}


def find_printer(hint: str = "L4260") -> str:
    import win32print

    flags = win32print.PRINTER_ENUM_LOCAL | win32print.PRINTER_ENUM_CONNECTIONS
    for p in win32print.EnumPrinters(flags, None, 2):
        if hint.lower() in p["pPrinterName"].lower():
            return p["pPrinterName"]
    return win32print.GetDefaultPrinter()


def place_on_device(src: Image.Image, area_w: int, area_h: int, mode: str,
                    device_per_src_px: float) -> tuple[Image.Image, tuple[int, int, int, int]]:
    """Where to draw ``src`` inside the printable area (device pixels). GDI stretches the bitmap to the rect,
    so the source keeps its render resolution."""
    if mode == "none":
        w, h = round(src.width * device_per_src_px), round(src.height * device_per_src_px)
        return src, (0, 0, w, h)
    if (src.width > src.height) != (area_w > area_h):
        src = src.rotate(90, expand=True)
    if mode == "fill":
        ratio = max(area_w / src.width, area_h / src.height)
        crop_w, crop_h = round(area_w / ratio), round(area_h / ratio)
        left, top = (src.width - crop_w) // 2, (src.height - crop_h) // 2
        return src.crop((left, top, left + crop_w, top + crop_h)), (0, 0, area_w, area_h)
    ratio = min(area_w / src.width, area_h / src.height)
    w, h = round(src.width * ratio), round(src.height * ratio)
    x, y = (area_w - w) // 2, (area_h - h) // 2
    return src, (x, y, x + w, y + h)


def _attention(status: dict[str, Any]) -> str | None:
    for reason in status.get("reasons", []):
        for key, text in ATTENTION_TEXT.items():
            if reason.startswith(key):
                return text
    return None


class WindowsPrinter(PrinterDriver):
    def __init__(self, name: str | None = None, ipp_timeout_s: float = 1800, render_dpi: int = 300):
        self.name = name or find_printer()
        self.ipp_timeout_s = ipp_timeout_s
        self.render_dpi = render_dpi

    @property
    def print_dpi(self) -> int:
        return self.render_dpi

    # ------------------------------------------------------------------ status
    def ipp_attributes(self, names: list[str] | None = None) -> dict[str, Any]:
        from winrt.windows.devices.printers import IppPrintDevice

        dev = IppPrintDevice.from_printer_name(self.name)
        if dev is None:
            raise RuntimeError(f"找不到 IPP 印表機：{self.name}")
        buf = dev.get_printer_attributes_as_buffer(names or ["all"])
        return ipp.parse(bytes(buf))

    def status(self) -> dict[str, Any]:
        try:
            return ipp.summarize(self.ipp_attributes())
        except Exception as exc:  # IPP not available (driver without IPP, device unplugged)
            log.warning("IPP status failed: %s", exc)
            return self._spooler_status(str(exc))

    def _spooler_status(self, error: str) -> dict[str, Any]:
        import win32print

        h = win32print.OpenPrinter(self.name)
        try:
            info = win32print.GetPrinter(h, 2)
        finally:
            win32print.ClosePrinter(h)
        offline = bool(info["Attributes"] & win32print.PRINTER_ATTRIBUTE_WORK_OFFLINE) or bool(info["Status"] & 0x80)
        return {"state": "stopped" if offline else "unknown", "reasons": ["offline-report"] if offline else [],
                "alerts": [error], "ink": [], "media_ready": [], "accepting_jobs": not offline,
                "queued_jobs": info["cJobs"], "model": info["pDriverName"], "firmware": None, "uptime_s": None}

    # ------------------------------------------------------------------ print
    def _devmode(self, hprinter, options: PrintOptions):
        import win32con
        import win32print

        dm = win32print.GetPrinter(hprinter, 2)["pDevMode"]
        dm.PaperSize = DMPAPER[options.paper]
        dm.Orientation = 1
        dm.Copies = 1
        dm.Color = DMCOLOR_COLOR if options.color else DMCOLOR_MONOCHROME
        dm.Duplex = DMDUP[options.duplex]
        dm.PrintQuality = DMRES_HIGH if options.quality == "high" else DMRES_MEDIUM
        dm.Fields |= DM_ORIENTATION | DM_PAPERSIZE | DM_COPIES | DM_COLOR | DM_DUPLEX | DM_PRINTQUALITY
        win32print.DocumentProperties(0, hprinter, self.name, dm, dm,
                                      win32con.DM_IN_BUFFER | win32con.DM_OUT_BUFFER)
        return dm

    def print_pages(self, pages, options, title, progress: Progress) -> PrintResult:
        import win32gui
        import win32print
        import win32ui
        from PIL import ImageWin

        sequence: list[Image.Image] = []
        for _ in range(options.copies):
            sequence.extend(pages)
            if options.duplex != "one-sided" and len(pages) % 2 and options.copies > 1:
                sequence.append(Image.new("RGB", (8, 8), "white"))  # next copy starts on a new sheet

        hprinter = win32print.OpenPrinter(self.name)
        try:
            dm = self._devmode(hprinter, options)
            hdc = win32gui.CreateDC("WINSPOOL", self.name, dm)
            dc = win32ui.CreateDCFromHandle(hdc)
            area_w, area_h = dc.GetDeviceCaps(HORZRES), dc.GetDeviceCaps(VERTRES)
            total = {"C": 0.0, "M": 0.0, "Y": 0.0, "K": 0.0}
            job_id = dc.StartDoc(title[:120] or "CloudMFP")
            try:
                for page in sequence:
                    src = page if options.color else page.convert("L").convert("RGB")
                    total = imaging.add_coverage(total, imaging.coverage(src))
                    src, rect = place_on_device(src, area_w, area_h, options.fit,
                                                dc.GetDeviceCaps(LOGPIXELSX) / self.render_dpi)
                    dc.StartPage()
                    ImageWin.Dib(src.convert("RGB")).draw(dc.GetHandleOutput(), rect)
                    dc.EndPage()
                dc.EndDoc()
            except Exception:
                dc.AbortDoc()
                raise
            finally:
                dc.DeleteDC()
            sheets = len(sequence) if options.duplex == "one-sided" else (len(sequence) + 1) // 2
            self._track(hprinter, job_id, title, progress)
        finally:
            win32print.ClosePrinter(hprinter)
        return PrintResult(pages=len(pages) * options.copies, sheets=sheets, coverage=total, spool_job_id=job_id)

    def _track(self, hprinter, job_id: int, title: str, progress: Progress) -> None:
        import win32print

        deadline = time.monotonic() + self.ipp_timeout_s
        # Stage 1: Windows queue → device.
        last_note = None
        while time.monotonic() < deadline:
            try:
                status = win32print.GetJob(hprinter, job_id, 1)["Status"]
            except Exception:
                break  # job left the queue
            if status & (JOB_STATUS_PRINTED | JOB_STATUS_COMPLETE):
                break
            if status & JOB_STATUS_DELETED:
                raise RuntimeError("列印工作已在 Windows 佇列中被刪除")
            note = None
            if status & JOB_STATUS_PAPEROUT:
                note = "缺紙，請補紙"
            elif status & (JOB_STATUS_ERROR | JOB_STATUS_USER_INTERVENTION | JOB_STATUS_OFFLINE):
                note = "印表機需要處理（離線或錯誤）"
            if note and note != last_note:
                progress("printing", note)
                last_note = note
            time.sleep(0.5)
        progress("spooled", "資料已送達印表機")

        # Stage 2: wait for the device to go processing → idle.
        seen_processing = False
        quiet_since = time.monotonic()
        last_note = None
        while time.monotonic() < deadline:
            st = self.status()
            note = _attention(st)
            if note and note != last_note:
                progress("printing", note)
                last_note = note
            if st["state"] == "processing":
                seen_processing = True
            elif st["state"] == "idle" and not note:
                if seen_processing or time.monotonic() - quiet_since > 20:
                    progress("printed", "已列印完成")
                    return
            time.sleep(1.0)
        raise TimeoutError("等候列印完成逾時")

    # ------------------------------------------------------------------ scan
    def _wia_item(self, source: str):
        import win32com.client

        manager = win32com.client.Dispatch("WIA.DeviceManager")
        infos = manager.DeviceInfos
        candidates = {}
        for i in range(1, infos.Count + 1):
            info = infos.Item(i)
            device_id = str(info.DeviceID)
            if device_id.upper().startswith("SWD\\ESCLUSB"):
                candidates.setdefault("escl", info)
            elif info.Type == 1:
                candidates.setdefault("epson", info)
        order = [source] if source != "auto" else ["epson", "escl"]
        for key in order:
            if key in candidates:
                return key, candidates[key].Connect().Items.Item(1)
        raise RuntimeError("找不到掃描器（WIA）")

    def scan(self, options: ScanOptions) -> ScanResult:
        source, item = self._wia_item(options.source)
        dpi = options.dpi
        if source == "escl":
            dpi = next((d for d in ESCL_DPI if d >= dpi), ESCL_DPI[-1])

        def put(prop_id: int, value) -> None:
            item.Properties.Item(str(prop_id)).Value = value

        put(4103, WIA_DATATYPE[options.mode])
        put(4104, WIA_BPP[options.mode])
        put(6147, dpi)
        put(6148, dpi)
        put(6149, 0)
        put(6150, 0)
        put(6151, item.Properties.Item("6151").SubTypeMax)
        put(6152, item.Properties.Item("6152").SubTypeMax)
        started = time.monotonic()
        image_file = self._transfer(item)
        data = bytes(image_file.FileData.BinaryData)
        img = Image.open(io.BytesIO(data))
        img.load()
        return ScanResult(image=img, dpi=dpi, seconds=round(time.monotonic() - started, 1), source=source)

    @staticmethod
    def _transfer(item, attempts: int = 3, wait_s: float = 5.0):
        """WIA reports BUSY while the MFP holds an unfinished print job (e.g. waiting for paper)."""
        import pywintypes

        for attempt in range(attempts):
            try:
                return item.Transfer(WIA_FORMAT_BMP)
            except pywintypes.com_error as exc:
                code = exc.excepinfo[5] if exc.excepinfo else exc.hresult
                if code == WIA_ERROR_BUSY and attempt < attempts - 1:
                    time.sleep(wait_s)
                    continue
                if code == WIA_ERROR_BUSY:
                    raise RuntimeError("印表機忙碌中，無法掃描：可能有列印工作還沒完成（例如缺紙），請先處理") from exc
                if code == WIA_ERROR_PAPER_EMPTY:
                    raise RuntimeError("掃描器沒有偵測到文件") from exc
                raise RuntimeError(f"掃描失敗：{exc.excepinfo[2] if exc.excepinfo else exc}") from exc
        raise RuntimeError("掃描失敗")

    def identify(self) -> None:
        raise NotSupported("USB 連線時 Windows 不提供 Identify-Printer，改用 Wi-Fi 連線後才能閃爍辨識")
