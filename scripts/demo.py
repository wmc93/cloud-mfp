"""Demo stack for UI checks: server + simulated printer in a throwaway data directory.

    python scripts/demo.py [--port 8090]

Prints a one-time login link for a demo admin. Nothing touches the real printer or the real data/ folder.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("MFP_AI_DISABLED", "1")

import httpx  # noqa: E402
import uvicorn  # noqa: E402
from PIL import Image, ImageDraw  # noqa: E402

from mfp import imaging  # noqa: E402
from mfp.agent.driver import FakePrinter  # noqa: E402
from mfp.agent.runner import Agent  # noqa: E402
from mfp.server.app import create_app  # noqa: E402


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--port", type=int, default=8090)
    args = p.parse_args()
    tmp = Path(tempfile.mkdtemp(prefix="mfp-demo-"))
    app = create_app(tmp / "server")
    db = app.state.platform.db
    _, token = db.create_user("demo", "admin")
    _, device_token = db.create_device("EPSON L4260（模擬）")
    base = f"http://127.0.0.1:{args.port}"

    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=args.port, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    while not server.started:
        time.sleep(0.05)

    printer = FakePrinter(print_seconds=0.5)
    receipt = Image.new("RGB", imaging.paper_px("A4", 150), "white")
    d = ImageDraw.Draw(receipt)
    d.rectangle((150, 150, 900, 1300), outline="black", width=4)
    d.text((200, 220), "統一發票  2026-12-08\n品項 咖啡 x2  NT$ 180\n合計 NT$ 180", fill="black",
           font=imaging.font(40))
    printer.scan_image = receipt
    loop = asyncio.new_event_loop()
    agent = Agent(printer, base, device_token, tmp / "agent.json", status_interval=2)
    threading.Thread(target=loop.run_until_complete, args=(agent.run(),), daemon=True).start()

    with httpx.Client(base_url=base, headers={"Authorization": f"Bearer {token}"}, timeout=30) as c:
        while not c.get("/api/devices").json()[0]["online"]:
            time.sleep(0.2)
        c.post("/api/jobs/text", json={"text": "本週待辦\n- 繳電費\n- 寄合約", "title": "本週待辦"})
        c.post("/api/jobs/text", json={"text": "會議資料", "title": "會議資料（等待放行）", "hold": True})
        c.post("/api/scans", json={"options": {"dpi": 150}})
    print(f"DEMO_LOGIN {base}/#token={token}", flush=True)
    print(f"data dir: {tmp}", flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
