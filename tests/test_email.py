"""Email in both directions: commands, replies, follow-ups, alerts and the daily report (outbox folder, no SMTP)."""
from __future__ import annotations

import asyncio
import datetime as dt
import email
from email import policy
from email.message import EmailMessage
from pathlib import Path

import pytest

from mfp.server import emailprint, mailer

ME = "me@example.com"


def make_mail(subject: str, body: str = "", sender: str = ME, attachments=(), **headers) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = f"Me <{sender}>"
    msg["To"] = "printer@example.com"
    msg["Subject"] = subject
    msg["Message-ID"] = "<abc@example.com>"
    for k, v in headers.items():
        msg[k.replace("_", "-")] = v
    msg.set_content(body or "hi")
    for name, data, mime in attachments:
        main, sub = mime.split("/")
        msg.add_attachment(data, maintype=main, subtype=sub, filename=name)
    return msg


# ---------------------------------------------------------------------- unit
@pytest.mark.parametrize("subject,command,args", [
    ("狀態", "status", []), ("Re: 狀態", "status", []), ("RE：Fwd: status", "status", []),
    ("掃描 300 灰階", "scan", ["300", "灰階"]), ("放行", "release", []), ("說明", "help", []), ("你好", None, []),
])
def test_parse_subject(subject, command, args):
    assert emailprint.parse_subject(subject) == (command, args)


def test_extract_commands():
    pdf = make_mail("報告", attachments=[("a.pdf", b"%PDF-1.4 fake", "application/pdf")])
    assert emailprint.extract(pdf, [ME]).command == "print"
    assert emailprint.extract(make_mail("狀態"), [ME]).command == "status"
    text = emailprint.extract(make_mail("列印", "第一行\n第二行\n\n> 引用的舊信\n> 不要印"), [ME])
    assert text.command == "print_text" and text.body == "第一行\n第二行"
    assert emailprint.extract(make_mail("隨便寫"), [ME]).command == "help"
    assert emailprint.extract(make_mail("狀態"), ["other@example.com"]).rejected
    assert emailprint.extract(make_mail("狀態", Auto_Submitted="auto-replied"), [ME]).rejected


def test_outbox_and_report_text(tmp_path, monkeypatch):
    monkeypatch.setenv("MFP_MAIL_OUTBOX", str(tmp_path))
    assert mailer.configured()
    mailer.send(mailer.build([ME], "測試", "內容", [("a.pdf", b"%PDF", "application/pdf")], "<x@y>"))
    msg = email.message_from_bytes(next(tmp_path.glob("*.eml")).read_bytes(), policy=policy.default)
    assert msg["Subject"] == "測試" and msg["In-Reply-To"] == "<x@y>" and msg["Auto-Submitted"] == "auto-generated"
    assert [p.get_filename() for p in msg.iter_attachments()] == ["a.pdf"]

    t0 = dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc)
    hist = [(t0, {"Black": 90}), (t0 + dt.timedelta(days=10), {"Black": 80})]
    assert mailer.estimate_days_left(hist, {"Black": 80}) == {"Black": 80}
    assert mailer.estimate_days_left(hist[:1], {"Black": 80}) == {}
    text = mailer.daily_report_text(dt.date(2026, 12, 9),
                                    [{"name": "L4260", "online": True,
                                      "status": {"state_zh": "待機", "ink": [{"name": "Black", "level": 12, "low": 15}]}}],
                                    {"printed": 2, "pages": 5, "sheets": 3, "failed": 1, "scans": 4, "copies": 1},
                                    ["08:00 缺紙"], [{"title": "合約"}], {"Black": 20})
    assert "偏低" in text and "列印完成 2 件、5 頁" in text and "合約" in text and "約 20 天" in text


# ---------------------------------------------------------------------- end to end
class Outbox:
    def __init__(self, folder: Path):
        self.folder = folder
        self.seen: set[Path] = set()

    def new(self) -> list[EmailMessage]:
        files = sorted(set(self.folder.glob("*.eml")) - self.seen) if self.folder.exists() else []
        self.seen.update(files)
        return [email.message_from_bytes(f.read_bytes(), policy=policy.default) for f in files]

    def wait(self, stack, predicate, what: str) -> EmailMessage:
        found: list[EmailMessage] = []

        def check():
            found.extend(self.new())
            return next((m for m in found if predicate(m)), None)
        return stack.wait(check, what)


def body(msg: EmailMessage) -> str:
    return msg.get_body(("plain",)).get_content()


@pytest.fixture
def mail_stack(stack, tmp_path, monkeypatch):
    monkeypatch.setenv("MFP_MAIL_OUTBOX", str(tmp_path / "outbox"))
    stack.platform.db.update_settings({"email_allowed_senders": [ME], "email_notify_to": [ME]})
    stack.outbox = Outbox(tmp_path / "outbox")

    def receive(msg: EmailMessage):
        mail = emailprint.extract(email.message_from_bytes(bytes(msg)), [ME])
        asyncio.run_coroutine_threadsafe(stack.platform.handle_mail(mail), stack.platform.loop).result(30)
    stack.receive = receive
    return stack


def test_status_and_help_replies(mail_stack):
    s = mail_stack
    s.receive(make_mail("狀態"))
    reply = s.outbox.wait(s, lambda m: m["Subject"] == "Re: 狀態", "status reply")
    assert "墨量" in body(reply) and reply["In-Reply-To"] == "<abc@example.com>" and reply["To"] == ME
    s.receive(make_mail("hello"))
    assert "Email 指令" in body(s.outbox.wait(s, lambda m: m["Subject"] == "Re: hello", "help reply"))


def test_print_attachment_then_done_notice(mail_stack):
    s = mail_stack
    s.receive(make_mail("請印", attachments=[("note.txt", "第一頁內容".encode(), "text/plain")]))
    assert "已收到" in body(s.outbox.wait(s, lambda m: "已收到" in body(m), "receipt"))
    done = s.outbox.wait(s, lambda m: "已印完" in body(m), "printed notice")
    assert done["Subject"] == "Re: 請印"


def test_print_body_text(mail_stack):
    s = mail_stack
    s.receive(make_mail("列印", "買牛奶\n繳電費"))
    s.outbox.wait(s, lambda m: "已印完" in body(m), "printed notice")


def test_scan_reply_has_pdf(mail_stack):
    s = mail_stack
    s.receive(make_mail("掃描 150 灰階"))
    assert "150 dpi，灰階" in body(s.outbox.wait(s, lambda m: "開始掃描" in body(m), "scan ack"))
    result = s.outbox.wait(s, lambda m: any(True for _ in m.iter_attachments()), "scan pdf")
    att = next(result.iter_attachments())
    assert att.get_content_type() == "application/pdf" and att.get_content().startswith(b"%PDF")


def test_release_by_email(mail_stack):
    s = mail_stack
    with s.client() as c:
        job = c.post("/api/jobs/text", json={"text": "保留", "title": "保留的工作", "hold": True}).json()
        assert job["state"] == "held"
        s.receive(make_mail("放行"))
        assert "保留的工作" in body(s.outbox.wait(s, lambda m: "已放行" in body(m), "release reply"))
        assert s.wait_job(c, job["id"])["state"] == "printed"


def test_alert_daily_report_and_test_mail(mail_stack):
    s = mail_stack
    s.printer.paper = 0
    alert = s.outbox.wait(s, lambda m: "需要處理" in m["Subject"], "paper alert")
    assert "缺紙" in alert["Subject"]
    with s.client() as c:
        assert "日報" in c.get("/api/email/report").text
        assert c.post("/api/email/report").json()["sent_to"] == [ME]
        s.outbox.wait(s, lambda m: "日報" in m["Subject"], "daily report")
        assert c.post("/api/email/test").status_code == 200
        s.outbox.wait(s, lambda m: m["Subject"] == "[印表機] 測試通知", "test mail")
    with s.client(s.member_token) as m:
        assert m.post("/api/email/report").status_code == 403


def test_rejected_sender_gets_no_reply(mail_stack):
    s = mail_stack
    mail = emailprint.extract(make_mail("狀態", sender="stranger@example.com"), [ME])
    asyncio.run_coroutine_threadsafe(s.platform.handle_mail(mail), s.platform.loop).result(30)
    assert not s.outbox.new()
    assert any(e["kind"] == "email.rejected" for e in s.platform.db.all("SELECT kind FROM events"))
