"""Phone push via ntfy, against an in-memory fake ntfy server (nothing leaves the machine)."""
from __future__ import annotations

import json
import time
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from mfp.server import ntfy


class FakeNtfy:
    """Just enough of ntfy: JSON publish, PUT attachments, /<topic>/json?poll=1&since=, file download."""

    def __init__(self):
        self.messages: list[dict] = []
        self.files: dict[str, bytes] = {}
        self.seq = 0

    def add(self, topic: str, message: str = "", attachment: tuple[str, bytes] | None = None, **extra) -> dict:
        self.seq += 1
        msg = {"id": f"m{self.seq:04d}", "time": int(time.time()), "event": "message", "topic": topic,
               "message": message, **extra}
        if attachment:
            name, data = attachment
            self.files[msg["id"]] = data
            msg["attachment"] = {"name": name, "url": f"https://ntfy.test/file/{msg['id']}", "size": len(data)}
        self.messages.append(msg)
        return msg

    def on(self, topic: str) -> list[dict]:
        return [m for m in self.messages if m["topic"] == topic]

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = urlsplit(str(request.url))
        path = url.path.strip("/")
        if request.method == "POST" and path == "":
            body = json.loads(request.content)
            return httpx.Response(200, json=self.add(body["topic"], body.get("message", ""), title=body.get("title"),
                                                     actions=body.get("actions"), priority=body.get("priority")))
        if request.method == "PUT":
            q = {k: v[0] for k, v in parse_qs(url.query).items()}
            return httpx.Response(200, json=self.add(path, q.get("message", ""), (q["filename"], request.content),
                                                     title=q.get("title")))
        if request.method == "GET" and path.startswith("file/"):
            return httpx.Response(200, content=self.files[path.split("/", 1)[1]])
        if request.method == "GET" and path.endswith("/json"):
            topic, since = path[:-5], parse_qs(url.query)["since"][0]
            msgs = self.on(topic)
            if since.startswith("m"):
                msgs = [m for m in msgs if m["id"] > since]
            else:
                msgs = [m for m in msgs if m["time"] >= int(since)]
            return httpx.Response(200, text="".join(json.dumps(m) + "\n" for m in msgs))
        return httpx.Response(404)


@pytest.fixture
def push_stack(stack, monkeypatch):
    fake = FakeNtfy()
    monkeypatch.setattr(ntfy, "transport", httpx.MockTransport(fake.handler))
    with stack.client() as c:
        info = c.post("/api/ntfy/setup").json()
    stack.fake, stack.info = fake, info
    return stack


def titles(fake: FakeNtfy, topic: str) -> list[str]:
    return [m.get("title") or "" for m in fake.on(topic)]


def test_setup_keeps_topics_and_hides_them_from_members(push_stack):
    s = push_stack
    info = s.info
    assert info["topic"].startswith("mfp-notify-") and info["command_topic"].startswith("mfp-cmd-")
    assert info["app_link"] == f"ntfy://ntfy.sh/{info['topic']}"
    with s.client() as c:
        assert c.post("/api/ntfy/setup").json()["topic"] == info["topic"]
        assert c.post("/api/ntfy/setup", json={"rotate": True}).json()["topic"] != info["topic"]
    with s.client(s.member_token) as m:
        assert "ntfy_topic" not in m.get("/api/settings").json()
        assert m.post("/api/ntfy/setup").status_code == 403


def test_status_button_and_help(push_stack):
    s = push_stack
    s.fake.add(s.info["command_topic"], "狀態")
    reply = s.wait(lambda: next((m for m in s.fake.on(s.info["topic"]) if m.get("title") == "回覆：狀態"), None),
                   "status push")
    assert "墨量" in reply["message"]
    assert [a["label"] for a in reply["actions"]] == ["狀態", "掃描", "放行"]
    assert reply["actions"][0]["url"].endswith(s.info["command_topic"])
    s.fake.add(s.info["command_topic"], "隨便")
    s.wait(lambda: any("按鈕" in m["message"] for m in s.fake.on(s.info["topic"])), "help push")


def test_print_file_and_text_from_phone(push_stack):
    s = push_stack
    s.fake.add(s.info["command_topic"], "", ("memo.txt", "手機傳來的檔案".encode()))
    s.wait(lambda: any("已印完" in m["message"] for m in s.fake.on(s.info["topic"])), "file printed push")
    s.fake.add(s.info["command_topic"], "列印 買牛奶")
    s.wait(lambda: sum("已印完" in m["message"] for m in s.fake.on(s.info["topic"])) >= 2, "text printed push")


def test_scan_sends_pdf_to_phone(push_stack):
    s = push_stack
    s.fake.add(s.info["command_topic"], "掃描 150")
    pdf = s.wait(lambda: next((m for m in s.fake.on(s.info["topic"]) if m.get("attachment")), None), "scan pdf")
    assert pdf["attachment"]["name"].endswith(".pdf")
    assert s.fake.files[pdf["id"]].startswith(b"%PDF")


def test_alert_and_report_push(push_stack):
    s = push_stack
    s.printer.paper = 0
    s.wait(lambda: any("缺紙" in t for t in titles(s.fake, s.info["topic"])), "paper alert push")
    with s.client() as c:
        assert c.post("/api/email/report").json()["sent_to"] == ["手機推播（ntfy）"]
        assert c.post("/api/email/test").json()["sent_to"] == ["手機推播（ntfy）"]
    assert any("日報" in t for t in titles(s.fake, s.info["topic"]))
