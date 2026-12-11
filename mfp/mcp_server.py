"""MCP server: lets AI assistants (Claude Desktop, Claude Code, ...) use the printer through the platform API.

Run (stdio, for desktop assistants):
    MFP_SERVER=http://127.0.0.1:8080 MFP_API_TOKEN=mfpu_... python -m mfp.mcp_server
Run (HTTP, endpoint /mcp):
    python -m mfp.mcp_server --http --port 8765

Every action goes through the REST API with the user's token, so permissions, hold/release and the audit log
apply exactly as they do in the web panel.
"""
from __future__ import annotations

import argparse
import asyncio
import os
from pathlib import Path
from typing import Any, Literal

import httpx
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.utilities.types import Image

INSTRUCTIONS = """這個伺服器控制一台 EPSON L4260 事務機（列印、掃描、影印）。
- 先用 printer_status 確認印表機在線、沒有缺紙或卡紙。
- 列印會消耗紙張與墨水：使用者沒有明確要求就不要列印；不確定時用 hold=True 讓使用者在手機上放行。
- 掃描與影印需要有人把文件放在掃描器玻璃上；呼叫前先請使用者放好文件。
- 工作狀態：held 等待放行、queued 排隊、spooled 已送達印表機、printed 已印出、failed 失敗。"""

READ_ONLY = {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False}
ACTS = {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True}


class Api:
    def __init__(self, base: str | None, token: str | None, transport: httpx.AsyncBaseTransport | None = None):
        self.base = (base or "http://127.0.0.1:8080").rstrip("/")
        self.token = token
        self.transport = transport

    async def request(self, method: str, path: str, **kwargs) -> Any:
        if not self.token:
            raise ToolError("未設定 MFP_API_TOKEN，請在 MCP 設定中提供平台的 API token")
        async with httpx.AsyncClient(base_url=self.base, timeout=60, transport=self.transport,
                                     headers={"Authorization": f"Bearer {self.token}"}) as client:
            try:
                resp = await client.request(method, path, **kwargs)
            except httpx.HTTPError as exc:
                raise ToolError(f"連不到事務機平台 {self.base}：{exc}") from exc
        if resp.status_code >= 400:
            try:
                detail = resp.json().get("detail")
            except ValueError:
                detail = resp.text
            raise ToolError(f"平台回應 {resp.status_code}：{detail}")
        if resp.headers.get("content-type", "").startswith("application/json"):
            return resp.json()
        return resp.content


def _job_brief(job: dict) -> dict:
    return {k: job.get(k) for k in ("id", "title", "state", "detail", "pages", "sheets", "not_before", "created_at")} | {
        "options": job.get("options")}


def build_mcp(base: str | None = None, token: str | None = None,
              transport: httpx.AsyncBaseTransport | None = None) -> FastMCP:
    api = Api(base or os.environ.get("MFP_SERVER"), token or os.environ.get("MFP_API_TOKEN"), transport)
    mcp = FastMCP("epson-l4260", instructions=INSTRUCTIONS, version="0.1.0")

    @mcp.tool(annotations=READ_ONLY)
    async def printer_status() -> dict:
        """查詢印表機是否在線、目前狀態、需要處理的問題（缺紙、卡紙…）與四色墨水剩餘百分比。"""
        devices = await api.request("GET", "/api/devices")
        if not devices:
            raise ToolError("平台上還沒有登錄任何印表機")
        out = []
        for d in devices:
            st = d.get("status") or {}
            out.append({"device_id": d["id"], "name": d["name"], "online": d["online"], "state": st.get("state"),
                        "needs_attention": st.get("reasons", []),
                        "ink_percent": {i["name"]: i["level"] for i in st.get("ink", [])},
                        "last_seen": d.get("last_seen")})
        return {"devices": out}

    @mcp.tool(annotations=ACTS)
    async def print_file(path: str, copies: int = 1, color: bool = True,
                         duplex: Literal["one-sided", "long-edge", "short-edge"] = "one-sided",
                         paper: Literal["A4", "A5", "A6", "B5", "Letter", "Legal"] = "A4",
                         hold: bool = False, title: str | None = None) -> dict:
        """列印這台電腦上的檔案（PDF、圖片、純文字）。

        Args:
            path: 檔案的完整路徑
            copies: 份數
            color: False 為黑白
            duplex: one-sided 單面、long-edge 雙面長邊翻、short-edge 雙面短邊翻
            paper: 紙張大小
            hold: True 時先保留，等使用者在手機上放行
            title: 工作名稱，預設用檔名
        """
        file = Path(path).expanduser()
        if not file.is_file():
            raise ToolError(f"找不到檔案：{file}")
        options = {"copies": copies, "color": color, "duplex": duplex, "paper": paper}
        import json

        job = await api.request("POST", "/api/jobs",
                                files={"file": (file.name, file.read_bytes())},
                                data={"options": json.dumps(options), "hold": str(hold).lower(),
                                      "title": title or file.name})
        return _job_brief(job)

    @mcp.tool(annotations=ACTS)
    async def print_text(text: str, title: str = "文字列印", copies: int = 1, color: bool = False,
                         duplex: Literal["one-sided", "long-edge", "short-edge"] = "one-sided",
                         hold: bool = False) -> dict:
        """把一段文字排版成 A4 後列印（支援中文），適合清單、筆記、AI 產生的內容。"""
        job = await api.request("POST", "/api/jobs/text", json={
            "text": text, "title": title, "hold": hold,
            "options": {"copies": copies, "color": color, "duplex": duplex}})
        return _job_brief(job)

    @mcp.tool(annotations=READ_ONLY)
    async def list_jobs(state: Literal["held", "queued", "sent", "spooled", "printing", "printed", "failed",
                                       "canceled"] | None = None, limit: int = 20) -> dict:
        """列出最近的列印工作，可依狀態篩選。"""
        params = {"limit": limit} | ({"state": state} if state else {})
        return {"jobs": [_job_brief(j) for j in await api.request("GET", "/api/jobs", params=params)]}

    @mcp.tool(annotations=READ_ONLY)
    async def get_job(job_id: str) -> dict:
        """查詢單一列印工作的狀態。"""
        return _job_brief(await api.request("GET", f"/api/jobs/{job_id}"))

    @mcp.tool(annotations=ACTS)
    async def release_job(job_id: str) -> dict:
        """放行一個保留中（held）的工作，讓它開始列印。"""
        return _job_brief(await api.request("POST", f"/api/jobs/{job_id}/release"))

    @mcp.tool(annotations={"readOnlyHint": False, "destructiveHint": True, "openWorldHint": False})
    async def cancel_job(job_id: str) -> dict:
        """取消一個還沒送到印表機的工作（held 或 queued）。"""
        return _job_brief(await api.request("POST", f"/api/jobs/{job_id}/cancel"))

    async def _wait_scan(scan_id: str, timeout: float) -> dict:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while loop.time() < deadline:
            scan = await api.request("GET", f"/api/scans/{scan_id}")
            if scan["state"] in ("completed", "failed"):
                return scan
            await asyncio.sleep(1.0)
        raise ToolError(f"等候掃描逾時（{timeout:.0f} 秒），掃描 {scan_id} 仍在進行，可稍後用 list_scans 查看")

    @mcp.tool(annotations=ACTS)
    async def scan_document(dpi: int = 200, mode: Literal["color", "gray", "bw"] = "color",
                            fmt: Literal["pdf", "png", "jpg"] = "pdf", autocrop: bool = False,
                            save_to: str | None = None, batch_id: str | None = None,
                            wait_seconds: float = 180) -> list:
        """掃描放在玻璃上的文件，回傳預覽圖；可另存檔案。呼叫前請先確認使用者已把文件放好。

        Args:
            dpi: 解析度，文件 200、照片 300 以上
            mode: color 彩色、gray 灰階、bw 黑白
            fmt: save_to 的檔案格式
            autocrop: 自動裁掉空白邊（收據、卡片）
            save_to: 要存檔的完整路徑；不填就只回傳預覽
            batch_id: 填入上一頁的 batch_id 可接成同一份多頁文件
            wait_seconds: 最多等候秒數
        """
        scan = await api.request("POST", "/api/scans", json={
            "options": {"dpi": dpi, "mode": mode, "format": fmt, "autocrop": autocrop}, "batch_id": batch_id})
        scan = await _wait_scan(scan["id"], wait_seconds)
        if scan["state"] == "failed":
            raise ToolError(f"掃描失敗：{scan.get('detail')}")
        info = {"scan_id": scan["id"], "batch_id": scan["batch_id"], "title": scan["title"],
                "detail": scan["detail"]}
        if save_to:
            target = Path(save_to).expanduser()
            if batch_id and fmt == "pdf":
                data = await api.request("GET", f"/api/batches/{scan['batch_id']}/pdf")
            else:
                data = await api.request("GET", f"/api/scans/{scan['id']}/file", params={"format": fmt})
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            info["saved_to"] = str(target)
        preview = await api.request("GET", f"/api/scans/{scan['id']}/preview")
        import json

        return [json.dumps(info, ensure_ascii=False), Image(data=preview, format="jpeg")]

    @mcp.tool(annotations=READ_ONLY)
    async def list_scans(limit: int = 10) -> dict:
        """列出最近的掃描（含 AI 命名、分類與摘要）。"""
        scans = await api.request("GET", "/api/scans", params={"limit": limit})
        return {"scans": [{"scan_id": s["id"], "batch_id": s["batch_id"], "title": s["title"], "state": s["state"],
                           "created_at": s["created_at"], "ai": (s.get("meta") or {}).get("ai")} for s in scans]}

    @mcp.tool(annotations=ACTS)
    async def copy_document(copies: int = 1, color: bool = True, enhance: bool = False,
                            wait_seconds: float = 180) -> dict:
        """影印放在玻璃上的文件：掃描後自動列印。enhance=True 會去掉泛黃底色、讓字更清楚。"""
        scan = await api.request("POST", "/api/copy", json={"copies": copies, "color": color, "enhance": enhance})
        scan = await _wait_scan(scan["id"], wait_seconds)
        if scan["state"] == "failed":
            raise ToolError(f"影印時掃描失敗：{scan.get('detail')}")
        jobs = await api.request("GET", "/api/jobs", params={"limit": 5})
        job = next((j for j in jobs if j["source"] == "copy"), None)
        return {"scan": scan["detail"], "job": _job_brief(job) if job else None}

    @mcp.tool(annotations=ACTS)
    async def printer_maintenance(kind: Literal["keep", "nozzle"] = "keep") -> dict:
        """列印保養頁：keep 為防止噴頭乾掉的小色塊，nozzle 為噴嘴檢查頁。"""
        devices = await api.request("GET", "/api/devices")
        online = [d for d in devices if d["online"]]
        if not online:
            raise ToolError("印表機離線")
        await api.request("POST", f"/api/devices/{online[0]['id']}/maintenance", params={"kind": kind})
        return {"ok": True, "kind": kind}

    @mcp.tool(annotations=READ_ONLY)
    async def ink_history(limit: int = 50) -> dict:
        """墨水剩餘量的歷史紀錄，可用來估計何時需要補墨。"""
        devices = await api.request("GET", "/api/devices")
        if not devices:
            raise ToolError("平台上還沒有登錄任何印表機")
        rows = await api.request("GET", f"/api/devices/{devices[0]['id']}/ink-history", params={"limit": limit})
        return {"device": devices[0]["name"], "history": rows}

    @mcp.tool(annotations=READ_ONLY)
    async def daily_report() -> str:
        """過去 24 小時的印表機日報：墨量與預估可用天數、列印／掃描／影印用量、警示、等待放行的工作。
        內容和每天寄出的 Email 日報相同。"""
        data = await api.request("GET", "/api/email/report")
        return data.decode("utf-8") if isinstance(data, bytes) else str(data)

    return mcp


mcp = build_mcp()


def main() -> None:
    p = argparse.ArgumentParser(prog="mfp.mcp_server")
    p.add_argument("--http", action="store_true", help="serve streamable HTTP at /mcp instead of stdio")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8765)
    args = p.parse_args()
    if args.http:
        mcp.run(transport="http", host=args.host, port=args.port)
    else:
        mcp.run()


if __name__ == "__main__":
    main()
