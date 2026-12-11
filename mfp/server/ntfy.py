"""Phone push via ntfy (https://ntfy.sh): no account needed, free Android/iOS app, files and buttons.

Two secret topics (random names act as the password):
    ntfy_topic          server → phone: alerts, daily report, replies, scanned PDFs
    ntfy_command_topic  phone → server: commands (狀態 / 掃描 / 放行 / 列印 … / 說明) and files to print
Notifications carry up to three buttons that publish a command to the command topic, so one tap runs it.
"""
from __future__ import annotations

import json
import logging
import secrets
from urllib.parse import quote

import httpx

log = logging.getLogger(__name__)
DEFAULT_SERVER = "https://ntfy.sh"
MAX_ATTACHMENT = 15 * 1024 * 1024
transport: httpx.AsyncBaseTransport | None = None  # tests swap in a mock

HELP_TEXT = """手機推播指令

通知下方的按鈕：狀態、掃描、放行，一按就執行。
在 ntfy App 的「印表機指令」主題發送文字：
  狀態              印表機狀態、墨量、待放行工作
  掃描              掃描玻璃上的文件，完成後把 PDF 傳給你
  掃描 300 灰階     指定解析度與色彩（彩色／灰階／黑白）
  放行              放行所有等待放行的工作
  列印 要印的文字   把文字印出來
  說明              顯示這份說明
在同一個主題附加 PDF、圖片或文字檔，就會直接列印，印完會通知你。"""


def new_topic(kind: str) -> str:
    return f"mfp-{kind}-{secrets.token_urlsafe(18)}"


def configured(settings: dict) -> bool:
    return bool(settings.get("ntfy_topic"))


def server_url(settings: dict) -> str:
    return (settings.get("ntfy_server") or DEFAULT_SERVER).rstrip("/")


def _client(server: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url=server, timeout=60, transport=transport)


def command_buttons(settings: dict, commands: tuple[str, ...] = ("狀態", "掃描", "放行")) -> list[dict]:
    topic = settings.get("ntfy_command_topic")
    if not topic:
        return []
    url = f"{server_url(settings)}/{topic}"
    return [{"action": "http", "label": c, "url": url, "method": "POST", "body": c, "clear": True} for c in commands]


async def publish(settings: dict, title: str, message: str, *, priority: int = 3, tags: list[str] | None = None,
                  attachment: tuple[str, bytes] | None = None, buttons: bool = True) -> None:
    topic = settings["ntfy_topic"]
    actions = command_buttons(settings) if buttons else []
    async with _client(server_url(settings)) as client:
        if attachment and len(attachment[1]) <= MAX_ATTACHMENT:
            name, data = attachment
            params = {"title": title, "message": message[:4000], "filename": name, "priority": str(priority)}
            if tags:
                params["tags"] = ",".join(tags)
            if actions:
                params["actions"] = json.dumps(actions, ensure_ascii=False)
            query = "&".join(f"{k}={quote(v)}" for k, v in params.items())
            resp = await client.put(f"/{topic}?{query}", content=data)
        else:
            body = {"topic": topic, "title": title, "message": message[:4000], "priority": priority,
                    "tags": tags or [], "actions": actions}
            resp = await client.post("/", json=body)
        resp.raise_for_status()


async def poll(settings: dict, since: str) -> list[dict]:
    """Messages published to the command topic after ``since`` (a message id or unix time)."""
    async with _client(server_url(settings)) as client:
        resp = await client.get(f"/{settings['ntfy_command_topic']}/json", params={"poll": "1", "since": since})
        resp.raise_for_status()
    out = []
    for line in resp.text.splitlines():
        if line.strip():
            msg = json.loads(line)
            if msg.get("event") == "message":
                out.append(msg)
    return out


async def download(url: str, limit: int = MAX_ATTACHMENT) -> bytes:
    async with httpx.AsyncClient(timeout=60, transport=transport, follow_redirects=True) as client:
        resp = await client.get(url)
        resp.raise_for_status()
    if len(resp.content) > limit:
        raise ValueError("附件太大")
    return resp.content
