"""Edge agent main loop.

The agent opens an outbound WebSocket to the server (no inbound ports needed), reports printer status,
and executes commands. Device work runs on one dedicated COM-initialised thread so prints and scans never
overlap; status polling uses a second thread.

Server → agent messages: config, print, scan, maintenance, identify, ping
Agent → server messages: hello, status, job_update, scan_update, event, pong
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx
import websockets

from mfp import imaging, ipp
from mfp.agent.driver import NotSupported, PrinterDriver
from mfp.models import PrintOptions, ScanOptions

log = logging.getLogger("mfp.agent")


def _com_init() -> None:
    try:
        import pythoncom

        pythoncom.CoInitialize()
    except ImportError:  # non-Windows (tests with the fake driver)
        pass


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


class AgentState:
    """Small JSON file: last print time (for nozzle maintenance) and recent job outcomes (for reconnects)."""

    def __init__(self, path: Path):
        self.path = path
        self.data: dict[str, Any] = {"last_print_at": None, "recent_jobs": {}}
        if path.exists():
            try:
                self.data.update(json.loads(path.read_text(encoding="utf-8")))
            except ValueError:
                log.warning("state file unreadable, starting fresh: %s", path)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.data, ensure_ascii=False, indent=1), encoding="utf-8")

    def mark_printed(self) -> None:
        self.data["last_print_at"] = _now()
        self.save()

    def record_job(self, job_id: str, state: str) -> None:
        jobs = self.data.setdefault("recent_jobs", {})
        jobs[job_id] = state
        while len(jobs) > 50:
            jobs.pop(next(iter(jobs)))
        self.save()

    def idle_days(self) -> float | None:
        last = self.data.get("last_print_at")
        if not last:
            return None
        return (dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(last)).total_seconds() / 86400


class Agent:
    def __init__(self, driver: PrinterDriver, server: str, token: str, state_path: Path,
                 status_interval: float = 15.0, maintenance_check_s: float = 3600.0):
        self.driver = driver
        self.http_base = server.rstrip("/")
        self.ws_url = self.http_base.replace("https://", "wss://").replace("http://", "ws://") + "/agent/ws"
        self.token = token
        self.state = AgentState(state_path)
        self.status_interval = status_interval
        self.maintenance_check_s = maintenance_check_s
        self.config: dict[str, Any] = {"maintenance_enabled": True, "maintenance_days": 5}
        self.device_exec = ThreadPoolExecutor(1, thread_name_prefix="device", initializer=_com_init)
        self.status_exec = ThreadPoolExecutor(1, thread_name_prefix="status", initializer=_com_init)
        self.outbox: asyncio.Queue[dict] = asyncio.Queue()
        self.last_status: dict[str, Any] | None = None
        self.connected = asyncio.Event()
        self._stop = asyncio.Event()

    # ---------------------------------------------------------------- lifecycle
    async def run(self) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            try:
                await self._session()
                backoff = 1.0
            except (OSError, websockets.WebSocketException) as exc:
                log.warning("connection lost: %s; retrying in %.0fs", exc, backoff)
            self.connected.clear()
            if self._stop.is_set():
                break
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=backoff)
            except asyncio.TimeoutError:
                pass
            backoff = min(backoff * 2, 60)

    def stop(self) -> None:
        self._stop.set()

    async def _session(self) -> None:
        headers = {"Authorization": f"Bearer {self.token}"}
        async with websockets.connect(self.ws_url, additional_headers=headers, max_size=8 * 1024 * 1024,
                                      ping_interval=20) as ws:
            log.info("connected to %s", self.ws_url)
            await ws.send(json.dumps({"type": "hello", "printer": self.driver.name,
                                      "recent_jobs": self.state.data.get("recent_jobs", {})}))
            self.connected.set()
            tasks = [asyncio.create_task(c) for c in (self._sender(ws), self._status_loop(),
                                                      self._maintenance_loop())]
            stopper = asyncio.create_task(self._stop.wait())
            try:
                receiver = asyncio.create_task(self._receiver(ws))
                done, _ = await asyncio.wait([receiver, stopper, *tasks], return_when=asyncio.FIRST_COMPLETED)
                for t in done:
                    if t is not stopper and t.exception():
                        raise t.exception()
            finally:
                for t in [*tasks, stopper]:
                    t.cancel()

    async def _sender(self, ws) -> None:
        while True:
            msg = await self.outbox.get()
            await ws.send(json.dumps(msg, ensure_ascii=False))

    def send(self, msg: dict) -> None:
        self.outbox.put_nowait(msg)

    async def _receiver(self, ws) -> None:
        async for raw in ws:
            msg = json.loads(raw)
            kind = msg.get("type")
            if kind == "config":
                self.config.update(msg.get("config", {}))
            elif kind == "print":
                asyncio.create_task(self.handle_print(msg))
            elif kind == "scan":
                asyncio.create_task(self.handle_scan(msg))
            elif kind == "maintenance":
                asyncio.create_task(self.handle_maintenance(msg.get("kind", "keep"), requested=True))
            elif kind == "identify":
                asyncio.create_task(self.handle_identify())
            elif kind == "ping":
                self.send({"type": "pong"})
            else:
                log.warning("unknown message %s", kind)

    # ---------------------------------------------------------------- status & maintenance
    async def refresh_status(self) -> dict[str, Any]:
        loop = asyncio.get_running_loop()
        status = await loop.run_in_executor(self.status_exec, self.driver.status)
        self.last_status = status
        self.send({"type": "status", "status": status, "at": _now()})
        return status

    async def _status_loop(self) -> None:
        while True:
            try:
                await self.refresh_status()
            except Exception as exc:  # keep the agent alive when the printer is unplugged
                log.warning("status failed: %s", exc)
                self.send({"type": "status", "status": {"state": "unknown", "reasons": ["agent-error"],
                                                        "alerts": [str(exc)], "ink": []}, "at": _now()})
            await asyncio.sleep(self.status_interval)

    async def _maintenance_loop(self) -> None:
        while True:
            await asyncio.sleep(self.maintenance_check_s)
            days = self.state.idle_days()
            if days is None:
                self.state.mark_printed()  # first run: start counting from now
            elif self.config.get("maintenance_enabled") and days >= float(self.config.get("maintenance_days", 5)):
                await self.handle_maintenance("keep", requested=False)

    async def handle_maintenance(self, kind: str, requested: bool) -> None:
        status = self.last_status or {}
        if ipp.needs_attention(status):
            self.send({"type": "event", "event": "maintenance.skipped",
                       "detail": "印表機需要處理，暫不執行保養", "at": _now()})
            return
        page = imaging.nozzle_pattern_page(self.driver.print_dpi) if kind == "nozzle" \
            else imaging.maintenance_page(self.driver.print_dpi)
        title = "噴嘴檢查" if kind == "nozzle" else "噴頭保養"
        loop = asyncio.get_running_loop()
        try:
            result = await loop.run_in_executor(
                self.device_exec, lambda: self.driver.print_pages([page], PrintOptions(), title, lambda s, d: None))
            self.state.mark_printed()
            self.send({"type": "event", "event": f"maintenance.{kind}", "requested": requested,
                       "detail": f"{title}已列印", "coverage": result.coverage, "at": _now()})
        except Exception as exc:
            self.send({"type": "event", "event": "maintenance.failed", "detail": str(exc), "at": _now()})
        await self.refresh_status()

    async def handle_identify(self) -> None:
        loop = asyncio.get_running_loop()
        try:
            await loop.run_in_executor(self.device_exec, self.driver.identify)
            self.send({"type": "event", "event": "identify", "detail": "印表機面板閃爍中", "at": _now()})
        except NotSupported as exc:
            self.send({"type": "event", "event": "identify.unsupported", "detail": str(exc), "at": _now()})

    # ---------------------------------------------------------------- jobs
    async def _download(self, job_id: str, suffix: str) -> Path:
        tmp = Path(tempfile.mkdtemp(prefix="mfp-job-")) / f"job{suffix}"
        async with httpx.AsyncClient(timeout=120) as client:
            async with client.stream("GET", f"{self.http_base}/agent/jobs/{job_id}/file",
                                     headers={"Authorization": f"Bearer {self.token}"}) as resp:
                resp.raise_for_status()
                with tmp.open("wb") as fh:
                    async for chunk in resp.aiter_bytes():
                        fh.write(chunk)
        return tmp

    async def handle_print(self, msg: dict) -> None:
        job_id = msg["job_id"]
        loop = asyncio.get_running_loop()

        def progress(state: str, detail: str) -> None:
            # Only the final message below (with page counts and coverage) may close the job.
            if state == "printed":
                state = "printing"
            loop.call_soon_threadsafe(self.send, {"type": "job_update", "job_id": job_id, "state": state,
                                                  "detail": detail, "at": _now()})

        path = None
        try:
            path = await self._download(job_id, Path(msg.get("filename", "job.pdf")).suffix.lower() or ".pdf")
            options = PrintOptions(**msg.get("options", {}))
            result = await loop.run_in_executor(
                self.device_exec, lambda: self.driver.print_file(path, options, msg.get("title", "CloudMFP"),
                                                                 progress))
            self.state.mark_printed()
            self.state.record_job(job_id, "printed")
            self.send({"type": "job_update", "job_id": job_id, "state": "printed", "detail": "已列印完成",
                       "pages": result.pages, "sheets": result.sheets, "coverage": result.coverage, "at": _now()})
        except Exception as exc:
            log.exception("job %s failed", job_id)
            self.state.record_job(job_id, "failed")
            self.send({"type": "job_update", "job_id": job_id, "state": "failed", "detail": str(exc), "at": _now()})
        finally:
            if path:
                path.unlink(missing_ok=True)
                path.parent.rmdir()
        await self.refresh_status()

    async def handle_scan(self, msg: dict) -> None:
        scan_id = msg["scan_id"]
        self.send({"type": "scan_update", "scan_id": scan_id, "state": "scanning", "at": _now()})
        loop = asyncio.get_running_loop()
        try:
            options = ScanOptions(**msg.get("options", {}))
            result = await loop.run_in_executor(self.device_exec, lambda: self.driver.scan(options))
            png = await loop.run_in_executor(None, lambda: imaging.encode(result.image, "png"))
            async with httpx.AsyncClient(timeout=120) as client:
                resp = await client.post(
                    f"{self.http_base}/agent/scans/{scan_id}",
                    headers={"Authorization": f"Bearer {self.token}"},
                    data={"dpi": str(result.dpi), "seconds": str(result.seconds), "source": result.source},
                    files={"file": ("scan.png", png, "image/png")})
                resp.raise_for_status()
        except Exception as exc:
            log.exception("scan %s failed", scan_id)
            self.send({"type": "scan_update", "scan_id": scan_id, "state": "failed", "detail": str(exc),
                       "at": _now()})
