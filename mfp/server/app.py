"""FastAPI application: REST API for people, WebSocket + file endpoints for agents, and the PWA.

Job lifecycle:  held ─release→ queued ─dispatch→ sent ─agent→ spooled → printing → printed | failed
                                     └─cancel→ canceled (from held/queued only)
A device prints one job at a time; queued jobs wait for ``not_before`` and for the device to be free.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import io
import json
import logging
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

from fastapi import (Depends, FastAPI, File, Form, Header, HTTPException, Query, Request, UploadFile, WebSocket,
                     WebSocketDisconnect)
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from PIL import Image
from pydantic import BaseModel, Field

from mfp import colorcal, imaging, ipp
from mfp.models import PrintOptions, ScanOptions
from mfp.server import ai, emailprint, mailer, ntfy, webhooks
from mfp.server.db import DB, new_id, now

log = logging.getLogger("mfp.server")
STATIC = Path(__file__).parent / "static"
MAX_UPLOAD = 50 * 1024 * 1024
FINAL_JOB_STATES = ("printed", "failed", "canceled")
ACTIVE_JOB_STATES = ("sent", "spooled", "printing")
JOB_STATE_ZH = {"held": "等待放行", "queued": "排隊中", "sent": "傳送中", "spooled": "已送達印表機",
                "printing": "列印中", "printed": "已完成", "failed": "失敗", "canceled": "已取消"}
STATE_ZH = {"idle": "待機", "processing": "列印中", "stopped": "停止", "unknown": "未知"}
REASON_ZH = [("media-needed", "缺紙，請補紙"), ("media-empty", "缺紙，請補紙"), ("media-jam", "卡紙"),
             ("marker-supply-empty", "墨水用盡"), ("marker-waste-full", "廢墨棉已滿"), ("door-open", "蓋子未關"),
             ("cover-open", "蓋子未關"), ("offline", "印表機離線"), ("paused", "印表機暫停")]
NOTIFY_TITLE = {"ink.low": "墨水偏低", "device.status": "印表機需要處理", "job.failed": "列印失敗",
                "job.printed": "列印完成", "scan.failed": "掃描失敗", "scan.completed": "掃描完成",
                "device.offline": "印表機離線", "device.online": "印表機上線", "maintenance": "噴頭保養"}
NOTIFY_THROTTLE_S = 1800


# ====================================================================== local network
LAN_OFF_PAGE = """<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>尚未開放</title><body style="font-family:system-ui,'Microsoft JhengHei',sans-serif;padding:2rem;line-height:1.6">
<h2>這台電腦還沒開放區域網路連線</h2>
<p>請到接印表機的那台電腦，打開「雲端事務機」→ 設定 →「區域網路分享」，打開「允許同一個網路的人使用」。</p>"""


LAN_GUEST = "區網共用連結"
SHARE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O/1/I: easy to read aloud and type on a phone
JOIN_BAD_PAGE = """<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>代碼不對</title><body style="font-family:system-ui,'Microsoft JhengHei',sans-serif;padding:2rem;line-height:1.6">
<h2>這個連結或代碼已經失效</h2><p>請向管理印表機的人要新的連結（它可能剛被更換）。</p>"""


def is_local(host: str | None) -> bool:
    return not host or host in ("::1", "localhost", "testclient") or host.startswith("127.")


class LanGate:
    """Requests from other computers are refused unless the admin turned on local-network sharing."""

    def __init__(self, app, db: DB):
        self.app = app
        self.db = db

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            host = (scope.get("client") or (None,))[0]
            if not is_local(host) and not self.db.settings()["lan_enabled"]:
                if scope["type"] == "websocket":
                    await send({"type": "websocket.close", "code": 4403})
                    return
                from fastapi.responses import HTMLResponse

                await HTMLResponse(LAN_OFF_PAGE, status_code=403)(scope, receive, send)
                return
        await self.app(scope, receive, send)


def lan_addresses() -> list[str]:
    """This computer's IPv4 addresses on the local network, the one with the default route first."""
    import socket

    found: list[str] = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))  # no packet is sent; picks the outgoing interface
            found.append(s.getsockname()[0])
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            found.append(info[4][0])
    except OSError:
        pass
    out: list[str] = []
    for ip in found:
        if ip not in out and not ip.startswith(("127.", "169.254.", "0.")):
            out.append(ip)
    return out


# ====================================================================== request models
class TextJob(BaseModel):
    text: str = Field(min_length=1, max_length=200_000)
    title: str = "文字列印"
    device_id: str | None = None
    options: PrintOptions = PrintOptions()
    hold: bool | None = None
    not_before: dt.datetime | None = None
    repeat: Literal["none", "daily", "weekly"] = "none"


class ScanRequest(BaseModel):
    device_id: str | None = None
    options: ScanOptions = ScanOptions()
    batch_id: str | None = Field(None, description="append this page to an earlier scan batch")


class CopyRequest(BaseModel):
    device_id: str | None = None
    copies: int = Field(1, ge=1, le=99)
    color: bool = True
    dpi: int = Field(300, ge=100, le=600)
    enhance: bool = False


class IdCopyRequest(BaseModel):
    device_id: str | None = None
    side: Literal["front", "back"]
    session_id: str | None = None
    watermark: str = Field("", max_length=60)
    copies: int = Field(1, ge=1, le=20)
    color: bool = True


class WebhookIn(BaseModel):
    url: str = Field(pattern=r"^https?://")
    events: str = "*"


class UserIn(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    role: Literal["admin", "member"] = "member"


class RotateIn(BaseModel):
    degrees: Literal[90, 180, 270] = Field(90, description="clockwise")


class CropIn(BaseModel):
    """Crop box as fractions of the page (0 = left/top edge, 1 = right/bottom edge)."""
    left: float = Field(ge=0, le=1)
    top: float = Field(ge=0, le=1)
    right: float = Field(ge=0, le=1)
    bottom: float = Field(ge=0, le=1)


class InviteIn(BaseModel):
    name: str = Field(min_length=1, max_length=60)


class DeviceIn(BaseModel):
    name: str = Field(min_length=1, max_length=60)


# ====================================================================== agent hub
class Hub:
    def __init__(self) -> None:
        self.conns: dict[str, WebSocket] = {}
        self.locks: dict[str, asyncio.Lock] = {}

    def online(self, device_id: str) -> bool:
        return device_id in self.conns

    async def send(self, device_id: str, msg: dict) -> bool:
        ws = self.conns.get(device_id)
        if not ws:
            return False
        try:
            await ws.send_text(json.dumps(msg, ensure_ascii=False))
            return True
        except Exception:
            self.conns.pop(device_id, None)
            return False

    def lock(self, device_id: str) -> asyncio.Lock:
        return self.locks.setdefault(device_id, asyncio.Lock())


# ====================================================================== application
class Platform:
    """Everything the routes share: storage, the hub and the job/scan logic."""

    def __init__(self, data_dir: Path):
        self.data_dir = data_dir
        self.db = DB(data_dir / "mfp.sqlite3")
        self.jobs_dir = data_dir / "files" / "jobs"
        self.scans_dir = data_dir / "files" / "scans"
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self.scans_dir.mkdir(parents=True, exist_ok=True)
        self.hub = Hub()
        self.tasks: set[asyncio.Task] = set()
        self.loop: asyncio.AbstractEventLoop | None = None
        self.notified: dict[tuple[str, str], float] = {}

    # -------------------------------------------------------------- helpers
    def spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def emit(self, kind: str, detail: str = "", device_id: str | None = None, ref: str | None = None,
                   data: dict | None = None, webhook: bool = True) -> None:
        self.db.log_event(kind, detail, device_id, ref, data)
        if webhook:
            hooks = self.db.all("SELECT * FROM webhooks")
            if hooks:
                payload = {"detail": detail, "device_id": device_id, "ref": ref, **(data or {})}
                self.spawn(webhooks.deliver(hooks, kind, payload))
        await self.notify(kind, detail, device_id, data or {})

    def pick_device(self, device_id: str | None) -> dict:
        if device_id:
            dev = self.db.device(device_id)
        else:
            devices = self.db.devices()
            online = [d for d in devices if self.hub.online(d["id"])]
            dev = (online or devices or [None])[0]
        if not dev:
            raise HTTPException(404, "找不到印表機，請先用 `python -m mfp.server add-device` 建立裝置")
        return dev

    def device_view(self, dev: dict) -> dict:
        return {"id": dev["id"], "name": dev["name"], "printer": dev["printer"], "online": self.hub.online(dev["id"]),
                "last_seen": dev["last_seen"],
                "status": json.loads(dev["status_json"]) if dev["status_json"] else None}

    @staticmethod
    def job_view(job: dict) -> dict:
        out = {k: v for k, v in job.items() if k not in ("path", "options_json", "coverage_json")}
        out["options"] = json.loads(job["options_json"])
        out["coverage"] = json.loads(job["coverage_json"]) if job["coverage_json"] else None
        return out

    @staticmethod
    def scan_view(scan: dict) -> dict:
        out = {k: v for k, v in scan.items() if k not in ("image_path", "options_json", "meta_json", "purpose_json")}
        out["options"] = json.loads(scan["options_json"])
        out["meta"] = json.loads(scan["meta_json"]) if scan["meta_json"] else None
        out["edited"] = bool(scan["image_path"]) and imaging.original_path(Path(scan["image_path"])).exists()
        return out

    # -------------------------------------------------------------- jobs
    async def create_job(self, *, user_id: str | None, device_id: str, title: str, filename: str, data: bytes,
                         options: PrintOptions, hold: bool | None, not_before: dt.datetime | None,
                         repeat: str = "none", source: str = "web") -> dict:
        suffix = Path(filename).suffix.lower()
        if suffix not in imaging.SUPPORTED_SUFFIXES:
            raise HTTPException(415, f"不支援的檔案格式 {suffix}；支援 PDF、圖片、純文字")
        job_id = new_id()
        path = self.jobs_dir / f"{job_id}{suffix}"
        path.write_bytes(data)
        try:
            pages = await asyncio.to_thread(imaging.count_pages, path)
        except Exception as exc:
            path.unlink(missing_ok=True)
            raise HTTPException(422, f"無法讀取檔案：{exc}")
        if hold is None:
            hold = bool(self.db.settings()["hold_by_default"])
        nb = not_before.astimezone(dt.timezone.utc).isoformat(timespec="seconds") if not_before else None
        job = {"id": job_id, "user_id": user_id, "device_id": device_id, "title": title[:120],
               "filename": Path(filename).name[:200], "path": str(path),
               "options_json": options.model_dump_json(), "state": "held" if hold else "queued",
               "detail": "等待手機放行" if hold else None, "source": source, "not_before": nb, "repeat": repeat,
               "pages": pages, "sheets": None, "coverage_json": None, "created_at": now(), "updated_at": now()}
        self.db.execute(
            "INSERT INTO jobs VALUES (:id,:user_id,:device_id,:title,:filename,:path,:options_json,:state,:detail,"
            ":source,:not_before,:repeat,:pages,:sheets,:coverage_json,:created_at,:updated_at)", job)
        await self.emit("job.updated", f"新工作「{job['title']}」", device_id, job_id, {"state": job["state"]})
        await self.dispatch(device_id)
        return self.job_view(job)

    def update_job(self, job_id: str, **fields: Any) -> dict | None:
        fields["updated_at"] = now()
        sets = ", ".join(f"{k}=:{k}" for k in fields)
        self.db.execute(f"UPDATE jobs SET {sets} WHERE id=:id", {**fields, "id": job_id})
        return self.db.one("SELECT * FROM jobs WHERE id=?", (job_id,))

    async def dispatch(self, device_id: str) -> None:
        if not self.hub.online(device_id):
            return
        async with self.hub.lock(device_id):
            busy = self.db.one(f"SELECT id FROM jobs WHERE device_id=? AND state IN {ACTIVE_JOB_STATES}", (device_id,))
            if busy:
                return
            job = self.db.one("SELECT * FROM jobs WHERE device_id=? AND state='queued' AND "
                              "(not_before IS NULL OR not_before<=?) ORDER BY created_at LIMIT 1", (device_id, now()))
            if not job:
                return
            self.update_job(job["id"], state="sent", detail="已送往印表機")
            ok = await self.hub.send(device_id, {"type": "print", "job_id": job["id"], "title": job["title"],
                                                 "filename": job["filename"],
                                                 "options": json.loads(job["options_json"])})
            if not ok:
                self.update_job(job["id"], state="queued", detail="印表機離線，等待重新連線")

    async def dispatch_scans(self, device_id: str) -> None:
        for scan in self.db.all("SELECT * FROM scans WHERE device_id=? AND state='requested' ORDER BY created_at",
                                (device_id,)):
            await self.hub.send(device_id, {"type": "scan", "scan_id": scan["id"],
                                            "options": json.loads(scan["options_json"])})

    async def on_job_update(self, device_id: str, msg: dict) -> None:
        job = self.db.one("SELECT * FROM jobs WHERE id=? AND device_id=?", (msg.get("job_id"), device_id))
        if not job or job["state"] in FINAL_JOB_STATES:
            return
        state = msg.get("state")
        if state not in ("spooled", "printing", "printed", "failed"):
            return
        fields: dict[str, Any] = {"state": state, "detail": msg.get("detail")}
        if state == "printed":
            fields.update(pages=msg.get("pages", job["pages"]), sheets=msg.get("sheets"),
                          coverage_json=json.dumps(msg.get("coverage")) if msg.get("coverage") else None)
        job = self.update_job(job["id"], **fields)
        await self.emit("job.updated", f"「{job['title']}」{JOB_STATE_ZH[state]}：{msg.get('detail') or ''}".rstrip("："),
                        device_id, job["id"], {"state": state})
        if state == "printed" and job["repeat"] != "none":
            await self.schedule_repeat(job)
        if state in ("printed", "failed"):
            self.spawn(self.followup_job(job))
            await self.dispatch(device_id)

    async def schedule_repeat(self, job: dict) -> None:
        step = dt.timedelta(days=1 if job["repeat"] == "daily" else 7)
        base = dt.datetime.fromisoformat(job["not_before"]) if job["not_before"] else dt.datetime.now(dt.timezone.utc)
        nxt = base + step
        while nxt <= dt.datetime.now(dt.timezone.utc):
            nxt += step
        data = Path(job["path"]).read_bytes()
        await self.create_job(user_id=job["user_id"], device_id=job["device_id"], title=job["title"],
                              filename=job["filename"], data=data,
                              options=PrintOptions(**json.loads(job["options_json"])), hold=False, not_before=nxt,
                              repeat=job["repeat"], source="schedule")

    # -------------------------------------------------------------- scans
    async def create_scan(self, *, user_id: str | None, device_id: str, options: ScanOptions,
                          batch_id: str | None = None, purpose: str = "scan", purpose_data: dict | None = None) -> dict:
        scan = {"id": new_id(), "user_id": user_id, "device_id": device_id, "batch_id": batch_id or new_id(),
                "options_json": options.model_dump_json(), "purpose": purpose,
                "purpose_json": json.dumps(purpose_data, ensure_ascii=False) if purpose_data else None,
                "state": "requested", "detail": "請把文件放在掃描器玻璃上", "image_path": None, "dpi": None,
                "title": None, "meta_json": None, "created_at": now(), "updated_at": now()}
        self.db.execute(
            "INSERT INTO scans VALUES (:id,:user_id,:device_id,:batch_id,:options_json,:purpose,:purpose_json,:state,"
            ":detail,:image_path,:dpi,:title,:meta_json,:created_at,:updated_at)", scan)
        if not await self.hub.send(device_id, {"type": "scan", "scan_id": scan["id"], "options": options.model_dump()}):
            self.update_scan(scan["id"], detail="印表機離線，連線後會自動掃描")
        return self.scan_view(self.db.one("SELECT * FROM scans WHERE id=?", (scan["id"],)))

    def update_scan(self, scan_id: str, **fields: Any) -> dict | None:
        fields["updated_at"] = now()
        sets = ", ".join(f"{k}=:{k}" for k in fields)
        self.db.execute(f"UPDATE scans SET {sets} WHERE id=:id", {**fields, "id": scan_id})
        return self.db.one("SELECT * FROM scans WHERE id=?", (scan_id,))

    async def on_scan_uploaded(self, scan: dict, png: bytes, dpi: int, meta: dict) -> None:
        path = self.scans_dir / f"{scan['id']}.png"
        path.write_bytes(png)
        img = Image.open(io.BytesIO(png))
        if scan["purpose"] == "calibrate":
            await self._finish_calibration(scan, img, dpi, path)
            return
        options = ScanOptions(**json.loads(scan["options_json"]))
        if options.autocrop:
            img = imaging.autocrop(img)
            img.save(path)
        meta["blank"] = imaging.is_blank(img)
        scan = self.update_scan(scan["id"], state="completed", image_path=str(path), dpi=dpi,
                                detail="掃描完成" + ("（看起來是空白頁）" if meta["blank"] else ""),
                                meta_json=json.dumps(meta, ensure_ascii=False),
                                title=f"掃描 {dt.datetime.now().strftime('%Y-%m-%d %H%M')}")
        purpose = scan["purpose"]
        if purpose == "copy":
            await self._finish_copy(scan, img)
        elif purpose == "idcopy":
            await self._finish_idcopy(scan)
        elif self.db.settings()["ai_naming"] and not meta["blank"]:
            self.spawn(self._name_scan(scan["id"], png))  # emails the scan back after naming it
        else:
            self.spawn(self.followup_scan(scan["id"]))
        await self.emit("scan.completed", scan["title"], scan["device_id"], scan["id"],
                        {"purpose": purpose, "batch_id": scan["batch_id"]})

    async def _name_scan(self, scan_id: str, png: bytes) -> None:
        try:
            await self._apply_ai_name(scan_id, png)
        finally:
            await self.followup_scan(scan_id)

    async def _apply_ai_name(self, scan_id: str, png: bytes) -> None:
        info = await asyncio.to_thread(ai.describe_scan, png)
        if not info:
            return
        scan = self.db.one("SELECT * FROM scans WHERE id=?", (scan_id,))
        meta = json.loads(scan["meta_json"] or "{}")
        meta["ai"] = info
        title = info["title"].strip()[:80] or scan["title"]
        self.update_scan(scan_id, title=title, meta_json=json.dumps(meta, ensure_ascii=False))
        await self.emit("scan.named", f"AI 命名：{title}（{info.get('category')}）", scan["device_id"], scan_id,
                        webhook=False)

    # -------------------------------------------------------------- copy colour calibration
    def color_profile(self, device_id: str) -> dict | None:
        return self.db.state(f"color_profile:{device_id}")

    def calibrated(self, img: Image.Image, device_id: str, color: bool) -> Image.Image:
        """Apply the device's copy colour profile to a scanned original (colour copies only)."""
        profile = self.color_profile(device_id) if color else None
        if not profile or not self.db.settings()["copy_color_calibration"]:
            return img
        return colorcal.apply(img, profile)

    async def _finish_calibration(self, scan: dict, img: Image.Image, dpi: int, path: Path) -> None:
        try:
            profile = await asyncio.to_thread(colorcal.calibrate, img, dpi)
        except colorcal.CalibrationError as exc:
            self.update_scan(scan["id"], state="failed", image_path=str(path), dpi=dpi, detail=str(exc))
            await self.emit("calibration.failed", str(exc), scan["device_id"], scan["id"], webhook=False)
            return
        profile.update(created_at=now(), scan_id=scan["id"])
        self.db.state(f"color_profile:{scan['device_id']}", profile)
        detail = f"校正完成：平均色差 {profile['delta_e_before']} → 預估 {profile['delta_e_after']}"
        self.update_scan(scan["id"], state="completed", image_path=str(path), dpi=dpi, detail=detail,
                         title="色彩校正", meta_json=json.dumps({"calibration": {
                             k: profile[k] for k in ("delta_e_before", "delta_e_after", "patches")}}))
        await self.emit("calibration.completed", detail, scan["device_id"], scan["id"],
                        {k: profile[k] for k in ("delta_e_before", "delta_e_after")})

    async def _finish_copy(self, scan: dict, img: Image.Image) -> None:
        req = json.loads(scan["purpose_json"])
        img = await asyncio.to_thread(self.calibrated, img, scan["device_id"], req["color"])
        if req.get("enhance"):
            from PIL import ImageOps

            img = ImageOps.autocontrast(img.convert("RGB"), cutoff=1)
        page = imaging.compose_on_page(img, "A4", scan["dpi"], "fit", margin_mm=0)
        await self.create_job(user_id=scan["user_id"], device_id=scan["device_id"], title="影印",
                              filename="copy.png", data=imaging.encode(page, "png"),
                              options=PrintOptions(copies=req["copies"], color=req["color"]),
                              hold=False, not_before=None, source="copy")

    async def _finish_idcopy(self, scan: dict) -> None:
        req = json.loads(scan["purpose_json"])
        if req["side"] != "back":
            self.update_scan(scan["id"], detail="正面完成，請翻面後掃描背面")
            return
        front = self.db.one("SELECT * FROM scans WHERE batch_id=? AND purpose='idcopy' AND state='completed' "
                            "AND json_extract(purpose_json,'$.side')='front' ORDER BY created_at DESC LIMIT 1",
                            (scan["batch_id"],))
        if not front:
            self.update_scan(scan["id"], state="failed", detail="找不到正面掃描，請重新開始")
            return
        sides = [self.calibrated(Image.open(s["image_path"]).convert("RGB"), scan["device_id"], req["color"])
                 for s in (front, scan)]
        page = await asyncio.to_thread(imaging.id_copy_page, *sides, scan["dpi"], req.get("watermark", ""))
        await self.create_job(user_id=scan["user_id"], device_id=scan["device_id"], title="證件影印",
                              filename="idcopy.png", data=imaging.encode(page, "png"),
                              options=PrintOptions(copies=req["copies"], color=req["color"], fit="none"),
                              hold=False, not_before=None, source="idcopy")

    def batch_images(self, batch_id: str, order: list[str] | None = None) -> tuple[list[Image.Image], int]:
        """Pages of a multi-page scan, in scan order or in the order given (ids not listed are left out)."""
        scans = self.db.all("SELECT * FROM scans WHERE batch_id=? AND state='completed' ORDER BY created_at",
                            (batch_id,))
        if order:
            by_id = {s["id"]: s for s in scans}
            unknown = [i for i in order if i not in by_id]
            if unknown:
                raise HTTPException(422, f"這些頁面不在這份文件裡：{', '.join(unknown)}")
            scans = [by_id[i] for i in dict.fromkeys(order)]
        if not scans:
            raise HTTPException(404, "找不到掃描")
        return [Image.open(s["image_path"]) for s in scans], scans[0]["dpi"] or 200

    # -------------------------------------------------------------- agent messages
    async def on_agent_hello(self, device: dict, msg: dict) -> None:
        self.db.execute("UPDATE devices SET printer=?, last_seen=? WHERE id=?", (msg.get("printer"), now(), device["id"]))
        recent = msg.get("recent_jobs") or {}
        for job in self.db.all(f"SELECT * FROM jobs WHERE device_id=? AND state IN {ACTIVE_JOB_STATES}",
                               (device["id"],)):
            if recent.get(job["id"]) in ("printed", "failed"):
                self.update_job(job["id"], state=recent[job["id"]], detail="代理程式重新連線後回報")
            elif job["state"] == "sent":
                self.update_job(job["id"], state="queued", detail="重新排隊")
            else:
                self.update_job(job["id"], state="failed",
                                detail="代理程式在列印途中中斷，無法確認是否已印出，請檢查出紙匣")
        self.db.execute("UPDATE scans SET state='requested' WHERE device_id=? AND state='scanning'", (device["id"],))
        s = self.db.settings()
        await self.hub.send(device["id"], {"type": "config", "config": {
            "maintenance_enabled": s["maintenance_enabled"], "maintenance_days": s["maintenance_days"]}})
        await self.emit("device.online", f"{device['name']} 已連線", device["id"])
        await self.dispatch(device["id"])
        await self.dispatch_scans(device["id"])

    async def on_agent_status(self, device: dict, status: dict) -> None:
        prev_row = self.db.device(device["id"])
        prev = json.loads(prev_row["status_json"]) if prev_row and prev_row["status_json"] else {}
        self.db.execute("UPDATE devices SET status_json=?, last_seen=? WHERE id=?",
                        (json.dumps(status, ensure_ascii=False), now(), device["id"]))
        levels = {i["name"]: i["level"] for i in status.get("ink", []) if i.get("level") is not None}
        last = self.db.one("SELECT levels_json FROM ink_history WHERE device_id=? ORDER BY at DESC LIMIT 1",
                           (device["id"],))
        if levels and (not last or json.loads(last["levels_json"]) != levels):
            self.db.execute("INSERT INTO ink_history VALUES (?,?,?)", (device["id"], now(), json.dumps(levels)))
        if (prev.get("state"), prev.get("reasons")) != (status.get("state"), status.get("reasons")):
            await self.emit("device.status",
                            f"{STATE_ZH.get(status.get('state'), status.get('state'))} {', '.join(status.get('reasons', []))}".strip(),
                            device["id"], data={"state": status.get("state"), "reasons": status.get("reasons")})
        prev_levels = {i["name"]: i.get("level") for i in prev.get("ink", [])}
        for ink in status.get("ink", []):
            low, level = ink.get("low") or 15, ink.get("level")
            if level is not None and level <= low and (prev_levels.get(ink["name"]) or 100) > low:
                await self.emit("ink.low", f"{ink['name']} 剩 {level}%，請準備補墨", device["id"],
                                data={"ink": ink["name"], "level": level})

    async def on_agent_message(self, device: dict, msg: dict) -> None:
        kind = msg.get("type")
        if kind == "hello":
            await self.on_agent_hello(device, msg)
        elif kind == "status":
            await self.on_agent_status(device, msg.get("status") or {})
        elif kind == "job_update":
            await self.on_job_update(device["id"], msg)
        elif kind == "scan_update":
            scan = self.db.one("SELECT * FROM scans WHERE id=? AND device_id=?", (msg.get("scan_id"), device["id"]))
            if scan and scan["state"] in ("requested", "scanning") and msg.get("state") in ("scanning", "failed"):
                detail = "掃描中…" if msg["state"] == "scanning" else msg.get("detail")
                self.update_scan(scan["id"], state=msg["state"], detail=detail)
                if msg["state"] == "failed":
                    await self.emit("scan.failed", detail or "", device["id"], scan["id"])
                    self.spawn(self.followup_scan(scan["id"]))
        elif kind == "event":
            event = msg.get("event", "agent")
            await self.emit("maintenance" if event.startswith("maintenance") else event, msg.get("detail", ""),
                            device["id"], data={k: v for k, v in msg.items() if k not in ("type", "detail")})

    # -------------------------------------------------------------- email out
    async def mail(self, to: list[str], subject: str, text: str,
                   attachments: list[tuple[str, bytes, str]] | None = None, in_reply_to: str | None = None) -> bool:
        if not to or not mailer.configured():
            return False
        msg = mailer.build(to, subject, text, attachments, in_reply_to)
        try:
            await asyncio.to_thread(mailer.send, msg)
        except Exception as exc:
            log.warning("sending email failed: %s", exc)
            self.db.log_event("email.failed", f"{subject}：{exc}"[:300])
            return False
        self.db.log_event("email.sent", f"{subject} → {len(to)} 位收件者")
        return True

    async def push(self, title: str, text: str, attachment: tuple[str, bytes] | None = None,
                   priority: int = 3, tags: list[str] | None = None) -> bool:
        """Phone push through ntfy (settings ntfy_topic). Returns False when not configured or failed."""
        s = self.db.settings()
        if not ntfy.configured(s):
            return False
        try:
            await ntfy.publish(s, title.removeprefix("[印表機] "), text, attachment=attachment, priority=priority,
                               tags=tags)
        except Exception as exc:
            log.warning("ntfy push failed: %s", exc)
            self.db.log_event("push.failed", f"{title}：{exc}"[:300])
            return False
        self.db.log_event("push.sent", title)
        return True

    async def deliver(self, address: str, subject: str, text: str,
                      attachments: list[tuple[str, bytes, str]] | None = None, in_reply_to: str | None = None) -> bool:
        """Reply on the channel a command came from: ``ntfy`` → phone push, anything else → email."""
        if address == "ntfy":
            att = (attachments[0][0], attachments[0][1]) if attachments else None
            return await self.push(subject.replace("Re: ", "回覆：", 1), text, att)
        return await self.mail([address], subject, text, attachments, in_reply_to)

    async def broadcast(self, subject: str, text: str, priority: int = 3, tags: list[str] | None = None) -> list[str]:
        """Send to every configured channel (email recipients and the ntfy topic); returns where it went."""
        s, sent = self.db.settings(), []
        if s["email_notify_to"] and mailer.configured() and await self.mail(s["email_notify_to"], subject, text):
            sent += s["email_notify_to"]
        if await self.push(subject, text, priority=priority, tags=tags):
            sent.append("手機推播（ntfy）")
        return sent

    @staticmethod
    def reason_zh(reason: str) -> str:
        return next((zh for key, zh in REASON_ZH if reason.startswith(key)), reason)

    def status_summary(self, dev: dict) -> str:
        view = self.device_view(dev)
        st = dict(view["status"] or {})
        st["state_zh"] = STATE_ZH.get(st.get("state"), st.get("state") or "未知")
        view["status"] = st
        attention = list(dict.fromkeys(self.reason_zh(r) for r in ipp.needs_attention(st)))
        if not view["online"]:
            attention.insert(0, "代理程式離線（接印表機的電腦關機或睡眠？）")
        held = self.db.all("SELECT title FROM jobs WHERE device_id=? AND state='held' ORDER BY created_at", (dev["id"],))
        active = [dict(j, state_zh=JOB_STATE_ZH[j["state"]]) for j in self.db.all(
            f"SELECT title, state FROM jobs WHERE device_id=? AND state IN {(*ACTIVE_JOB_STATES, 'queued')} "
            "ORDER BY created_at", (dev["id"],))]
        return mailer.status_text(view, held, active, attention)

    async def notify(self, kind: str, detail: str, device_id: str | None, data: dict) -> None:
        """Tell people (email recipients and/or the ntfy phone topic) about the events they chose (settings)."""
        s = self.db.settings()
        if not ((s["email_notify_to"] and mailer.configured()) or ntfy.configured(s)):
            return
        key = f"job.{data.get('state')}" if kind == "job.updated" else kind
        if key not in s["email_notify_events"]:
            return
        if kind == "device.status":
            attention = ipp.needs_attention({"reasons": data.get("reasons") or []})
            if not attention:
                return
            detail = "、".join(dict.fromkeys(self.reason_zh(r) for r in attention))
        stamp = (self.loop or asyncio.get_running_loop()).time()
        if stamp - self.notified.get((key, detail), -NOTIFY_THROTTLE_S) < NOTIFY_THROTTLE_S:
            return
        self.notified[(key, detail)] = stamp
        text = detail
        dev = self.db.device(device_id) if device_id else None
        if dev:
            text += "\n\n" + self.status_summary(dev)
        urgent = key in ("device.status", "job.failed", "scan.failed", "device.offline", "ink.low")
        self.spawn(self.broadcast(f"[印表機] {NOTIFY_TITLE.get(key, key)}：{detail}"[:150], text,
                                  priority=4 if urgent else 3, tags=["warning"] if urgent else ["printer"]))

    def add_followup(self, ref: str, kind: str, mail: emailprint.MailIn) -> None:
        self.db.execute("INSERT OR REPLACE INTO mail_followups VALUES (?,?,?,?,?,?)",
                        (ref, kind, mail.sender, mail.subject, mail.message_id, now()))

    def pop_followup(self, ref: str) -> dict | None:
        row = self.db.one("SELECT * FROM mail_followups WHERE ref=?", (ref,))
        if row:
            self.db.execute("DELETE FROM mail_followups WHERE ref=?", (ref,))
        return row

    async def followup_job(self, job: dict) -> None:
        f = self.pop_followup(job["id"])
        if not f:
            return
        if job["state"] == "printed":
            text = f"「{job['title']}」已印完，共 {job['pages']} 頁。"
        else:
            text = f"「{job['title']}」列印失敗：{job['detail'] or '原因不明'}"
        await self.deliver(f["address"], f"Re: {f['subject'] or job['title']}", text, in_reply_to=f["message_id"])

    async def followup_scan(self, scan_id: str) -> None:
        f = self.pop_followup(scan_id)
        scan = self.db.one("SELECT * FROM scans WHERE id=?", (scan_id,))
        if not f or not scan:
            return
        subject = f"Re: {f['subject'] or '掃描'}"
        if scan["state"] != "completed":
            await self.deliver(f["address"], subject, f"掃描失敗：{scan['detail'] or '原因不明'}",
                            in_reply_to=f["message_id"])
            return
        meta = json.loads(scan["meta_json"] or "{}")
        data = await asyncio.to_thread(imaging.images_to_pdf, [Image.open(scan["image_path"])], scan["dpi"] or 200)
        lines = [f"掃描完成：{scan['title']}（{scan['dpi']} dpi）"]
        if meta.get("blank"):
            lines.append("這頁看起來是空白的，請確認文件是否放在玻璃上、正面朝下。")
        if meta.get("ai"):
            lines += [f"分類：{meta['ai'].get('category', '')}", f"摘要：{meta['ai'].get('summary', '')}"]
        await self.deliver(f["address"], subject, "\n".join(lines),
                        [(f"{scan['title']}.pdf", data, "application/pdf")], f["message_id"])

    # -------------------------------------------------------------- email in
    async def handle_mail(self, mail: emailprint.MailIn) -> None:
        if mail.rejected:
            await self.emit("email.rejected", f"{mail.sender}: {mail.rejected}", webhook=False)
            return
        replies = mail.sender == "ntfy" or bool(self.db.settings()["email_commands_enabled"])
        if not replies and mail.command not in ("print", "print_text"):
            return

        async def reply(text: str, attachments=None) -> None:
            if replies:
                await self.deliver(mail.sender, f"Re: {mail.subject or '印表機'}", text, attachments, mail.message_id)

        await self.emit("email.command" if mail.sender != "ntfy" else "push.command",
                        f"{mail.sender}：{mail.command}", webhook=False)
        try:
            device = self.pick_device(None)
        except HTTPException as exc:
            await reply(str(exc.detail))
            return
        if mail.command in ("print", "print_text"):
            files = mail.files or [("email.txt", mail.body.encode("utf-8"))]
            lines = []
            for filename, data in files:
                title = f"Email：{filename if mail.files else (mail.subject or '內文')}"
                try:
                    job = await self.create_job(user_id=None, device_id=device["id"], title=title, filename=filename,
                                                data=data, options=PrintOptions(), hold=None, not_before=None,
                                                source="email")
                except HTTPException as exc:
                    lines.append(f"  {filename}：無法列印（{exc.detail}）")
                    continue
                self.add_followup(job["id"], "job", mail)
                lines.append(f"  {filename}：{job['pages']} 頁，{JOB_STATE_ZH[job['state']]}")
            held = any("等待放行" in line for line in lines)
            text = "已收到，列印工作如下：\n" + "\n".join(lines)
            text += "\n\n回覆「放行」即可開始列印。" if held else "\n\n印完會再通知你。"
            if not self.hub.online(device["id"]):
                text += "\n（印表機目前離線，連線後會自動列印）"
            await reply(text)
        elif mail.command == "status":
            await reply(self.status_summary(device))
        elif mail.command == "scan":
            opts = ScanOptions(dpi=200, mode="color", format="pdf")
            for arg in mail.args:
                if arg.isdigit() and 50 <= int(arg) <= 1200:
                    opts.dpi = int(arg)
                elif arg.lower() in ("灰階", "gray", "grey"):
                    opts.mode = "gray"
                elif arg.lower() in ("黑白", "bw"):
                    opts.mode = "bw"
            scan = await self.create_scan(user_id=None, device_id=device["id"], options=opts)
            self.add_followup(scan["id"], "scan", mail)
            await reply(f"開始掃描（{opts.dpi} dpi，{ {'color': '彩色', 'gray': '灰階', 'bw': '黑白'}[opts.mode] }）。\n"
                        f"{scan['detail']}\n完成後會把 PDF 傳給你。")
        elif mail.command == "release":
            held = self.db.all("SELECT * FROM jobs WHERE state='held' ORDER BY created_at")
            for job in held:
                self.update_job(job["id"], state="queued", detail="已遠端放行")
                await self.emit("job.updated", f"「{job['title']}」已放行", job["device_id"], job["id"],
                                {"state": "queued"})
                await self.dispatch(job["device_id"])
            await reply("已放行：\n" + "\n".join(f"  {j['title']}" for j in held) if held else "沒有等待放行的工作。")
        else:
            await reply(ntfy.HELP_TEXT if mail.sender == "ntfy" else mailer.HELP_TEXT)

    # -------------------------------------------------------------- daily report
    async def maybe_daily_report(self) -> None:
        s = self.db.settings()
        if not (s["email_report_enabled"] and ((s["email_notify_to"] and mailer.configured()) or ntfy.configured(s))):
            return
        local = dt.datetime.now()
        if local.hour < int(s["email_report_hour"]) or self.db.state("report_date") == local.date().isoformat():
            return
        self.db.state("report_date", local.date().isoformat())
        await self.send_daily_report()

    def daily_report(self) -> tuple[str, str]:
        since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=1)).isoformat(timespec="seconds")
        jobs = self.db.all("SELECT state, pages, sheets, source FROM jobs WHERE updated_at>=?", (since,))
        printed = [j for j in jobs if j["state"] == "printed"]
        stats = {"printed": len(printed), "pages": sum(j["pages"] or 0 for j in printed),
                 "sheets": sum(j["sheets"] or j["pages"] or 0 for j in printed),
                 "failed": sum(j["state"] == "failed" for j in jobs),
                 "copies": sum(j["source"] in ("copy", "idcopy") for j in printed),
                 "scans": self.db.one("SELECT COUNT(*) AS n FROM scans WHERE purpose='scan' AND state='completed' "
                                      "AND created_at>=?", (since,))["n"]}
        events = self.db.all(
            "SELECT at, detail FROM events WHERE at>=? AND (kind IN ('ink.low','scan.failed','email.rejected',"
            "'email.failed') OR (kind='device.status' AND detail NOT LIKE '待機%' AND detail NOT LIKE '列印中%') "
            "OR (kind='job.updated' AND json_extract(data_json,'$.state')='failed')) ORDER BY seq DESC LIMIT 20",
            (since,))
        alerts = [f"{dt.datetime.fromisoformat(e['at']).astimezone():%H:%M} {e['detail']}" for e in reversed(events)]
        devices, days_left, attention = [], {}, False
        for dev in self.db.devices():
            view = self.device_view(dev)
            st = dict(view["status"] or {})
            st["state_zh"] = STATE_ZH.get(st.get("state"), "未知")
            view["status"] = st
            devices.append(view)
            attention |= bool(ipp.needs_attention(st)) or not view["online"]
            month = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=30)).isoformat(timespec="seconds")
            hist = [(dt.datetime.fromisoformat(r["at"]), json.loads(r["levels_json"])) for r in self.db.all(
                "SELECT at, levels_json FROM ink_history WHERE device_id=? AND at>=? ORDER BY at", (dev["id"], month))]
            current = {i["name"]: i.get("level") for i in st.get("ink", [])}
            days_left = days_left or mailer.estimate_days_left(hist, current)
        held = self.db.all("SELECT title FROM jobs WHERE state='held' ORDER BY created_at")
        day = dt.date.today()
        text = mailer.daily_report_text(day, devices, stats, alerts, held, days_left)
        subject = f"[印表機] 日報 {day.isoformat()}" + ("：需要處理" if attention else "")
        return subject, text

    async def send_daily_report(self) -> list[str]:
        subject, text = self.daily_report()
        return await self.broadcast(subject, text, priority=4 if "需要處理" in subject else 2, tags=["clipboard"])

    # -------------------------------------------------------------- background
    async def background(self, interval: float = 5.0) -> None:
        last_mail = last_cleanup = last_report = 0.0
        loop = asyncio.get_running_loop()
        while True:
            try:
                for dev in self.db.devices():
                    await self.dispatch(dev["id"])
                t = loop.time()
                if emailprint.configured() and t - last_mail > 60:
                    last_mail = t
                    await self.check_mail()
                if ntfy.configured(self.db.settings()) and self.db.settings().get("ntfy_command_topic"):
                    await self.check_ntfy()
                if t - last_report > 60:
                    last_report = t
                    await self.maybe_daily_report()
                if t - last_cleanup > 3600:
                    last_cleanup = t
                    await asyncio.to_thread(self.cleanup)
            except Exception:
                log.exception("background loop error")
            await asyncio.sleep(interval)

    async def check_ntfy(self) -> None:
        s = self.db.settings()
        since = self.db.state("ntfy_since")
        if not since:  # first run: ignore anything published before now
            since = self.db.state("ntfy_since", str(int(dt.datetime.now().timestamp())))
        try:
            messages = await ntfy.poll(s, since)
        except Exception as exc:
            log.warning("ntfy poll failed: %s", exc)
            return
        for msg in messages:
            self.db.state("ntfy_since", msg["id"])
            cmd = emailprint.MailIn(sender="ntfy", subject=(msg.get("message") or "").strip()[:200],
                                    message_id=msg["id"])
            att = msg.get("attachment")
            if att and att.get("url"):
                try:
                    cmd.files.append((att.get("name") or "file", await ntfy.download(att["url"])))
                except Exception as exc:
                    await self.push("無法下載附件", str(exc))
                    continue
            command, cmd.args = emailprint.parse_subject(cmd.subject)
            if cmd.files:
                cmd.command = "print"
                cmd.subject = att.get("name") or "檔案"
            elif command == "print_text":
                cmd.command, cmd.body = "print_text", cmd.subject.split(None, 1)[1] if len(cmd.subject.split(None, 1)) > 1 else ""
                cmd.command = cmd.command if cmd.body else "help"
            else:
                cmd.command = command or "help"
            try:
                await self.handle_mail(cmd)
            except Exception:
                log.exception("handling ntfy command failed")

    async def check_mail(self) -> None:
        allowed = self.db.settings()["email_allowed_senders"]
        try:
            mails = await asyncio.to_thread(emailprint.poll, allowed)
        except Exception as exc:
            log.warning("IMAP poll failed: %s", exc)
            return
        for mail in mails:
            try:
                await self.handle_mail(mail)
            except Exception:
                log.exception("handling email from %s failed", mail.sender)

    def cleanup(self) -> int:
        days = int(self.db.settings()["retention_days"])
        cutoff = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)).isoformat(timespec="seconds")
        removed = 0
        for job in self.db.all(f"SELECT * FROM jobs WHERE state IN {FINAL_JOB_STATES} AND updated_at<? AND path!=''",
                               (cutoff,)):
            Path(job["path"]).unlink(missing_ok=True)
            self.db.execute("UPDATE jobs SET path='' WHERE id=?", (job["id"],))
            removed += 1
        for scan in self.db.all("SELECT * FROM scans WHERE updated_at<? AND image_path IS NOT NULL", (cutoff,)):
            Path(scan["image_path"]).unlink(missing_ok=True)
            imaging.original_path(Path(scan["image_path"])).unlink(missing_ok=True)
            self.db.execute("DELETE FROM scans WHERE id=?", (scan["id"],))
            removed += 1
        return removed


def create_app(data_dir: Path, background: bool = True) -> FastAPI:
    platform = Platform(data_dir)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        platform.loop = asyncio.get_running_loop()
        task = asyncio.create_task(platform.background()) if background else None
        yield
        if task:
            task.cancel()

    app = FastAPI(title="EPSON L4260 雲端事務機", version="0.1.0", lifespan=lifespan)
    app.state.platform = platform
    app.state.host = None  # set by whoever runs the server: "0.0.0.0" means other computers can connect
    db = platform.db
    app.add_middleware(LanGate, db=db)

    # -------------------------------------------------------------- auth
    def bearer(authorization: str | None) -> str:
        if not authorization or not authorization.lower().startswith("bearer "):
            raise HTTPException(401, "需要 API token", headers={"WWW-Authenticate": "Bearer"})
        return authorization.split(" ", 1)[1].strip()

    def user_auth(authorization: str | None = Header(None)) -> dict:
        user = db.user_by_token(bearer(authorization))
        if not user:
            raise HTTPException(401, "API token 無效")
        return user

    def admin_auth(user: dict = Depends(user_auth)) -> dict:
        if user["role"] != "admin":
            raise HTTPException(403, "需要管理員權限")
        return user

    def device_auth(authorization: str | None = Header(None)) -> dict:
        dev = db.device_by_token(bearer(authorization))
        if not dev:
            raise HTTPException(401, "裝置 token 無效")
        return dev

    def own_job(job_id: str, user: dict) -> dict:
        job = db.one("SELECT * FROM jobs WHERE id=?", (job_id,))
        if not job or (user["role"] != "admin" and job["user_id"] not in (user["id"], None)):
            raise HTTPException(404, "找不到工作")
        return job

    def own_scan(scan_id: str, user: dict) -> dict:
        scan = db.one("SELECT * FROM scans WHERE id=?", (scan_id,))
        if not scan or (user["role"] != "admin" and scan["user_id"] != user["id"]):
            raise HTTPException(404, "找不到掃描")
        return scan

    # -------------------------------------------------------------- misc
    @app.get("/healthz")
    def healthz():
        return {"ok": True, "devices_online": sum(platform.hub.online(d["id"]) for d in db.devices())}

    @app.get("/api/me")
    def me(user: dict = Depends(user_auth)):
        return {"id": user["id"], "name": user["name"], "role": user["role"]}

    # -------------------------------------------------------------- devices
    @app.get("/api/devices")
    def list_devices(user: dict = Depends(user_auth)):
        return [platform.device_view(d) for d in db.devices()]

    @app.get("/api/devices/{device_id}")
    def get_device(device_id: str, user: dict = Depends(user_auth)):
        return platform.device_view(platform.pick_device(device_id))

    @app.get("/api/devices/{device_id}/ink-history")
    def ink_history(device_id: str, limit: int = Query(200, le=2000), user: dict = Depends(user_auth)):
        rows = db.all("SELECT at, levels_json FROM ink_history WHERE device_id=? ORDER BY at DESC LIMIT ?",
                      (device_id, limit))
        return [{"at": r["at"], "levels": json.loads(r["levels_json"])} for r in reversed(rows)]

    @app.post("/api/devices/{device_id}/identify")
    async def identify(device_id: str, user: dict = Depends(user_auth)):
        if not await platform.hub.send(device_id, {"type": "identify"}):
            raise HTTPException(409, "印表機離線")
        return {"ok": True}

    @app.post("/api/devices/{device_id}/maintenance")
    async def maintenance(device_id: str, kind: Literal["keep", "nozzle"] = "keep", user: dict = Depends(user_auth)):
        if not await platform.hub.send(device_id, {"type": "maintenance", "kind": kind}):
            raise HTTPException(409, "印表機離線")
        return {"ok": True}

    @app.post("/api/devices", status_code=201)
    def add_device(body: DeviceIn, user: dict = Depends(admin_auth)):
        dev, token = db.create_device(body.name)
        return {"id": dev["id"], "name": dev["name"], "token": token}

    # -------------------------------------------------------------- jobs
    @app.post("/api/jobs", status_code=201)
    async def upload_job(file: UploadFile = File(...), device_id: str | None = Form(None),
                         title: str | None = Form(None), options: str = Form("{}"), hold: bool | None = Form(None),
                         not_before: dt.datetime | None = Form(None),
                         repeat: Literal["none", "daily", "weekly"] = Form("none"), user: dict = Depends(user_auth)):
        data = await file.read(MAX_UPLOAD + 1)
        if len(data) > MAX_UPLOAD:
            raise HTTPException(413, "檔案超過 50 MB")
        try:
            opts = PrintOptions(**json.loads(options or "{}"))
        except ValueError as exc:
            raise HTTPException(422, f"列印選項錯誤：{exc}")
        dev = platform.pick_device(device_id)
        name = file.filename or "upload.pdf"
        return await platform.create_job(user_id=user["id"], device_id=dev["id"], title=title or name,
                                         filename=name, data=data, options=opts, hold=hold, not_before=not_before,
                                         repeat=repeat)

    @app.post("/api/jobs/text", status_code=201)
    async def text_job(body: TextJob, user: dict = Depends(user_auth)):
        dev = platform.pick_device(body.device_id)
        return await platform.create_job(user_id=user["id"], device_id=dev["id"], title=body.title,
                                         filename="text.txt", data=body.text.encode("utf-8"), options=body.options,
                                         hold=body.hold, not_before=body.not_before, repeat=body.repeat,
                                         source="text")

    @app.get("/api/jobs")
    def list_jobs(state: str | None = None, limit: int = Query(50, le=500), user: dict = Depends(user_auth)):
        sql, args = "SELECT * FROM jobs WHERE 1=1", []
        if user["role"] != "admin":
            sql += " AND (user_id=? OR user_id IS NULL)"
            args.append(user["id"])
        if state:
            sql += " AND state=?"
            args.append(state)
        sql += " ORDER BY created_at DESC LIMIT ?"
        args.append(limit)
        return [platform.job_view(j) for j in db.all(sql, tuple(args))]

    @app.get("/api/jobs/{job_id}")
    def get_job(job_id: str, user: dict = Depends(user_auth)):
        return platform.job_view(own_job(job_id, user))

    @app.post("/api/jobs/{job_id}/release")
    async def release(job_id: str, user: dict = Depends(user_auth)):
        job = own_job(job_id, user)
        if job["state"] != "held":
            raise HTTPException(409, f"工作狀態是 {job['state']}，不能放行")
        platform.update_job(job_id, state="queued", detail="已放行")
        await platform.emit("job.updated", f"「{job['title']}」已放行", job["device_id"], job_id, {"state": "queued"})
        await platform.dispatch(job["device_id"])
        return platform.job_view(db.one("SELECT * FROM jobs WHERE id=?", (job_id,)))

    @app.post("/api/jobs/{job_id}/cancel")
    async def cancel(job_id: str, user: dict = Depends(user_auth)):
        job = own_job(job_id, user)
        if job["state"] not in ("held", "queued"):
            raise HTTPException(409, "工作已送往印表機，請在印表機上取消")
        platform.update_job(job_id, state="canceled", detail="已取消", repeat="none")
        await platform.emit("job.updated", f"「{job['title']}」已取消", job["device_id"], job_id, {"state": "canceled"})
        return platform.job_view(db.one("SELECT * FROM jobs WHERE id=?", (job_id,)))

    @app.post("/api/jobs/{job_id}/reprint", status_code=201)
    async def reprint(job_id: str, user: dict = Depends(user_auth)):
        job = own_job(job_id, user)
        if not job["path"] or not Path(job["path"]).exists():
            raise HTTPException(410, "檔案已依保存期限刪除，無法再印")
        dev = platform.pick_device(job["device_id"])
        return await platform.create_job(user_id=user["id"], device_id=dev["id"], title=job["title"],
                                         filename=job["filename"], data=Path(job["path"]).read_bytes(),
                                         options=PrintOptions(**json.loads(job["options_json"])), hold=False,
                                         not_before=None, source=job["source"])

    @app.get("/api/jobs/{job_id}/preview")
    async def job_preview(job_id: str, page: int = Query(1, ge=1), user: dict = Depends(user_auth)):
        job = own_job(job_id, user)
        if not job["path"] or not Path(job["path"]).exists():
            raise HTTPException(410, "檔案已依保存期限刪除")
        opts = PrintOptions(**json.loads(job["options_json"]))
        pages = await asyncio.to_thread(imaging.load_pages, Path(job["path"]), 60, opts.paper)
        if page > len(pages):
            raise HTTPException(404, "沒有這一頁")
        img = pages[page - 1] if opts.color else pages[page - 1].convert("L")
        return Response(imaging.encode(img, "jpg", 75), media_type="image/jpeg")

    # -------------------------------------------------------------- scans & copies
    @app.post("/api/scans", status_code=201)
    async def request_scan(body: ScanRequest, user: dict = Depends(user_auth)):
        dev = platform.pick_device(body.device_id)
        if body.batch_id and not db.one("SELECT 1 FROM scans WHERE batch_id=?", (body.batch_id,)):
            raise HTTPException(404, "找不到要接續的掃描")
        return await platform.create_scan(user_id=user["id"], device_id=dev["id"], options=body.options,
                                          batch_id=body.batch_id)

    @app.get("/api/scans")
    def list_scans(limit: int = Query(50, le=500), user: dict = Depends(user_auth)):
        sql = "SELECT * FROM scans WHERE purpose='scan'" + ("" if user["role"] == "admin" else " AND user_id=?")
        args = () if user["role"] == "admin" else (user["id"],)
        return [platform.scan_view(s) for s in db.all(sql + " ORDER BY created_at DESC LIMIT ?", (*args, limit))]

    @app.get("/api/scans/{scan_id}")
    def get_scan(scan_id: str, user: dict = Depends(user_auth)):
        return platform.scan_view(own_scan(scan_id, user))

    @app.get("/api/scans/{scan_id}/file")
    async def scan_file(scan_id: str, format: Literal["pdf", "png", "jpg"] | None = None,
                        user: dict = Depends(user_auth)):
        scan = own_scan(scan_id, user)
        if scan["state"] != "completed" or not scan["image_path"]:
            raise HTTPException(409, "掃描尚未完成")
        fmt = format or ScanOptions(**json.loads(scan["options_json"])).format
        img = Image.open(scan["image_path"])
        if fmt == "pdf":
            data, media = await asyncio.to_thread(imaging.images_to_pdf, [img], scan["dpi"] or 200), "application/pdf"
        else:
            data, media = imaging.encode(img, fmt), "image/png" if fmt == "png" else "image/jpeg"
        name = f"{scan['title'] or scan_id}.{fmt}"
        return Response(data, media_type=media,
                        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{_quote(name)}"})

    @app.get("/api/scans/{scan_id}/preview")
    def scan_preview(scan_id: str, user: dict = Depends(user_auth)):
        scan = own_scan(scan_id, user)
        if not scan["image_path"]:
            raise HTTPException(409, "掃描尚未完成")
        img = Image.open(scan["image_path"]).convert("RGB")
        img.thumbnail((800, 800))
        return Response(imaging.encode(img, "jpg", 75), media_type="image/jpeg")

    @app.post("/api/scans/{scan_id}/rotate")
    async def rotate_scan(scan_id: str, body: RotateIn, user: dict = Depends(user_auth)):
        """Turn a scanned page clockwise. The stored image itself is rotated (lossless PNG), so the preview,
        the single-page download and the merged PDF all follow."""
        scan = editable_scan(scan_id, user)

        def turn() -> None:
            path = keep_original(scan)
            with Image.open(path) as img:
                rotated = img.rotate(-body.degrees, expand=True)
            rotated.save(path)

        await asyncio.to_thread(turn)
        return platform.scan_view(platform.update_scan(scan_id))

    def editable_scan(scan_id: str, user: dict) -> dict:
        scan = own_scan(scan_id, user)
        if scan["state"] != "completed" or not scan["image_path"]:
            raise HTTPException(409, "掃描尚未完成")
        return scan

    def keep_original(scan: dict) -> Path:
        """Before the first rotate/crop, keep a copy of the untouched scan so it can be restored."""
        import shutil

        path = Path(scan["image_path"])
        backup = imaging.original_path(path)
        if not backup.exists():
            shutil.copyfile(path, backup)
        return path

    @app.post("/api/scans/{scan_id}/crop")
    async def crop_scan(scan_id: str, body: CropIn, user: dict = Depends(user_auth)):
        """Cut the page down to a box chosen on the preview (fractions, so any preview size works)."""
        scan = editable_scan(scan_id, user)
        if body.right - body.left < 0.03 or body.bottom - body.top < 0.03:
            raise HTTPException(422, "剪裁範圍太小，請把框拉大一點")

        def cut() -> None:
            path = keep_original(scan)
            with Image.open(path) as img:
                cropped = imaging.crop_fraction(img, body.left, body.top, body.right, body.bottom)
            cropped.save(path)

        await asyncio.to_thread(cut)
        return platform.scan_view(platform.update_scan(scan_id))

    @app.get("/api/scans/{scan_id}/content-box")
    async def scan_content_box(scan_id: str, user: dict = Depends(user_auth)):
        """Suggested crop: the area that is not white scanner background, as fractions."""
        scan = editable_scan(scan_id, user)

        def find() -> dict:
            with Image.open(scan["image_path"]) as img:
                box = imaging.content_box(img)
                w, h = img.size
            if not box:
                return {"left": 0.0, "top": 0.0, "right": 1.0, "bottom": 1.0, "found": False}
            return {"left": box[0] / w, "top": box[1] / h, "right": box[2] / w, "bottom": box[3] / h, "found": True}

        return await asyncio.to_thread(find)

    @app.post("/api/scans/{scan_id}/restore")
    async def restore_scan(scan_id: str, user: dict = Depends(user_auth)):
        """Undo every rotate and crop: put the untouched scan back."""
        scan = editable_scan(scan_id, user)
        path = Path(scan["image_path"])
        backup = imaging.original_path(path)
        if not backup.exists():
            raise HTTPException(409, "這一頁沒有修改過")
        await asyncio.to_thread(backup.replace, path)
        return platform.scan_view(platform.update_scan(scan_id))

    @app.get("/api/batches/{batch_id}/pdf")
    async def batch_pdf(batch_id: str, order: str | None = Query(None, description="page ids, comma separated"),
                        user: dict = Depends(user_auth)):
        first = db.one("SELECT * FROM scans WHERE batch_id=? ORDER BY created_at LIMIT 1", (batch_id,))
        if not first:
            raise HTTPException(404, "找不到掃描")
        own_scan(first["id"], user)
        ids = [i for i in (order or "").split(",") if i.strip()]
        images, dpi = platform.batch_images(batch_id, [i.strip() for i in ids] or None)
        if ids:
            first = db.one("SELECT * FROM scans WHERE id=?", (ids[0].strip(),)) or first
        data = await asyncio.to_thread(imaging.images_to_pdf, images, dpi)
        name = f"{first['title'] or batch_id}.pdf"
        return Response(data, media_type="application/pdf",
                        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{_quote(name)}"})

    @app.delete("/api/scans/{scan_id}", status_code=204)
    def delete_scan(scan_id: str, user: dict = Depends(user_auth)):
        scan = own_scan(scan_id, user)
        if scan["image_path"]:
            Path(scan["image_path"]).unlink(missing_ok=True)
            imaging.original_path(Path(scan["image_path"])).unlink(missing_ok=True)
        db.execute("DELETE FROM scans WHERE id=?", (scan_id,))

    @app.post("/api/copy", status_code=201)
    async def copy(body: CopyRequest, user: dict = Depends(user_auth)):
        dev = platform.pick_device(body.device_id)
        return await platform.create_scan(
            user_id=user["id"], device_id=dev["id"], purpose="copy",
            options=ScanOptions(dpi=body.dpi, mode="color" if body.color else "gray", format="png"),
            purpose_data={"copies": body.copies, "color": body.color, "enhance": body.enhance})

    @app.post("/api/idcopy", status_code=201)
    async def idcopy(body: IdCopyRequest, user: dict = Depends(user_auth)):
        dev = platform.pick_device(body.device_id)
        if body.side == "back" and not body.session_id:
            raise HTTPException(422, "掃描背面時需要正面回傳的 session_id")
        scan = await platform.create_scan(
            user_id=user["id"], device_id=dev["id"], purpose="idcopy", batch_id=body.session_id,
            options=ScanOptions(dpi=300, mode="color" if body.color else "gray", format="png"),
            purpose_data={"side": body.side, "watermark": body.watermark, "copies": body.copies, "color": body.color})
        scan["session_id"] = scan["batch_id"]
        return scan

    # -------------------------------------------------------------- copy colour calibration
    @app.get("/api/calibration")
    def calibration(device_id: str | None = None, user: dict = Depends(user_auth)):
        dev = platform.pick_device(device_id)
        p = platform.color_profile(dev["id"])
        summary = {k: p[k] for k in ("created_at", "delta_e_before", "delta_e_after", "patches")} if p else None
        return {"device_id": dev["id"], "enabled": db.settings()["copy_color_calibration"], "profile": summary}

    @app.post("/api/calibration/chart", status_code=201)
    async def calibration_chart(device_id: str | None = None, user: dict = Depends(admin_auth)):
        dev = platform.pick_device(device_id)
        page = await asyncio.to_thread(colorcal.chart_page, 300)
        return await platform.create_job(user_id=user["id"], device_id=dev["id"], title="色彩校正頁",
                                         filename="color-chart.png", data=imaging.encode(page, "png"),
                                         options=PrintOptions(color=True, fit="none"), hold=False,
                                         not_before=None, source="calibration")

    @app.post("/api/calibration/scan", status_code=201)
    async def calibration_scan(device_id: str | None = None, user: dict = Depends(admin_auth)):
        dev = platform.pick_device(device_id)
        return await platform.create_scan(user_id=user["id"], device_id=dev["id"], purpose="calibrate",
                                          options=ScanOptions(dpi=150, mode="color", format="png"))

    @app.delete("/api/calibration", status_code=204)
    def calibration_reset(device_id: str | None = None, user: dict = Depends(admin_auth)):
        dev = platform.pick_device(device_id)
        db.execute("DELETE FROM settings WHERE key=?", (f"_color_profile:{dev['id']}",))

    # -------------------------------------------------------------- admin
    @app.get("/api/events")
    def events(after: int = 0, limit: int = Query(100, le=1000), user: dict = Depends(user_auth)):
        rows = db.all("SELECT * FROM events WHERE seq>? ORDER BY seq DESC LIMIT ?", (after, limit))
        for r in rows:
            r["data"] = json.loads(r.pop("data_json")) if r.get("data_json") else None
        return rows

    @app.get("/api/settings")
    def get_settings(user: dict = Depends(user_auth)):
        s = db.settings()
        if user["role"] != "admin":  # the topic names are the push password
            s.pop("ntfy_topic", None)
            s.pop("ntfy_command_topic", None)
        return s

    @app.put("/api/settings")
    async def put_settings(values: dict[str, Any], user: dict = Depends(admin_auth)):
        s = db.update_settings(values)
        for dev in db.devices():
            await platform.hub.send(dev["id"], {"type": "config", "config": {
                "maintenance_enabled": s["maintenance_enabled"], "maintenance_days": s["maintenance_days"]}})
        return s

    def channels_ready() -> None:
        s = db.settings()
        if not ((s["email_notify_to"] and mailer.configured()) or ntfy.configured(s)):
            raise HTTPException(409, "還沒有設定通知管道：在設定頁按「啟用手機推播」，或設定 Email（見 docs/deploy.md）")

    @app.post("/api/email/test")
    async def email_test(user: dict = Depends(admin_auth)):
        channels_ready()
        dev = db.devices()
        text = "這是測試通知。收到代表通知已設定完成。\n\n" + (platform.status_summary(dev[0]) if dev else "")
        sent = await platform.broadcast("[印表機] 測試通知", text)
        if not sent:
            raise HTTPException(502, "傳送失敗，請看伺服器記錄")
        return {"sent_to": sent}

    @app.post("/api/email/report")
    async def email_report(user: dict = Depends(admin_auth)):
        channels_ready()
        sent = await platform.send_daily_report()
        if not sent:
            raise HTTPException(502, "傳送失敗，請看伺服器記錄")
        return {"sent_to": sent}

    @app.post("/api/ntfy/setup")
    async def ntfy_setup(body: dict[str, Any] | None = None, user: dict = Depends(admin_auth)):
        """Create the two secret topics (kept if they exist; ``{"rotate": true}`` makes new ones)."""
        s = db.settings()
        rotate = bool((body or {}).get("rotate"))
        values = {"ntfy_server": (body or {}).get("server") or s["ntfy_server"] or ntfy.DEFAULT_SERVER,
                  "ntfy_topic": s["ntfy_topic"] if s["ntfy_topic"] and not rotate else ntfy.new_topic("notify"),
                  "ntfy_command_topic": s["ntfy_command_topic"] if s["ntfy_command_topic"] and not rotate
                  else ntfy.new_topic("cmd")}
        if values["ntfy_command_topic"] != s["ntfy_command_topic"]:
            db.state("ntfy_since", str(int(dt.datetime.now().timestamp())))
        s = db.update_settings(values)
        return ntfy_info(s)

    def ntfy_info(s: dict) -> dict:
        server = ntfy.server_url(s)
        host = server.split("://", 1)[-1]
        return {"server": server, "topic": s["ntfy_topic"], "command_topic": s["ntfy_command_topic"],
                "subscribe_url": f"{server}/{s['ntfy_topic']}", "app_link": f"ntfy://{host}/{s['ntfy_topic']}",
                "command_url": f"{server}/{s['ntfy_command_topic']}",
                "command_app_link": f"ntfy://{host}/{s['ntfy_command_topic']}"}

    @app.get("/api/ntfy/qr")
    def ntfy_qr(which: Literal["notify", "command"] = "notify", user: dict = Depends(admin_auth)):
        import qrcode

        s = db.settings()
        if not ntfy.configured(s):
            raise HTTPException(404, "尚未啟用手機推播")
        info = ntfy_info(s)
        img = qrcode.make(info["subscribe_url"] if which == "notify" else info["command_url"], box_size=8, border=2)
        buf = io.BytesIO()
        img.save(buf, "PNG")
        return Response(buf.getvalue(), media_type="image/png", headers={"Cache-Control": "no-store"})

    @app.get("/api/ntfy")
    def ntfy_get(user: dict = Depends(admin_auth)):
        s = db.settings()
        if not ntfy.configured(s):
            raise HTTPException(404, "尚未啟用手機推播")
        return ntfy_info(s)
    @app.get("/api/email/report", response_class=Response)
    def email_report_preview(user: dict = Depends(user_auth)):
        subject, text = platform.daily_report()
        return Response(f"{subject}\n\n{text}", media_type="text/plain; charset=utf-8")

    @app.get("/api/webhooks")
    def list_hooks(user: dict = Depends(admin_auth)):
        return [{k: v for k, v in h.items() if k != "secret"} for h in db.all("SELECT * FROM webhooks")]

    @app.post("/api/webhooks", status_code=201)
    def add_hook(body: WebhookIn, user: dict = Depends(admin_auth)):
        hook = {"id": new_id(), "url": body.url, "events": body.events, "secret": secrets.token_hex(16),
                "created_at": now()}
        db.execute("INSERT INTO webhooks VALUES (:id,:url,:events,:secret,:created_at)", hook)
        return hook  # the secret is shown once

    @app.delete("/api/webhooks/{hook_id}", status_code=204)
    def del_hook(hook_id: str, user: dict = Depends(admin_auth)):
        db.execute("DELETE FROM webhooks WHERE id=?", (hook_id,))

    # -------------------------------------------------------------- local network sharing
    def lan_urls(request: Request) -> list[str]:
        port = request.url.port or 80
        return [f"http://{ip}:{port}" for ip in lan_addresses()]

    def lan_share(rotate: bool = False) -> dict:
        """The one link everybody on the network can use: a shared member login behind a short code."""
        share = db.state("lan_share") or {}
        guest = db.one("SELECT * FROM users WHERE id=?", (share.get("user_id"),)) if share else None
        if rotate or not guest or not db.user_by_token(share.get("token", "")):
            if guest:
                token = db.reset_token("users", guest["id"])
            else:
                guest, token = db.create_user(LAN_GUEST, "member")
            share = {"user_id": guest["id"], "token": token,
                     "code": "".join(secrets.choice(SHARE_ALPHABET) for _ in range(6))}
            db.state("lan_share", share)
        return share

    def share_view(request: Request, share: dict) -> dict | None:
        import base64

        import qrcode

        urls = lan_urls(request)
        if not urls:
            return None
        link = f"{urls[0]}/j/{share['code']}"
        buf = io.BytesIO()
        qrcode.make(link, box_size=8, border=2).save(buf, "PNG")
        return {"code": share["code"], "url": link, "base": urls[0],
                "qr": "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()}

    @app.get("/api/lan")
    def lan_get(request: Request, user: dict = Depends(admin_auth)):
        host = request.app.state.host
        enabled = db.settings()["lan_enabled"]
        return {"enabled": enabled, "urls": lan_urls(request),
                "listening": None if host is None else host in ("0.0.0.0", "::", ""),
                "share": share_view(request, lan_share()) if enabled else None,
                "share_user_id": (db.state("lan_share") or {}).get("user_id")}

    @app.post("/api/lan/share/rotate")
    def lan_share_rotate(request: Request, user: dict = Depends(admin_auth)):
        return share_view(request, lan_share(rotate=True))

    join_failures: dict[str, list[float]] = {}

    @app.get("/j/{code}", include_in_schema=False)
    def join(code: str, request: Request):
        """Short link / code for the shared login: redirects into the app with the token in the URL fragment."""
        import time as _time

        from fastapi.responses import HTMLResponse, RedirectResponse

        ip = request.client.host if request.client else "?"
        recent = [t for t in join_failures.get(ip, []) if _time.monotonic() - t < 600]
        if len(recent) >= 20:
            return HTMLResponse("<meta charset='utf-8'>嘗試太多次，請 10 分鐘後再試。", status_code=429)
        share = db.state("lan_share") or {}
        if (share.get("code") and secrets.compare_digest(code.strip().upper(), share["code"])
                and db.user_by_token(share.get("token", ""))):
            return RedirectResponse(f"/#token={share['token']}", status_code=302,
                                    headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
        join_failures[ip] = recent + [_time.monotonic()]
        return HTMLResponse(JOIN_BAD_PAGE, status_code=404)

    @app.post("/api/lan/invite", status_code=201)
    def lan_invite(body: InviteIn, request: Request, user: dict = Depends(admin_auth)):
        import base64

        import qrcode

        urls = lan_urls(request)
        if not urls:
            raise HTTPException(409, "這台電腦沒有連上區域網路（找不到區網 IP）")
        new_user, token = db.create_user(body.name, "member")
        link = f"{urls[0]}/#token={token}"
        buf = io.BytesIO()
        qrcode.make(link, box_size=7, border=2).save(buf, "PNG")
        return {"id": new_user["id"], "name": new_user["name"], "url": link,
                "qr": "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()}

    @app.get("/api/users")
    def list_users(user: dict = Depends(admin_auth)):
        return db.all("SELECT id, name, role, created_at FROM users ORDER BY created_at")

    @app.delete("/api/users/{user_id}", status_code=204)
    def del_user(user_id: str, user: dict = Depends(admin_auth)):
        if user_id == user["id"]:
            raise HTTPException(409, "不能刪除自己")
        db.execute("DELETE FROM users WHERE id=?", (user_id,))

    @app.post("/api/users", status_code=201)
    def add_user(body: UserIn, user: dict = Depends(admin_auth)):
        new_user, token = db.create_user(body.name, body.role)
        return {"id": new_user["id"], "name": new_user["name"], "role": new_user["role"], "token": token}

    # -------------------------------------------------------------- agent side
    @app.websocket("/agent/ws")
    async def agent_ws(ws: WebSocket):
        token = (ws.headers.get("authorization") or "").removeprefix("Bearer ").strip()
        device = db.device_by_token(token) if token else None
        if not device:
            await ws.close(code=4401)
            return
        await ws.accept()
        old = platform.hub.conns.get(device["id"])
        if old:
            await old.close(code=4409)
        platform.hub.conns[device["id"]] = ws
        try:
            while True:
                msg = json.loads(await ws.receive_text())
                await platform.on_agent_message(device, msg)
        except WebSocketDisconnect:
            pass
        finally:
            if platform.hub.conns.get(device["id"]) is ws:
                platform.hub.conns.pop(device["id"], None)
                await platform.emit("device.offline", f"{device['name']} 已離線", device["id"])

    @app.get("/agent/jobs/{job_id}/file")
    def agent_job_file(job_id: str, device: dict = Depends(device_auth)):
        job = db.one("SELECT * FROM jobs WHERE id=? AND device_id=?", (job_id, device["id"]))
        if not job or not job["path"] or not Path(job["path"]).exists():
            raise HTTPException(404, "找不到工作檔案")
        return FileResponse(job["path"], filename=job["filename"])

    @app.post("/agent/scans/{scan_id}")
    async def agent_scan_upload(scan_id: str, file: UploadFile = File(...), dpi: int = Form(...),
                                seconds: float = Form(0), source: str = Form(""),
                                device: dict = Depends(device_auth)):
        scan = db.one("SELECT * FROM scans WHERE id=? AND device_id=?", (scan_id, device["id"]))
        if not scan:
            raise HTTPException(404, "找不到掃描要求")
        await platform.on_scan_uploaded(scan, await file.read(), dpi, {"seconds": seconds, "source": source})
        return {"ok": True}

    # -------------------------------------------------------------- PWA
    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers)

    if STATIC.exists():
        app.mount("/", StaticFiles(directory=STATIC, html=True), name="pwa")
    return app


def _quote(name: str) -> str:
    from urllib.parse import quote

    return quote(name)
