"""Unit tests that need neither a server nor a printer."""
from __future__ import annotations

import asyncio
import json
import struct
from email.message import EmailMessage
from pathlib import Path

import httpx
from PIL import Image, ImageDraw

from mfp import imaging, ipp
from mfp.agent.runner import AgentState
from mfp.agent.windows import place_on_device
from mfp.server import ai, emailprint, webhooks

ROOT = Path(__file__).resolve().parents[1]


def _attr(tag: int, name: str, value: bytes) -> bytes:
    return bytes([tag]) + struct.pack(">H", len(name)) + name.encode() + struct.pack(">H", len(value)) + value


def test_ipp_parse_synthetic_and_summary():
    data = bytes([0x04])
    data += _attr(0x23, "printer-state", struct.pack(">i", 4))
    data += _attr(0x44, "printer-state-reasons", b"media-empty-error")
    data += _attr(0x42, "marker-names", b"Black ink") + _attr(0x42, "", b"Cyan ink")
    data += _attr(0x21, "marker-levels", struct.pack(">i", 40)) + _attr(0x21, "", struct.pack(">i", 10))
    data += _attr(0x21, "marker-low-levels", struct.pack(">i", 15)) + _attr(0x21, "", struct.pack(">i", 15))
    data += _attr(0x22, "printer-is-accepting-jobs", b"\x00") + bytes([0x03])
    attrs = ipp.parse(data)
    assert attrs["marker-levels"] == [40, 10]
    status = ipp.summarize(attrs)
    assert status["state"] == "processing"
    assert status["ink"][1] == {"name": "Cyan ink", "color": None, "level": 10, "low": 15}
    assert status["accepting_jobs"] is False
    assert ipp.needs_attention(status) == ["media-empty-error"]


def test_ipp_parse_real_dump_if_present():
    dump = ROOT / "poc" / "out" / "ipp_attributes.bin"
    if not dump.exists():
        return
    attrs = ipp.parse(dump.read_bytes())
    assert len(attrs) > 100
    assert len(attrs["media-col-database"]) > 100
    status = ipp.summarize(attrs)
    assert [i["name"] for i in status["ink"]] == ["Black ink", "Cyan ink", "Magenta ink", "Yellow ink"]
    assert "printer-device-id" not in json.dumps(status)


def test_coverage_extremes():
    white = Image.new("RGB", (100, 100), "white")
    black = Image.new("RGB", (100, 100), "black")
    cyan = Image.new("RGB", (100, 100), (0, 255, 255))
    assert imaging.coverage(white) == {"C": 0.0, "M": 0.0, "Y": 0.0, "K": 0.0}
    assert imaging.coverage(black)["K"] == 100.0 and imaging.coverage(black)["C"] == 0.0
    assert imaging.coverage(cyan)["C"] == 100.0 and imaging.coverage(cyan)["K"] == 0.0


def test_maintenance_page_is_light():
    cov = imaging.coverage(imaging.maintenance_page(100))
    assert all(0 < v < 1.0 for v in (cov["C"], cov["M"], cov["Y"]))


def test_render_text_wraps_cjk_and_paginates():
    pages = imaging.render_text("測試" * 3000, "A4", 72)
    assert len(pages) > 1
    assert pages[0].size == imaging.paper_px("A4", 72)
    assert not imaging.is_blank(pages[0])


def test_autocrop_and_id_copy():
    scan = Image.new("RGB", imaging.paper_px("A4", 100), "white")
    ImageDraw.Draw(scan).rectangle((100, 100, 437, 312), fill=(30, 60, 200))  # ~85.6 x 54 mm at 100 dpi
    card = imaging.autocrop(scan)
    assert abs(card.width - 338 - 16) <= 2
    page = imaging.id_copy_page(scan, scan, 100, watermark="僅供測試使用", out_dpi=150)
    assert page.size == imaging.paper_px("A4", 150)


def test_images_to_pdf_roundtrip(tmp_path):
    pdf = tmp_path / "x.pdf"
    pdf.write_bytes(imaging.images_to_pdf([Image.new("RGB", (200, 300), "white")] * 3, 100))
    assert imaging.count_pages(pdf) == 3
    assert len(imaging.load_pages(pdf, 50)) == 3


def test_place_on_device_modes():
    src = Image.new("RGB", (2000, 1000))  # landscape on portrait paper → rotated
    img, rect = place_on_device(src, 1000, 1400, "fit", 1.0)
    assert img.size == (1000, 2000) and rect == (150, 0, 850, 1400)
    img, rect = place_on_device(src, 1000, 1400, "fill", 1.0)
    assert rect == (0, 0, 1000, 1400) and abs(img.width / img.height - 1000 / 1400) < 0.01
    img, rect = place_on_device(src, 1000, 1400, "none", 2.0)
    assert rect == (0, 0, 4000, 2000)


def test_email_extract_allowlist():
    msg = EmailMessage()
    msg["From"] = "Amy <AMY@example.com>"
    msg["Subject"] = "列印這份"
    msg.set_content("hi")
    msg.add_attachment(b"%PDF-1.4 fake", maintype="application", subtype="pdf", filename="報告.pdf")
    msg.add_attachment(b"MZ", maintype="application", subtype="octet-stream", filename="virus.exe")
    ok = emailprint.extract(msg, ["amy@example.com"])
    assert ok.rejected is None and [f[0] for f in ok.files] == ["報告.pdf"]
    assert emailprint.extract(msg, []).rejected
    assert emailprint.extract(msg, ["bob@example.com"]).rejected


def test_webhook_signature_and_filter():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(204)

    hooks = [{"id": "a", "url": "http://hook/a", "events": "job.*", "secret": "s3"},
             {"id": "b", "url": "http://hook/b", "events": "ink.low", "secret": "s3"}]

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await webhooks.deliver(hooks, "job.updated", {"x": 1}, client)

    results = asyncio.run(run())
    assert results == [{"id": "a", "status": 204}]
    req = seen[0]
    assert req.headers["X-MFP-Signature"] == webhooks.sign("s3", req.content)
    assert json.loads(req.content)["event"] == "job.updated"


def test_ai_disabled_returns_none(monkeypatch):
    monkeypatch.setenv("MFP_AI_DISABLED", "1")
    assert ai.describe_scan(imaging.encode(Image.new("RGB", (10, 10), "white"))) is None


def test_agent_state_idle_days(tmp_path):
    state = AgentState(tmp_path / "s.json")
    assert state.idle_days() is None
    state.mark_printed()
    assert state.idle_days() < 0.01
    for i in range(60):
        state.record_job(f"j{i}", "printed")
    assert len(AgentState(tmp_path / "s.json").data["recent_jobs"]) == 50
