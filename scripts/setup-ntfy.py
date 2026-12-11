"""One-step phone push setup (no admin token needed; run on the server machine).

    python scripts/setup-ntfy.py [--data data] [--rotate] [--server https://ntfy.sh]

Creates the two secret ntfy topics in the server's database (keeps existing ones unless --rotate),
writes QR codes for subscribing to <data>/ntfy-notify-qr.png and <data>/ntfy-command-qr.png,
and sends a welcome push. Topic names are the password: they are not printed.
"""
from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import qrcode  # noqa: E402

from mfp.server import ntfy  # noqa: E402
from mfp.server.db import DB  # noqa: E402

WELCOME = """手機推播已設定完成！

之後會在這裡收到：
• 缺紙、卡紙、墨水偏低、列印或掃描失敗的警示
• 每天早上 8 點的日報
• 你下的指令的回覆，以及掃描好的 PDF

通知下方的按鈕一按就能：查狀態、掃描、放行。"""


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--data", default="data")
    p.add_argument("--rotate", action="store_true", help="make new topics (old subscriptions stop working)")
    p.add_argument("--server", default=None)
    args = p.parse_args()
    data = Path(args.data)
    db = DB(data / "mfp.sqlite3")
    s = db.settings()
    values = {"ntfy_server": args.server or s["ntfy_server"] or ntfy.DEFAULT_SERVER,
              "ntfy_topic": s["ntfy_topic"] if s["ntfy_topic"] and not args.rotate else ntfy.new_topic("notify"),
              "ntfy_command_topic": s["ntfy_command_topic"] if s["ntfy_command_topic"] and not args.rotate
              else ntfy.new_topic("cmd")}
    if values["ntfy_command_topic"] != s["ntfy_command_topic"]:
        db.state("ntfy_since", str(int(dt.datetime.now().timestamp())))
    s = db.update_settings(values)
    server = ntfy.server_url(s)
    for name, topic in (("notify", s["ntfy_topic"]), ("command", s["ntfy_command_topic"])):
        qrcode.make(f"{server}/{topic}", box_size=10, border=3).save(data / f"ntfy-{name}-qr.png")
    asyncio.run(ntfy.publish(s, "印表機推播已啟用", WELCOME, tags=["tada"]))
    print(f"OK: topics saved in {data / 'mfp.sqlite3'}")
    print(f"QR codes: {data / 'ntfy-notify-qr.png'}  {data / 'ntfy-command-qr.png'}")
    print("Welcome push sent.")


if __name__ == "__main__":
    main()
