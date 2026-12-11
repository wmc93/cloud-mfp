"""Outbound email: alerts, the daily report, replies to email commands and scan-to-email.

Configure with environment variables:
    MFP_SMTP_HOST, MFP_SMTP_PORT (465 = SSL, 587 = STARTTLS; default 465),
    MFP_SMTP_USER, MFP_SMTP_PASSWORD, MFP_SMTP_FROM (default: MFP_SMTP_USER)
    MFP_MAIL_OUTBOX=<folder>  write .eml files there instead of sending (development and tests)
"""
from __future__ import annotations

import datetime as dt
import logging
import os
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path

log = logging.getLogger(__name__)

HELP_TEXT = """EPSON L4260 雲端事務機 Email 指令

寄信到這個信箱，主旨寫：
  狀態            回覆印表機狀態、墨量、待放行工作
  掃描            掃描玻璃上的文件，完成後把 PDF 寄回給你
                  可加解析度與色彩，例如「掃描 300 灰階」
  放行            放行所有等待放行的工作
  列印            把信件內文當成文字列印（沒有附件時）
  說明            回覆這份說明

附上 PDF、圖片或純文字檔就會直接列印，印完會回信通知。
只有設定頁「允許 Email 的寄件者」清單上的地址能使用。
"""


def outbox() -> Path | None:
    value = os.environ.get("MFP_MAIL_OUTBOX")
    return Path(value) if value else None


def configured() -> bool:
    return bool(outbox() or (os.environ.get("MFP_SMTP_HOST") and os.environ.get("MFP_SMTP_USER")))


def sender() -> str:
    return os.environ.get("MFP_SMTP_FROM") or os.environ.get("MFP_SMTP_USER") or "mfp@localhost"


def build(to: list[str], subject: str, text: str, attachments: list[tuple[str, bytes, str]] | None = None,
          in_reply_to: str | None = None) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = sender()
    msg["To"] = ", ".join(to)
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain="mfp.local")
    msg["Auto-Submitted"] = "auto-generated"  # RFC 3834: other robots should not answer
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = in_reply_to
    msg.set_content(text)
    for name, data, mime in attachments or []:
        maintype, subtype = mime.split("/", 1)
        msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=name)
    return msg


def send(msg: EmailMessage) -> None:
    """Deliver one message. Blocking; run in a thread."""
    box = outbox()
    if box:
        box.mkdir(parents=True, exist_ok=True)
        stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        (box / f"{stamp}.eml").write_bytes(bytes(msg))
        return
    host = os.environ["MFP_SMTP_HOST"]
    port = int(os.environ.get("MFP_SMTP_PORT", "465"))
    user, password = os.environ["MFP_SMTP_USER"], os.environ.get("MFP_SMTP_PASSWORD", "")
    context = ssl.create_default_context()
    if port == 465:
        with smtplib.SMTP_SSL(host, port, context=context, timeout=30) as smtp:
            smtp.login(user, password)
            smtp.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=30) as smtp:
            smtp.starttls(context=context)
            smtp.login(user, password)
            smtp.send_message(msg)


# ---------------------------------------------------------------------- text builders
INK_ZH = (("black", "黑"), ("cyan", "青"), ("magenta", "洋紅"), ("yellow", "黃"))


def ink_label(name: str) -> str:
    """Chinese colour name padded with full-width spaces so the bars line up."""
    zh = next((z for key, z in INK_ZH if key in name.lower()), name)
    return zh.ljust(2, "　") if len(zh) <= 2 else zh


def ink_lines(status: dict | None) -> list[str]:
    lines = []
    for ink in (status or {}).get("ink", []):
        level = ink.get("level")
        if level is None:
            lines.append(f"  {ink_label(ink['name'])} 未知")
            continue
        filled = round(level / 10)
        warn = "  ← 偏低，請準備補墨" if level <= (ink.get("low") or 15) else ""
        lines.append(f"  {ink_label(ink['name'])} {'█' * filled}{'░' * (10 - filled)} {level:>3}%{warn}")
    return lines or ["  （尚未取得墨量）"]


def status_text(device: dict, held: list[dict], active: list[dict], attention: list[str]) -> str:
    st = device.get("status") or {}
    lines = [f"印表機：{device['name']}（{'在線' if device['online'] else '離線'}）",
             f"狀態：{st.get('state_zh') or st.get('state') or '未知'}"]
    if attention:
        lines.append("需要處理：" + "、".join(attention))
    lines += ["", "墨量："] + ink_lines(st)
    if active:
        lines += ["", "進行中："] + [f"  {j['title']}（{j['state_zh']}）" for j in active]
    if held:
        lines += ["", f"等待放行 {len(held)} 件（回信主旨寫「放行」即可全部放行）："]
        lines += [f"  {j['title']}" for j in held]
    return "\n".join(lines)


def estimate_days_left(history: list[tuple[dt.datetime, dict]], current: dict) -> dict[str, int]:
    """Days until each ink reaches 0 at the average rate over the history window (needs ≥ 7 days of data)."""
    if len(history) < 2:
        return {}
    (t0, first), (t1, _) = history[0], history[-1]
    span = (t1 - t0).total_seconds() / 86400
    if span < 7:
        return {}
    out = {}
    for name, level in current.items():
        used = (first.get(name) or 0) - (level or 0)
        if level is not None and used > 0:
            out[name] = int(level / (used / span))
    return out


def daily_report_text(day: dt.date, devices: list[dict], stats: dict, alerts: list[str],
                      held: list[dict], days_left: dict[str, int]) -> str:
    lines = [f"印表機日報 {day.isoformat()}（過去 24 小時）", ""]
    for dev in devices:
        st = dev.get("status") or {}
        lines.append(f"■ {dev['name']}：{'在線' if dev['online'] else '離線'}，{st.get('state_zh') or '未知'}")
        lines += ink_lines(st)
    if days_left:
        lines += ["", "以目前用量估計還能用："]
        lines += [f"  {ink_label(name)} 約 {days} 天" for name, days in sorted(days_left.items(), key=lambda x: x[1])]
    lines += ["", "使用量：",
              f"  列印完成 {stats['printed']} 件、{stats['pages']} 頁（{stats['sheets']} 張紙）",
              f"  列印失敗 {stats['failed']} 件",
              f"  掃描 {stats['scans']} 頁、影印 {stats['copies']} 次"]
    if held:
        lines += ["", f"等待放行 {len(held)} 件（回信主旨寫「放行」即可放行）："] + [f"  {j['title']}" for j in held]
    lines += ["", "警示："] + [f"  {a}" for a in alerts] if alerts else ["", "過去 24 小時沒有警示。"]
    lines += ["", "—", "回信主旨寫「說明」可看所有 Email 指令。"]
    return "\n".join(lines)
