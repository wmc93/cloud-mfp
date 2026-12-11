"""SQLite storage. One connection guarded by a lock; small enough for a home / SOHO deployment.

Tokens are stored as SHA-256 hashes; the plain token is shown once when it is created.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import secrets
import sqlite3
import threading
import uuid
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, token_hash TEXT UNIQUE NOT NULL,
    role TEXT NOT NULL DEFAULT 'member', created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS devices (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, token_hash TEXT UNIQUE NOT NULL,
    printer TEXT, status_json TEXT, last_seen TEXT, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY, user_id TEXT, device_id TEXT NOT NULL, title TEXT NOT NULL,
    filename TEXT NOT NULL, path TEXT NOT NULL, options_json TEXT NOT NULL, state TEXT NOT NULL,
    detail TEXT, source TEXT NOT NULL DEFAULT 'web', not_before TEXT, repeat TEXT NOT NULL DEFAULT 'none',
    pages INTEGER, sheets INTEGER, coverage_json TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS jobs_state ON jobs(device_id, state);
CREATE TABLE IF NOT EXISTS scans (
    id TEXT PRIMARY KEY, user_id TEXT, device_id TEXT NOT NULL, batch_id TEXT NOT NULL,
    options_json TEXT NOT NULL, purpose TEXT NOT NULL DEFAULT 'scan', purpose_json TEXT,
    state TEXT NOT NULL, detail TEXT, image_path TEXT, dpi INTEGER, title TEXT, meta_json TEXT,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ink_history (
    device_id TEXT NOT NULL, at TEXT NOT NULL, levels_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS webhooks (
    id TEXT PRIMARY KEY, url TEXT NOT NULL, events TEXT NOT NULL, secret TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, kind TEXT NOT NULL, device_id TEXT,
    ref TEXT, detail TEXT, data_json TEXT
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value_json TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS mail_followups (
    ref TEXT PRIMARY KEY, kind TEXT NOT NULL, address TEXT NOT NULL, subject TEXT, message_id TEXT,
    created_at TEXT NOT NULL
);
"""

DEFAULT_SETTINGS = {
    "maintenance_enabled": True,
    "maintenance_days": 5,
    "hold_by_default": False,
    "retention_days": 30,
    "email_allowed_senders": [],
    "ai_naming": True,
    "copy_color_calibration": True,
    "lan_enabled": False,
    "float_size": 84,
    "scan_save_dir": "",  # desktop app: folder for downloaded scans ("" = the user's Downloads folder)
    "email_notify_to": [],
    "email_notify_events": ["ink.low", "device.status", "job.failed", "scan.failed"],
    "email_report_enabled": True,
    "email_report_hour": 8,
    "email_commands_enabled": True,
    "ntfy_server": "https://ntfy.sh",
    "ntfy_topic": "",
    "ntfy_command_topic": "",
}


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def new_token(prefix: str) -> str:
    return f"{prefix}_{secrets.token_urlsafe(24)}"


def new_id() -> str:
    return uuid.uuid4().hex[:12]


class DB:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        with self.lock:
            self.conn.executescript(SCHEMA)
            self.conn.commit()

    # ---------------------------------------------------------------- helpers
    def execute(self, sql: str, params: tuple | dict = ()) -> sqlite3.Cursor:
        with self.lock:
            cur = self.conn.execute(sql, params)
            self.conn.commit()
            return cur

    def one(self, sql: str, params: tuple | dict = ()) -> dict | None:
        with self.lock:
            row = self.conn.execute(sql, params).fetchone()
        return dict(row) if row else None

    def all(self, sql: str, params: tuple | dict = ()) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self.conn.execute(sql, params).fetchall()]

    # ---------------------------------------------------------------- users & devices
    def create_user(self, name: str, role: str = "member") -> tuple[dict, str]:
        token = new_token("mfpu")
        user = {"id": new_id(), "name": name, "token_hash": hash_token(token), "role": role, "created_at": now()}
        self.execute("INSERT INTO users VALUES (:id,:name,:token_hash,:role,:created_at)", user)
        return user, token

    def user_by_token(self, token: str) -> dict | None:
        return self.one("SELECT * FROM users WHERE token_hash=?", (hash_token(token),))

    def create_device(self, name: str) -> tuple[dict, str]:
        token = new_token("mfpd")
        dev = {"id": new_id(), "name": name, "token_hash": hash_token(token), "printer": None,
               "status_json": None, "last_seen": None, "created_at": now()}
        self.execute("INSERT INTO devices VALUES (:id,:name,:token_hash,:printer,:status_json,:last_seen,:created_at)",
                     dev)
        return dev, token

    def reset_token(self, table: str, row_id: str) -> str:
        """Give a user or device a new token (the old one stops working). Returns the new token."""
        prefix = {"users": "mfpu", "devices": "mfpd"}[table]
        token = new_token(prefix)
        self.execute(f"UPDATE {table} SET token_hash=? WHERE id=?", (hash_token(token), row_id))
        return token

    def device_by_token(self, token: str) -> dict | None:
        return self.one("SELECT * FROM devices WHERE token_hash=?", (hash_token(token),))

    def device(self, device_id: str) -> dict | None:
        return self.one("SELECT * FROM devices WHERE id=?", (device_id,))

    def devices(self) -> list[dict]:
        return self.all("SELECT * FROM devices ORDER BY created_at")

    # ---------------------------------------------------------------- settings
    def settings(self) -> dict[str, Any]:
        out = dict(DEFAULT_SETTINGS)
        for row in self.all("SELECT key, value_json FROM settings WHERE substr(key, 1, 1) != '_'"):
            out[row["key"]] = json.loads(row["value_json"])
        return out

    def update_settings(self, values: dict[str, Any]) -> dict[str, Any]:
        for key, value in values.items():
            if key in DEFAULT_SETTINGS:
                self.execute("INSERT INTO settings VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json",
                             (key, json.dumps(value)))
        return self.settings()

    def state(self, key: str, value: Any = None, default: Any = None) -> Any:
        """Internal key/value state (keys start with "_", hidden from settings()). Sets when value is given."""
        key = "_" + key
        if value is not None:
            self.execute("INSERT INTO settings VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json",
                         (key, json.dumps(value)))
            return value
        row = self.one("SELECT value_json FROM settings WHERE key=?", (key,))
        return json.loads(row["value_json"]) if row else default

    # ---------------------------------------------------------------- events
    def log_event(self, kind: str, detail: str = "", device_id: str | None = None, ref: str | None = None,
                  data: dict | None = None) -> dict:
        ev = {"at": now(), "kind": kind, "device_id": device_id, "ref": ref, "detail": detail,
              "data_json": json.dumps(data, ensure_ascii=False) if data else None}
        cur = self.execute("INSERT INTO events (at,kind,device_id,ref,detail,data_json) "
                           "VALUES (:at,:kind,:device_id,:ref,:detail,:data_json)", ev)
        ev["seq"] = cur.lastrowid
        return ev
