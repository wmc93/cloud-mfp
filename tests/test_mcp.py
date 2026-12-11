"""MCP server tools against the running stack, through the in-memory FastMCP client."""
from __future__ import annotations

import json

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from mfp.mcp_server import build_mcp


@pytest.fixture
def mcp(stack):
    return build_mcp(stack.base, stack.admin_token)


async def test_tools_listed(mcp):
    async with Client(mcp) as client:
        names = {t.name for t in await client.list_tools()}
    assert {"printer_status", "print_file", "print_text", "scan_document", "copy_document", "list_jobs",
            "release_job", "cancel_job", "list_scans", "printer_maintenance", "ink_history", "get_job", "daily_report"} <= names


async def test_status_print_release(mcp, stack):
    async with Client(mcp) as client:
        status = (await client.call_tool("printer_status")).data
        assert status["devices"][0]["online"] is True
        job = (await client.call_tool("print_text", {"text": "內容", "title": "MCP 測試", "hold": True})).data
        assert job["state"] == "held"
        released = (await client.call_tool("release_job", {"job_id": job["id"]})).data
        assert released["state"] in ("queued", "sent", "spooled", "printing", "printed")
        stack.wait(lambda: any(p["title"] == "MCP 測試" for p in stack.printer.printed), "printed via MCP")


async def test_print_file_and_errors(mcp, tmp_path):
    f = tmp_path / "note.txt"
    f.write_text("hello 你好", encoding="utf-8")
    async with Client(mcp) as client:
        job = (await client.call_tool("print_file", {"path": str(f), "copies": 2, "color": False})).data
        assert job["options"]["copies"] == 2 and job["pages"] == 1
        with pytest.raises(ToolError, match="找不到檔案"):
            await client.call_tool("print_file", {"path": str(tmp_path / "missing.pdf")})
        with pytest.raises(ToolError):
            await client.call_tool("cancel_job", {"job_id": "nope"})


async def test_scan_returns_preview_and_saves(mcp, tmp_path):
    target = tmp_path / "out" / "scan.pdf"
    async with Client(mcp) as client:
        result = await client.call_tool("scan_document", {"dpi": 100, "save_to": str(target)})
        info = json.loads(result.content[0].text)
        assert info["saved_to"] == str(target) and target.read_bytes().startswith(b"%PDF")
        assert result.content[1].type == "image" and result.content[1].mime_type == "image/jpeg"
        scans = (await client.call_tool("list_scans")).data
        assert scans["scans"][0]["scan_id"] == info["scan_id"]


async def test_copy_and_maintenance(mcp, stack):
    async with Client(mcp) as client:
        copy = (await client.call_tool("copy_document", {"copies": 1, "color": False})).data
        assert copy["job"] is not None
        assert (await client.call_tool("printer_maintenance", {"kind": "keep"})).data["ok"]
        stack.wait(lambda: any(p["title"] == "噴頭保養" for p in stack.printer.printed), "maintenance page")
        assert (await client.call_tool("ink_history")).data["history"]
        assert "日報" in (await client.call_tool("daily_report")).data


async def test_missing_token():
    async with Client(build_mcp("http://127.0.0.1:9", None)) as client:
        with pytest.raises(ToolError, match="MFP_API_TOKEN"):
            await client.call_tool("printer_status")
