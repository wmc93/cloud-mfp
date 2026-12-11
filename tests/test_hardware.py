"""Hardware smoke tests against the real USB printer. Run with:  pytest -m hardware
Printing is skipped unless MFP_HW_PRINT=1, because it uses paper and ink.
"""
from __future__ import annotations

import os
import threading

import pytest

pytestmark = pytest.mark.hardware


def _run_on_com_thread(fn):
    """WIA/GDI need a COM-initialised thread, the way the agent runs them."""
    box = {}

    def target():
        import pythoncom

        pythoncom.CoInitialize()
        try:
            box["value"] = fn()
        except Exception as exc:  # surfaced in the test thread
            box["error"] = exc
        finally:
            pythoncom.CoUninitialize()

    t = threading.Thread(target=target)
    t.start()
    t.join(300)
    if "error" in box:
        raise box["error"]
    return box["value"]


@pytest.fixture(scope="module")
def printer():
    from mfp.agent.windows import WindowsPrinter

    return WindowsPrinter()


def test_real_status(printer):
    st = printer.status()
    assert st["state"] in ("idle", "processing", "stopped")
    assert len(st["ink"]) == 4 and all(0 <= i["level"] <= 100 for i in st["ink"])
    assert "L4260" in (st["model"] or "")


@pytest.mark.parametrize("source,dpi", [("epson", 100), ("escl", 100)])
def test_real_scan(printer, source, dpi):
    from mfp.models import ScanOptions

    result = _run_on_com_thread(lambda: printer.scan(ScanOptions(dpi=dpi, source=source)))
    assert result.source == source
    assert result.image.width > 800 and result.image.height > 1100


@pytest.mark.skipif(os.environ.get("MFP_HW_PRINT") != "1", reason="set MFP_HW_PRINT=1 to print one page")
def test_real_print_maintenance_page(printer):
    from mfp import imaging
    from mfp.models import PrintOptions

    updates = []
    result = _run_on_com_thread(lambda: printer.print_pages(
        [imaging.maintenance_page(printer.print_dpi)], PrintOptions(), "CloudMFP hardware test",
        lambda s, d: updates.append((s, d))))
    assert result.pages == 1
    assert updates[-1][0] == "printed", updates
