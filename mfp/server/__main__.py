"""Server command line.

    python -m mfp.server init                 # create the database, an admin user and the first device
    python -m mfp.server add-user NAME [--admin]
    python -m mfp.server add-device NAME
    python -m mfp.server run [--host 127.0.0.1] [--port 8080]
"""
from __future__ import annotations

import argparse
import logging
import os
from pathlib import Path

from mfp.server.db import DB


def main() -> None:
    p = argparse.ArgumentParser(prog="mfp.server")
    p.add_argument("--data", default=os.environ.get("MFP_DATA_DIR", "data"))
    sub = p.add_subparsers(dest="cmd", required=True)
    init = sub.add_parser("init")
    init.add_argument("--admin", default="admin")
    init.add_argument("--device", default="EPSON L4260")
    u = sub.add_parser("add-user")
    u.add_argument("name")
    u.add_argument("--admin", action="store_true")
    d = sub.add_parser("add-device")
    d.add_argument("name")
    r = sub.add_parser("run")
    r.add_argument("--host", default="127.0.0.1")
    r.add_argument("--port", type=int, default=8080)
    args = p.parse_args()

    data = Path(args.data)
    if args.cmd == "run":
        import uvicorn

        from mfp.server.app import create_app

        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
        app = create_app(data)
        app.state.host = args.host
        uvicorn.run(app, host=args.host, port=args.port)
        return

    db = DB(data / "mfp.sqlite3")
    if args.cmd == "init":
        if db.one("SELECT 1 FROM users"):
            p.error(f"{data} 已經初始化；用 add-user / add-device 新增")
        user, utoken = db.create_user(args.admin, "admin")
        dev, dtoken = db.create_device(args.device)
        print(f"管理員 {user['name']} 的 API token： {utoken}")
        print(f"裝置 {dev['name']} 的 token：     {dtoken}")
        print("token 只會顯示這一次，請妥善保存。")
    elif args.cmd == "add-user":
        user, token = db.create_user(args.name, "admin" if args.admin else "member")
        print(f"{user['name']} 的 API token： {token}")
    elif args.cmd == "add-device":
        dev, token = db.create_device(args.name)
        print(f"裝置 {dev['name']}（{dev['id']}）的 token： {token}")


if __name__ == "__main__":
    main()
