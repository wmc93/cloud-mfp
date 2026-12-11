"""Printer driver interface and a simulated printer used by tests and demos."""
from __future__ import annotations

import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from PIL import Image, ImageDraw

from mfp import imaging
from mfp.models import PrintOptions, ScanOptions

Progress = Callable[[str, str], None]  # (state, detail)


class NotSupported(Exception):
    pass


@dataclass
class PrintResult:
    pages: int
    sheets: int
    coverage: dict[str, float]
    spool_job_id: int | None = None


@dataclass
class ScanResult:
    image: Image.Image
    dpi: int
    seconds: float
    source: str
    extra: dict[str, Any] = field(default_factory=dict)


class PrinterDriver(ABC):
    name: str

    @abstractmethod
    def status(self) -> dict[str, Any]:
        """Platform status summary (see mfp.ipp.summarize)."""

    @abstractmethod
    def print_pages(self, pages: list[Image.Image], options: PrintOptions, title: str,
                    progress: Progress) -> PrintResult:
        """Print rendered pages; report spooled/printing/printed through ``progress``."""

    @abstractmethod
    def scan(self, options: ScanOptions) -> ScanResult:
        ...

    def identify(self) -> None:
        raise NotSupported("這台印表機在目前的連線方式下不支援閃爍辨識")

    @property
    def print_dpi(self) -> int:
        return 300

    def print_file(self, path: Path, options: PrintOptions, title: str, progress: Progress) -> PrintResult:
        pages = imaging.load_pages(path, self.print_dpi, options.paper)
        if options.page_from or options.page_to:
            start = (options.page_from or 1) - 1
            end = options.page_to or len(pages)
            pages = pages[start:end]
        if not pages:
            raise ValueError("沒有可列印的頁面")
        return self.print_pages(pages, options, title, progress)


class FakePrinter(PrinterDriver):
    """In-memory L4260: tracks ink, paper and printed pages; scans a synthetic document."""

    def __init__(self, name: str = "Simulated L4260", print_seconds: float = 0.05):
        self.name = name
        self.print_seconds = print_seconds
        self.ink = {"Black ink": 98.0, "Cyan ink": 99.0, "Magenta ink": 99.0, "Yellow ink": 99.0}
        self.paper = 100
        self.state = "idle"
        self.printed: list[dict[str, Any]] = []
        self.identified = 0
        self.scan_image: Image.Image | None = None
        self._lock = threading.Lock()

    def status(self) -> dict[str, Any]:
        with self._lock:
            reasons = [] if self.paper > 0 else ["media-needed-warning"]
            colors = ["#000000", "#00FFFF", "#FF00FF", "#FFFF00"]
            return {
                "state": self.state,
                "reasons": reasons,
                "alerts": ["paper out"] if self.paper <= 0 else [self.state],
                "ink": [{"name": n, "color": c, "level": int(v), "low": 15}
                        for (n, v), c in zip(self.ink.items(), colors)],
                "media_ready": ["iso_a4_210x297mm"],
                "accepting_jobs": True,
                "queued_jobs": 0,
                "model": "EPSON L4260 Series (simulated)",
                "firmware": "sim",
                "uptime_s": int(time.monotonic()),
            }

    def print_pages(self, pages, options, title, progress) -> PrintResult:
        progress("spooled", f"{len(pages)} 頁已送達印表機")
        total = {"C": 0.0, "M": 0.0, "Y": 0.0, "K": 0.0}
        sheets = 0
        for _ in range(options.copies):
            for i, page in enumerate(pages):
                with self._lock:
                    if self.paper <= 0:
                        raise RuntimeError("印表機缺紙")
                    self.state = "processing"
                cov = imaging.coverage(page if options.color else page.convert("L").convert("RGB"))
                total = imaging.add_coverage(total, cov)
                with self._lock:
                    for key, ink in (("K", "Black ink"), ("C", "Cyan ink"), ("M", "Magenta ink"), ("Y", "Yellow ink")):
                        self.ink[ink] = max(0.0, self.ink[ink] - cov[key] / 500)
                    if options.duplex == "one-sided" or i % 2 == 0:
                        self.paper -= 1
                        sheets += 1
                progress("printing", f"第 {i + 1}/{len(pages)} 頁")
                time.sleep(self.print_seconds)
        with self._lock:
            self.state = "idle"
            self.printed.append({"title": title, "pages": len(pages), "options": options.model_dump()})
        progress("printed", f"完成 {len(pages) * options.copies} 頁")
        return PrintResult(pages=len(pages) * options.copies, sheets=sheets, coverage=total)

    def scan(self, options: ScanOptions) -> ScanResult:
        w, h = imaging.paper_px("A4", options.dpi)
        if self.scan_image is not None:
            img = self.scan_image.copy()
        else:
            img = Image.new("RGB", (w, h), "white")
            d = ImageDraw.Draw(img)
            m = options.dpi // 2
            d.rectangle((m, m, m + options.dpi * 3, m + options.dpi * 2), outline="black", width=3)
            d.text((m + 20, m + 20), "SIMULATED SCAN", fill="black", font=imaging.font(max(12, options.dpi // 6)))
        if options.mode == "gray":
            img = img.convert("L")
        elif options.mode == "bw":
            img = img.convert("1")
        return ScanResult(image=img, dpi=options.dpi, seconds=0.01, source="fake")

    def identify(self) -> None:
        self.identified += 1
