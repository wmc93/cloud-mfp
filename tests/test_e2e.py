"""End-to-end: real HTTP server + WebSocket agent + simulated printer."""
from __future__ import annotations

import datetime as dt
import io
import json

from PIL import Image, ImageDraw

from mfp import imaging


def _pdf(pages: int = 2) -> bytes:
    imgs = []
    for i in range(pages):
        img = Image.new("RGB", imaging.paper_px("A4", 72), "white")
        ImageDraw.Draw(img).text((40, 40), f"page {i + 1}", fill="black")
        imgs.append(img)
    return imaging.images_to_pdf(imgs, 72)


def test_status_and_device_listing(stack):
    with stack.client() as c:
        dev = stack.wait(lambda: (d := c.get("/api/devices").json()[0])["status"] and d, "status")
        assert dev["online"] is True
        assert dev["status"]["ink"][0]["name"] == "Black ink"
        assert c.get(f"/api/devices/{dev['id']}/ink-history").json()
        assert c.get("/healthz").json()["devices_online"] == 1


def test_upload_pdf_prints_with_options(stack):
    with stack.client() as c:
        r = c.post("/api/jobs", files={"file": ("報告.pdf", _pdf(3), "application/pdf")},
                   data={"options": json.dumps({"copies": 2, "duplex": "long-edge", "color": False})})
        assert r.status_code == 201, r.text
        job = r.json()
        assert job["pages"] == 3 and job["state"] in ("queued", "sent")
        done = stack.wait_job(c, job["id"])
        assert done["state"] == "printed", done
        assert done["pages"] == 6 and done["sheets"] == 4
        assert done["coverage"]["K"] > 0
    printed = stack.printer.printed[-1]
    assert printed["options"]["duplex"] == "long-edge" and printed["options"]["color"] is False


def test_hold_release_and_cancel(stack):
    with stack.client(stack.member_token) as c:
        held = c.post("/api/jobs/text", json={"text": "放行測試", "hold": True}).json()
        other = c.post("/api/jobs/text", json={"text": "取消測試", "hold": True}).json()
        assert held["state"] == "held"
        assert c.post(f"/api/jobs/{other['id']}/cancel").json()["state"] == "canceled"
        assert c.post(f"/api/jobs/{other['id']}/release").status_code == 409
        c.post(f"/api/jobs/{held['id']}/release")
        assert stack.wait_job(c, held["id"])["state"] == "printed"
        preview = c.get(f"/api/jobs/{held['id']}/preview")
        assert preview.headers["content-type"] == "image/jpeg"
        again = c.post(f"/api/jobs/{held['id']}/reprint")
        assert again.status_code == 201 and again.json()["id"] != held["id"]
        assert again.json()["title"] == held["title"]
        assert stack.wait_job(c, again.json()["id"])["state"] == "printed"


def test_scheduled_job_waits_then_repeats(stack):
    with stack.client() as c:
        later = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=1)).isoformat()
        job = c.post("/api/jobs/text", json={"text": "晨報", "not_before": later}).json()
        stack.wait(lambda: True, "settle")
        assert c.get(f"/api/jobs/{job['id']}").json()["state"] == "queued"
        daily = c.post("/api/jobs/text", json={"text": "每日待辦", "repeat": "daily"}).json()
        assert stack.wait_job(c, daily["id"])["state"] == "printed"
        nxt = stack.wait(lambda: [j for j in c.get("/api/jobs").json()
                                  if j["title"] == "文字列印" and j["source"] == "schedule"], "repeat clone")
        assert nxt[0]["repeat"] == "daily" and nxt[0]["not_before"] > dt.datetime.now(dt.timezone.utc).isoformat()


def test_member_cannot_see_others_jobs(stack):
    with stack.client() as admin, stack.client(stack.member_token) as member:
        job = admin.post("/api/jobs/text", json={"text": "admin only", "hold": True}).json()
        assert member.get(f"/api/jobs/{job['id']}").status_code == 404
        assert member.put("/api/settings", json={"hold_by_default": True}).status_code == 403
        assert member.get("/api/me").json()["role"] == "member"


def test_bad_token_and_unsupported_file(stack):
    with stack.client("nope") as bad:
        assert bad.get("/api/devices").status_code == 401
    with stack.client() as c:
        r = c.post("/api/jobs", files={"file": ("x.exe", b"MZ", "application/octet-stream")})
        assert r.status_code == 415


def test_scan_multi_page_batch_and_formats(stack):
    with stack.client() as c:
        first = c.post("/api/scans", json={"options": {"dpi": 100, "format": "pdf"}}).json()
        done = stack.wait_scan(c, first["id"])
        assert done["state"] == "completed" and done["title"].startswith("掃描")
        second = c.post("/api/scans", json={"options": {"dpi": 100}, "batch_id": first["batch_id"]}).json()
        stack.wait_scan(c, second["id"])
        pdf = c.get(f"/api/batches/{first['batch_id']}/pdf")
        assert pdf.content.startswith(b"%PDF") and pdf.content.count(b"/Type /Page") >= 2
        png = c.get(f"/api/scans/{first['id']}/file", params={"format": "png"})
        assert png.content[:4] == b"\x89PNG"
        assert c.get(f"/api/scans/{first['id']}/preview").headers["content-type"] == "image/jpeg"
        assert len(c.get("/api/scans").json()) == 2
        assert c.delete(f"/api/scans/{second['id']}").status_code == 204


def test_review_pages_rotate_and_reorder_before_pdf(stack):
    import io

    import pypdfium2 as pdfium

    def page_sizes(pdf: bytes) -> list[tuple[int, int]]:
        doc = pdfium.PdfDocument(io.BytesIO(pdf))
        try:
            return [tuple(round(v) for v in doc[i].get_size()) for i in range(len(doc))]
        finally:
            doc.close()

    with stack.client() as c:
        stack.printer.scan_image = Image.new("RGB", (400, 200), "white")  # page 1: landscape
        first = c.post("/api/scans", json={"options": {"dpi": 72}}).json()
        stack.wait_scan(c, first["id"])
        stack.printer.scan_image = Image.new("RGB", (300, 300), "white")  # page 2: square
        second = c.post("/api/scans", json={"options": {"dpi": 72}, "batch_id": first["batch_id"]}).json()
        stack.wait_scan(c, second["id"])
        # rotate page 1 clockwise: the stored image turns portrait
        r = c.post(f"/api/scans/{first['id']}/rotate", json={"degrees": 90})
        assert r.status_code == 200, r.text
        assert c.post(f"/api/scans/{first['id']}/rotate", json={"degrees": 45}).status_code == 422
        # default order, then the order chosen in the review
        pdf = c.get(f"/api/batches/{first['batch_id']}/pdf")
        assert page_sizes(pdf.content) == [(200, 400), (300, 300)]
        pdf = c.get(f"/api/batches/{first['batch_id']}/pdf", params={"order": f"{second['id']},{first['id']}"})
        assert page_sizes(pdf.content) == [(300, 300), (200, 400)]
        # a page that is not part of this document is refused
        bad = c.get(f"/api/batches/{first['batch_id']}/pdf", params={"order": "nope"})
        assert bad.status_code == 422
        # leaving a page out (deleted in the review) works too
        assert c.delete(f"/api/scans/{second['id']}").status_code == 204
        pdf = c.get(f"/api/batches/{first['batch_id']}/pdf", params={"order": first["id"]})
        assert page_sizes(pdf.content) == [(200, 400)]


def test_crop_detect_and_restore_a_page(stack):
    page = Image.new("RGB", (400, 600), "white")
    ImageDraw.Draw(page).rectangle((100, 150, 299, 449), fill="black")  # content in the middle
    stack.printer.scan_image = page
    with stack.client() as c:
        scan = c.post("/api/scans", json={"options": {"dpi": 72, "format": "png"}}).json()
        sid = stack.wait_scan(c, scan["id"])["id"]
        box = c.get(f"/api/scans/{sid}/content-box").json()
        assert box["found"] and 0.2 < box["left"] < 0.25 and 0.75 < box["right"] < 0.8
        assert c.post(f"/api/scans/{sid}/crop",
                      json={"left": 0.5, "top": 0.5, "right": 0.51, "bottom": 0.9}).status_code == 422
        r = c.post(f"/api/scans/{sid}/crop", json={"left": 0.25, "top": 0.25, "right": 0.75, "bottom": 0.75})
        assert r.status_code == 200 and r.json()["edited"] is True
        img = Image.open(io.BytesIO(c.get(f"/api/scans/{sid}/file", params={"format": "png"}).content))
        assert img.size == (200, 300) and img.getpixel((100, 150))[0] < 30  # only the black box is left
        c.post(f"/api/scans/{sid}/rotate", json={"degrees": 90})
        img = Image.open(io.BytesIO(c.get(f"/api/scans/{sid}/file", params={"format": "png"}).content))
        assert img.size == (300, 200)
        # restore undoes both the crop and the rotation
        restored = c.post(f"/api/scans/{sid}/restore").json()
        assert restored["edited"] is False
        img = Image.open(io.BytesIO(c.get(f"/api/scans/{sid}/file", params={"format": "png"}).content))
        assert img.size == (400, 600)
        assert c.post(f"/api/scans/{sid}/restore").status_code == 409


def test_copy_scans_then_prints(stack):
    with stack.client() as c:
        scan = c.post("/api/copy", json={"copies": 2, "color": False, "dpi": 150}).json()
        stack.wait_scan(c, scan["id"])
        job = stack.wait(lambda: [j for j in c.get("/api/jobs").json() if j["source"] == "copy"], "copy job")[0]
        done = stack.wait_job(c, job["id"])
        assert done["state"] == "printed" and done["pages"] == 2


def test_id_copy_front_back(stack):
    card = Image.new("RGB", imaging.paper_px("A4", 300), "white")
    ImageDraw.Draw(card).rectangle((300, 300, 1311, 937), fill=(20, 80, 160))
    stack.printer.scan_image = card
    with stack.client() as c:
        front = c.post("/api/idcopy", json={"side": "front", "watermark": "僅供測試使用"}).json()
        assert stack.wait_scan(c, front["id"])["detail"].startswith("正面完成")
        back = c.post("/api/idcopy", json={"side": "back", "session_id": front["session_id"],
                                           "watermark": "僅供測試使用"}).json()
        stack.wait_scan(c, back["id"])
        job = stack.wait(lambda: [j for j in c.get("/api/jobs").json() if j["source"] == "idcopy"], "idcopy job")[0]
        assert stack.wait_job(c, job["id"])["state"] == "printed"
        assert job["options"]["fit"] == "none"


def test_copy_colour_calibration_flow(stack):
    from mfp import colorcal
    from tests.test_colorcal import on_glass, print_and_scan

    with stack.client() as c:
        assert c.get("/api/calibration").json()["profile"] is None
        chart = c.post("/api/calibration/chart").json()
        assert chart["source"] == "calibration" and chart["options"]["fit"] == "none"
        assert stack.wait_job(c, chart["id"])["state"] == "printed"
        # a page that is not the chart fails with a message the person can act on
        stack.printer.scan_image = Image.new("RGB", imaging.paper_px("A4", 150), "white")
        bad = stack.wait_scan(c, c.post("/api/calibration/scan").json()["id"])
        assert bad["state"] == "failed" and "黑色方塊" in bad["detail"]
        # the printed chart, scanned back
        stack.printer.scan_image = on_glass(print_and_scan(colorcal.chart_page(150)))
        done = stack.wait_scan(c, c.post("/api/calibration/scan").json()["id"])
        assert done["state"] == "completed" and "色差" in done["detail"], done
        info = c.get("/api/calibration").json()
        assert info["enabled"] and info["profile"]["delta_e_after"] < info["profile"]["delta_e_before"]
        assert all(s["purpose"] == "scan" for s in c.get("/api/scans").json())  # not in the scan inbox
        # colour copies now go through the profile
        scan = c.post("/api/copy", json={"color": True, "dpi": 150}).json()
        stack.wait_scan(c, scan["id"])
        job = stack.wait(lambda: [j for j in c.get("/api/jobs").json() if j["source"] == "copy"], "copy job")[0]
        assert stack.wait_job(c, job["id"])["state"] == "printed"
        assert c.delete("/api/calibration").status_code == 204
        assert c.get("/api/calibration").json()["profile"] is None
    with stack.client(stack.member_token) as member:
        assert member.post("/api/calibration/scan").status_code == 403


def test_paper_out_fails_job_and_raises_event(stack):
    stack.printer.paper = 0
    with stack.client() as c:
        job = c.post("/api/jobs/text", json={"text": "沒紙了"}).json()
        done = stack.wait_job(c, job["id"])
        assert done["state"] == "failed" and "缺紙" in done["detail"]
        stack.wait(lambda: any(e["kind"] == "device.status" and "media-needed" in (e["detail"] or "")
                               for e in c.get("/api/events").json()), "paper-out status event")


def test_maintenance_and_identify(stack):
    with stack.client() as c:
        dev_id = stack.device["id"]
        assert c.post(f"/api/devices/{dev_id}/maintenance", params={"kind": "nozzle"}).json()["ok"]
        stack.wait(lambda: any(p["title"] == "噴嘴檢查" for p in stack.printer.printed), "nozzle page")
        c.post(f"/api/devices/{dev_id}/identify")
        stack.wait(lambda: stack.printer.identified == 1, "identify")
        stack.wait(lambda: any(e["kind"] == "maintenance" for e in c.get("/api/events").json()), "event")


def test_settings_push_config_to_agent(stack):
    with stack.client() as c:
        s = c.put("/api/settings", json={"maintenance_days": 9, "unknown_key": 1}).json()
        assert s["maintenance_days"] == 9 and "unknown_key" not in s
        stack.wait(lambda: stack.agent.config.get("maintenance_days") == 9, "config pushed")


def test_offline_queue_is_dispatched_on_reconnect(stack):
    stack.stop_agent()
    stack.wait(lambda: not stack.platform.hub.online(stack.device["id"]), "agent offline")
    with stack.client() as c:
        job = c.post("/api/jobs/text", json={"text": "離線時送出"}).json()
        assert job["state"] == "queued"
        stack.start_agent()
        assert stack.wait_job(c, job["id"])["state"] == "printed"
        kinds = [e["kind"] for e in c.get("/api/events").json()]
        assert "device.offline" in kinds and "device.online" in kinds


def test_webhook_admin_crud(stack):
    with stack.client() as c:
        hook = c.post("/api/webhooks", json={"url": "http://127.0.0.1:9/hook", "events": "job.*"}).json()
        assert len(hook["secret"]) == 32
        listed = c.get("/api/webhooks").json()
        assert listed[0]["id"] == hook["id"] and "secret" not in listed[0]
        assert c.delete(f"/api/webhooks/{hook['id']}").status_code == 204


def test_pwa_is_served(stack):
    with stack.client() as c:
        r = c.get("/")
        assert r.status_code == 200 and "雲端事務機" in r.text
        assert c.get("/manifest.webmanifest").status_code == 200
