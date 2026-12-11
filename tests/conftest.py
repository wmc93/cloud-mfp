"""Shared fixtures: a real server (uvicorn on a free port) plus an agent driving the simulated printer."""
from __future__ import annotations

import asyncio
import os
import socket
import threading
import time
from pathlib import Path

import httpx
import pytest
import uvicorn

os.environ.setdefault("MFP_AI_DISABLED", "1")

from mfp.agent.driver import FakePrinter  # noqa: E402
from mfp.agent.runner import Agent  # noqa: E402
from mfp.server.app import create_app  # noqa: E402


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Stack:
    def __init__(self, tmp: Path):
        self.port = _free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.app = create_app(tmp / "server")
        self.platform = self.app.state.platform
        db = self.platform.db
        self.admin, self.admin_token = db.create_user("admin", "admin")
        self.member, self.member_token = db.create_user("amy", "member")
        self.device, self.device_token = db.create_device("Test L4260")
        self.printer = FakePrinter()
        self.agent_state = tmp / "agent" / "state.json"

    def start(self) -> None:
        config = uvicorn.Config(self.app, host="127.0.0.1", port=self.port, log_level="warning")
        self.server = uvicorn.Server(config)
        self.server_thread = threading.Thread(target=self.server.run, daemon=True)
        self.server_thread.start()
        deadline = time.time() + 10
        while not self.server.started:
            if time.time() > deadline:
                raise RuntimeError("server did not start")
            time.sleep(0.05)
        self.start_agent()

    def start_agent(self) -> None:
        self.agent_loop = asyncio.new_event_loop()
        self.agent = Agent(self.printer, self.base, self.device_token, self.agent_state, status_interval=0.5,
                           maintenance_check_s=3600)
        self.agent_thread = threading.Thread(target=self.agent_loop.run_until_complete, args=(self.agent.run(),),
                                             daemon=True)
        self.agent_thread.start()
        self.wait(lambda: self.platform.hub.online(self.device["id"]), "agent online")

    def stop_agent(self) -> None:
        self.agent_loop.call_soon_threadsafe(self.agent.stop)
        self.agent_thread.join(10)

    def stop(self) -> None:
        self.stop_agent()
        self.server.should_exit = True
        self.server_thread.join(10)

    def client(self, token: str | None = None) -> httpx.Client:
        return httpx.Client(base_url=self.base, timeout=30,
                            headers={"Authorization": f"Bearer {token or self.admin_token}"})

    @staticmethod
    def wait(predicate, what: str, timeout: float = 20):
        deadline = time.time() + timeout
        while time.time() < deadline:
            value = predicate()
            if value:
                return value
            time.sleep(0.1)
        raise AssertionError(f"timed out waiting for {what}")

    def wait_job(self, client: httpx.Client, job_id: str, states=("printed", "failed")) -> dict:
        return self.wait(lambda: (j := client.get(f"/api/jobs/{job_id}").json())["state"] in states and j,
                         f"job {job_id} in {states}")

    def wait_scan(self, client: httpx.Client, scan_id: str, states=("completed", "failed")) -> dict:
        return self.wait(lambda: (s := client.get(f"/api/scans/{scan_id}").json())["state"] in states and s,
                         f"scan {scan_id} in {states}")


@pytest.fixture
def stack(tmp_path):
    s = Stack(tmp_path)
    s.start()
    yield s
    s.stop()
