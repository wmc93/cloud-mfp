"""Inbound email: poll an IMAP mailbox; attachments from allowed senders are printed and the subject is a command.

Commands (first word of the subject): 狀態 / 掃描 [dpi] [灰階|黑白] / 放行 / 列印 (prints the body) / 說明.

Configure with environment variables:
    MFP_IMAP_HOST, MFP_IMAP_USER, MFP_IMAP_PASSWORD, MFP_IMAP_FOLDER (default INBOX)
Allowed senders are a server setting (``email_allowed_senders``); with an empty list nothing is printed.
The From header can be forged, so use a dedicated mailbox whose provider enforces SPF/DKIM/DMARC.
"""
from __future__ import annotations

import email
import email.header
import imaplib
import logging
import os
import re
from dataclasses import dataclass, field
from email.message import Message
from email.utils import parseaddr
from pathlib import Path

from mfp.imaging import SUPPORTED_SUFFIXES

log = logging.getLogger(__name__)
MAX_ATTACHMENT = 25 * 1024 * 1024


COMMANDS = {  # first word of the subject (after Re:/Fwd:) → command
    "狀態": "status", "status": "status", "墨水": "status", "墨量": "status", "ink": "status",
    "掃描": "scan", "scan": "scan",
    "放行": "release", "release": "release",
    "列印": "print_text", "print": "print_text",
    "說明": "help", "help": "help", "?": "help", "？": "help",
}
_PREFIX = re.compile(r"^\s*((re|fwd?|回覆|轉寄)\s*[:：]\s*)+", re.I)


@dataclass
class MailIn:
    sender: str
    subject: str
    message_id: str | None = None
    command: str = "help"  # print | print_text | status | scan | release | help
    args: list[str] = field(default_factory=list)
    body: str = ""
    files: list[tuple[str, bytes]] = field(default_factory=list)
    rejected: str | None = None


MailToPrint = MailIn  # name used before email commands existed


def _decode(value: str | None) -> str:
    if not value:
        return ""
    parts = email.header.decode_header(value)
    return "".join(p.decode(enc or "utf-8", "replace") if isinstance(p, bytes) else p for p, enc in parts)


def parse_subject(subject: str) -> tuple[str | None, list[str]]:
    words = _PREFIX.sub("", subject or "").split()
    if not words:
        return None, []
    return COMMANDS.get(words[0].lower()), words[1:]


def _body(msg: Message) -> str:
    for part in msg.walk():
        if part.get_content_type() == "text/plain" and not part.get_filename():
            raw = part.get_payload(decode=True) or b""
            text = raw.decode(part.get_content_charset() or "utf-8", "replace")
            kept = []
            for line in text.splitlines():  # drop the quoted original and signature of a reply
                if line.startswith(">") or line.strip() == "--":
                    break
                kept.append(line)
            return "\n".join(kept).strip()
    return ""


def extract(msg: Message, allowed_senders: list[str]) -> MailIn:
    sender = parseaddr(msg.get("From", ""))[1].lower()
    result = MailIn(sender=sender, subject=_decode(msg.get("Subject")), message_id=msg.get("Message-ID"))
    allowed = {a.strip().lower() for a in allowed_senders if a.strip()}
    if sender not in allowed:
        result.rejected = "寄件者不在允許清單"
        return result
    if (msg.get("Auto-Submitted") or "no").lower() != "no":
        result.rejected = "自動產生的信件（例如自動回覆），不處理"
        return result
    for part in msg.walk():
        if part.get_content_maintype() == "multipart":
            continue
        name = _decode(part.get_filename())
        if not name:
            continue
        if Path(name).suffix.lower() not in SUPPORTED_SUFFIXES:
            continue
        data = part.get_payload(decode=True) or b""
        if 0 < len(data) <= MAX_ATTACHMENT:
            result.files.append((Path(name).name, data))
    command, result.args = parse_subject(result.subject)
    result.body = _body(msg)
    if result.files:
        result.command = "print"
    elif command:
        result.command = command
    if result.command == "print_text" and not result.body:
        result.command = "help"
    return result


def configured() -> bool:
    return all(os.environ.get(k) for k in ("MFP_IMAP_HOST", "MFP_IMAP_USER", "MFP_IMAP_PASSWORD"))


def poll(allowed_senders: list[str]) -> list[MailIn]:
    """Fetch unseen messages, mark them seen, and return them parsed. Blocking; run in a thread."""
    host = os.environ["MFP_IMAP_HOST"]
    out: list[MailIn] = []
    with imaplib.IMAP4_SSL(host) as imap:
        imap.login(os.environ["MFP_IMAP_USER"], os.environ["MFP_IMAP_PASSWORD"])
        imap.select(os.environ.get("MFP_IMAP_FOLDER", "INBOX"))
        status, ids = imap.search(None, "UNSEEN")
        if status != "OK":
            return out
        for num in ids[0].split():
            status, data = imap.fetch(num, "(RFC822)")
            if status != "OK" or not data or not isinstance(data[0], tuple):
                continue
            out.append(extract(email.message_from_bytes(data[0][1]), allowed_senders))
            imap.store(num, "+FLAGS", "\\Seen")
    return out
