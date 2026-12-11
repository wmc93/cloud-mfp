"""Local-network sharing gate, invitations, and the desktop app's own sign-in."""
from __future__ import annotations

import json

import pytest
from starlette.testclient import TestClient

from mfp import desktop
from mfp.server import app as server_app
from mfp.server.app import create_app


@pytest.fixture
def lan(tmp_path, monkeypatch):
    monkeypatch.setattr(server_app, "lan_addresses", lambda: ["192.168.1.23"])
    app = create_app(tmp_path, background=False)
    db = app.state.platform.db
    _, admin = db.create_user("admin", "admin")
    local = TestClient(app, base_url="http://127.0.0.1:8080", client=("127.0.0.1", 50000),
                       headers={"Authorization": f"Bearer {admin}"})
    remote = TestClient(app, base_url="http://192.168.1.23:8080", client=("192.168.1.50", 50000))
    return app, local, remote


def test_other_computers_are_refused_until_sharing_is_on(lan):
    app, local, remote = lan
    page = remote.get("/")
    assert page.status_code == 403 and "還沒開放區域網路連線" in page.text
    assert remote.get("/healthz").status_code == 403
    assert local.get("/healthz").status_code == 200
    assert local.get("/api/lan").json() == {"enabled": False, "urls": ["http://192.168.1.23:8080"], "listening": None,
                                            "share": None, "share_user_id": None}
    assert local.put("/api/settings", json={"lan_enabled": True}).json()["lan_enabled"] is True
    assert remote.get("/").status_code == 200
    assert remote.get("/api/me").status_code == 401  # still needs a token


def test_invite_gives_a_member_login_link(lan):
    app, local, remote = lan
    local.put("/api/settings", json={"lan_enabled": True})
    invite = local.post("/api/lan/invite", json={"name": "小美"}).json()
    assert invite["url"].startswith("http://192.168.1.23:8080/#token=mfpu_")
    assert invite["qr"].startswith("data:image/png;base64,")
    token = invite["url"].split("#token=", 1)[1]
    me = remote.get("/api/me", headers={"Authorization": f"Bearer {token}"}).json()
    assert me["name"] == "小美" and me["role"] == "member"
    assert remote.get("/api/lan", headers={"Authorization": f"Bearer {token}"}).status_code == 403
    users = local.get("/api/users").json()
    assert {u["name"] for u in users} == {"admin", "小美"}
    assert local.delete(f"/api/users/{invite['id']}").status_code == 204
    assert remote.get("/api/me", headers={"Authorization": f"Bearer {token}"}).status_code == 401


def test_one_shared_link_and_code_for_everyone(lan):
    app, local, remote = lan
    assert local.get("/api/lan").json()["share"] is None  # nothing to share while sharing is off
    local.put("/api/settings", json={"lan_enabled": True})
    info = local.get("/api/lan").json()
    share = info["share"]
    assert len(share["code"]) == 6 and share["url"] == f"http://192.168.1.23:8080/j/{share['code']}"
    assert share["base"] == "http://192.168.1.23:8080" and share["qr"].startswith("data:image/png;base64,")
    assert local.get("/api/lan").json()["share"]["code"] == share["code"]  # stable until rotated
    # opening the link (or typing the code) signs the phone in as the shared member
    r = remote.get(f"/j/{share['code'].lower()}", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"].startswith("/#token=mfpu_")
    token = r.headers["location"].split("#token=", 1)[1]
    me = remote.get("/api/me", headers={"Authorization": f"Bearer {token}"}).json()
    assert me["role"] == "member" and me["id"] == info["share_user_id"]
    assert remote.get("/j/AAAAAA", follow_redirects=False).status_code == 404
    # rotating invalidates both the old code and the old login
    new = local.post("/api/lan/share/rotate").json()
    assert new["code"] != share["code"]
    assert remote.get(f"/j/{share['code']}", follow_redirects=False).status_code == 404
    assert remote.get("/api/me", headers={"Authorization": f"Bearer {token}"}).status_code == 401
    assert remote.get(f"/j/{new['code']}", follow_redirects=False).status_code == 302


def test_wrong_codes_are_rate_limited(lan):
    app, local, remote = lan
    local.put("/api/settings", json={"lan_enabled": True})
    codes = [remote.get(f"/j/ZZZZ{i:02d}", follow_redirects=False).status_code for i in range(21)]
    assert codes[:20] == [404] * 20 and codes[20] == 429


def test_sharing_off_blocks_agent_websocket_from_other_computers(lan):
    app, local, remote = lan
    with pytest.raises(Exception):
        with remote.websocket_connect("/agent/ws"):
            pass


def test_autostart_entry_round_trip(tmp_path):
    key, name = r"Software\CloudMFPTest", "CloudMFP-test"  # not the real Run key
    command = desktop.autostart_command(tmp_path)
    assert "--float" in command and str(tmp_path) in command
    try:
        assert desktop.get_autostart(key, name) is None
        desktop.set_autostart(command, key, name)
        assert desktop.get_autostart(key, name) == command
        desktop.set_autostart(None, key, name)
        assert desktop.get_autostart(key, name) is None
        desktop.set_autostart(None, key, name)  # removing twice is fine
    finally:
        import winreg

        try:
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key)
        except OSError:
            pass


def test_download_names_are_safe_and_never_overwrite(tmp_path):
    assert desktop.safe_filename('掃描:a/b\\c?.pdf') == "掃描_a_b_c_.pdf"
    assert desktop.safe_filename("  ..  ") == "download"
    first = desktop.unique_path(tmp_path, "scan.pdf")
    first.write_bytes(b"1")
    second = desktop.unique_path(tmp_path, "scan.pdf")
    assert first.name == "scan.pdf" and second.name == "scan (2).pdf"


def test_save_folder_follows_setting_and_falls_back(tmp_path, monkeypatch):
    downloads = tmp_path / "Downloads"
    downloads.mkdir()
    chosen = tmp_path / "掃描"
    chosen.mkdir()
    monkeypatch.setattr(desktop, "downloads_dir", lambda: downloads)
    settings = {"scan_save_dir": ""}
    bridge = desktop.Bridge(settings=lambda: settings)
    assert bridge.save_folder() == {"path": str(downloads), "is_default": True, "missing": False}
    settings["scan_save_dir"] = str(chosen)
    assert bridge.save_folder()["path"] == str(chosen)
    settings["scan_save_dir"] = str(tmp_path / "gone")
    assert bridge.save_folder() == {"path": str(downloads), "is_default": True, "missing": True}
    bridge.open_saved(str(chosen))  # never saved by the app: ignored, no error


def test_float_size_is_clamped():
    assert desktop.clamp_float_size(10) == desktop.FLOAT_MIN
    assert desktop.clamp_float_size(999) == desktop.FLOAT_MAX
    assert desktop.clamp_float_size("abc") == desktop.FLOAT_SMALL[0]
    assert desktop.clamp_float_size(100) == 100


def test_desktop_credentials_are_created_once_and_repaired(tmp_path):
    app = create_app(tmp_path, background=False)
    db = app.state.platform.db
    user_token, device_token = desktop.credentials(db, tmp_path)
    assert db.user_by_token(user_token)["role"] == "admin" and db.device_by_token(device_token)
    assert desktop.credentials(db, tmp_path) == (user_token, device_token)  # reused on the next start
    (tmp_path / "desktop.json").write_text(json.dumps({"user_token": "bad", "device_token": "bad"}), encoding="utf-8")
    new_user, new_device = desktop.credentials(db, tmp_path)
    assert new_user != user_token and new_device != device_token
    assert db.user_by_token(user_token) is None  # the desktop user got a fresh token, not a second account
    assert len(db.all("SELECT * FROM users WHERE name=?", (desktop.DESKTOP_USER,))) == 1
    assert len(db.devices()) == 1
