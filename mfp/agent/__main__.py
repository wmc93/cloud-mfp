"""Run the edge agent.

    python -m mfp.agent --server http://127.0.0.1:8080 --token <device token>
    python -m mfp.agent --status            # print the printer status once and exit
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
from pathlib import Path


def build_driver(args):
    if args.fake:
        from mfp.agent.driver import FakePrinter

        return FakePrinter()
    from mfp.agent.windows import WindowsPrinter

    return WindowsPrinter(args.printer)


def main() -> None:
    p = argparse.ArgumentParser(prog="mfp.agent", description="EPSON L4260 edge agent")
    p.add_argument("--server", default=os.environ.get("MFP_SERVER", "http://127.0.0.1:8080"))
    p.add_argument("--token", default=os.environ.get("MFP_DEVICE_TOKEN"))
    p.add_argument("--printer", default=os.environ.get("MFP_PRINTER"), help="Windows printer name (auto-detect)")
    p.add_argument("--state", default=os.environ.get("MFP_AGENT_STATE", "data/agent-state.json"))
    p.add_argument("--status-interval", type=float, default=15)
    p.add_argument("--fake", action="store_true", help="use the simulated printer")
    p.add_argument("--status", action="store_true", help="print status once and exit")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    driver = build_driver(args)
    if args.status:
        print(json.dumps(driver.status(), ensure_ascii=False, indent=2))
        return
    if not args.token:
        p.error("--token (or MFP_DEVICE_TOKEN) is required")

    from mfp.agent.runner import Agent

    agent = Agent(driver, args.server, args.token, Path(args.state), status_interval=args.status_interval)
    try:
        asyncio.run(agent.run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
