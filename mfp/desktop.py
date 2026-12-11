"""Desktop app: the console in its own window, with the server and the printer agent built in.

    python -m mfp.desktop [--data DIR] [--port 8080] [--fake] [--printer NAME]

One program does everything: no terminal, no browser. Minimising the window turns it into a small
translucent box that floats above other windows; drop files on it to print. Other people on the same
network can use the printer from their phone or computer once the admin turns on 「區域網路分享」.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import socket
import sys
import threading
import time
from pathlib import Path

APP_TITLE = "雲端事務機"
DESKTOP_USER = "桌面程式"
FLOAT_TITLE = "漂浮方塊"
FLOAT_SMALL = (84, 84)  # default; the person can change it in Settings (float_size)
FLOAT_MIN, FLOAT_MAX = 56, 140
log = logging.getLogger("mfp.desktop")


# ---------------------------------------------------------------- setup helpers
def default_data_dir() -> Path:
    if os.environ.get("MFP_DATA_DIR"):
        return Path(os.environ["MFP_DATA_DIR"])
    if getattr(sys, "frozen", False):  # packaged .exe
        return Path(os.environ.get("LOCALAPPDATA", Path.home())) / "CloudMFP" / "data"
    return Path(__file__).resolve().parents[1] / "data"


def credentials(db, data_dir: Path) -> tuple[str, str]:
    """Tokens the desktop app uses for itself: an admin user for its windows and the device token for its agent.

    Kept in data/desktop.json (same folder as the database). When the stored device token no longer works, the
    first device gets a new one, which also disconnects any separately started agent for that printer.
    """
    path = data_dir / "desktop.json"
    cfg = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    user_token = cfg.get("user_token")
    if not (user_token and db.user_by_token(user_token)):
        user = db.one("SELECT * FROM users WHERE name=? AND role='admin'", (DESKTOP_USER,))
        user_token = db.reset_token("users", user["id"]) if user else db.create_user(DESKTOP_USER, "admin")[1]
    device_token = cfg.get("device_token") or os.environ.get("MFP_DEVICE_TOKEN")
    if not (device_token and db.device_by_token(device_token)):
        devices = db.devices()
        device_token = (db.reset_token("devices", devices[0]["id"]) if devices
                        else db.create_device("EPSON L4260")[1])
    path.write_text(json.dumps({"user_token": user_token, "device_token": device_token}), encoding="utf-8")
    return user_token, device_token


RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"  # per-user: no administrator rights needed
RUN_NAME = "CloudMFP"


def autostart_command(data_dir: Path) -> str:
    """What Windows runs at logon: this app, straight into the floating box, on the same data folder."""
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}" --float --data "{data_dir}"'
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    exe = pythonw if pythonw.exists() else Path(sys.executable)
    return f'"{exe}" -m mfp.desktop --float --data "{data_dir}"'


def get_autostart(key: str = RUN_KEY, name: str = RUN_NAME) -> str | None:
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k:
            return winreg.QueryValueEx(k, name)[0]
    except OSError:
        return None


def set_autostart(command: str | None, key: str = RUN_KEY, name: str = RUN_NAME) -> None:
    """Register (command) or remove (None) the logon entry."""
    import winreg

    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key) as k:
        if command:
            winreg.SetValueEx(k, name, 0, winreg.REG_SZ, command)
        else:
            try:
                winreg.DeleteValue(k, name)
            except FileNotFoundError:
                pass


def downloads_dir() -> Path:
    """The user's Downloads folder (follows a moved Downloads folder), falling back to ~/Downloads."""
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Explorer\Shell Folders") as k:
            folder = Path(winreg.QueryValueEx(k, "{374DE290-123F-4565-9164-39C4925E467B}")[0])
            if folder.is_dir():
                return folder
    except OSError:
        pass
    folder = Path.home() / "Downloads"
    folder.mkdir(exist_ok=True)
    return folder


def safe_filename(name: str) -> str:
    cleaned = "".join("_" if c in '<>:"/\\|?*' or ord(c) < 32 else c for c in name).strip(" .")
    return cleaned[:150] or "download"


def unique_path(folder: Path, name: str) -> Path:
    """folder/name, or 'name (2).ext', 'name (3).ext'… when it already exists."""
    target = folder / name
    stem, suffix = target.stem, target.suffix
    n = 2
    while target.exists():
        target = folder / f"{stem} ({n}){suffix}"
        n += 1
    return target


def clamp_float_size(px) -> int:
    try:
        return max(FLOAT_MIN, min(FLOAT_MAX, int(px)))
    except (TypeError, ValueError):
        return FLOAT_SMALL[0]


def port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind(("0.0.0.0", port))
            return True
        except OSError:
            return False


def message_box(text: str) -> None:
    try:
        import ctypes

        ctypes.windll.user32.MessageBoxW(None, text, APP_TITLE, 0x40)
    except Exception:
        print(text, file=sys.stderr)


# ---------------------------------------------------------------- the windows
class Bridge:
    """Functions the pages call through window.pywebview.api. Attributes starting with _ are not exposed."""

    def __init__(self, float_url: str = "", data_dir: Path | None = None, settings=None) -> None:
        self._main = None
        self._float = None
        self._float_url = float_url
        self._data_dir = data_dir
        self._settings = settings or (lambda: {})
        self._quitting = False
        self._lock = threading.Lock()
        self._tray = None
        self._told_tray = False
        self._base = ""
        self._token = ""
        self._saved: set[str] = set()

    # ---- settings page (desktop window only)
    def autostart(self) -> dict:
        current = get_autostart()
        return {"enabled": bool(current), "supported": self._data_dir is not None}

    def set_autostart(self, enabled: bool) -> dict:
        set_autostart(autostart_command(self._data_dir) if enabled else None)
        return self.autostart()

    # ---- downloads: WebView2 inside pywebview cannot save blob downloads, so Python fetches and saves the file
    def save_download(self, path: str, fallback_name: str = "download") -> dict:
        """Fetch an API path (e.g. /api/scans/<id>/file?format=pdf) and save it into the Downloads folder."""
        import urllib.parse
        import urllib.request

        if not path.startswith("/api/") or not self._base:
            raise ValueError("只能下載這個程式的檔案")
        req = urllib.request.Request(self._base + path, headers={"Authorization": f"Bearer {self._token}"})
        with urllib.request.urlopen(req, timeout=120) as res:  # noqa: S310 - our own local server
            data = res.read()
            cd = res.headers.get("Content-Disposition", "")
        name = fallback_name
        if "filename*=UTF-8''" in cd:
            name = urllib.parse.unquote(cd.split("filename*=UTF-8''", 1)[1].split(";", 1)[0])
        target = unique_path(self._save_folder(), safe_filename(name))
        target.write_bytes(data)
        self._saved.add(str(target))
        log.info("saved download %s (%d bytes)", target.name, len(data))
        return {"path": str(target), "name": target.name, "folder": str(target.parent)}

    def _save_folder(self) -> Path:
        """Settings → 掃描檔儲存位置; falls back to Downloads when unset or the folder is gone."""
        chosen = str(self._settings().get("scan_save_dir") or "").strip()
        if chosen and Path(chosen).is_dir():
            return Path(chosen)
        return downloads_dir()

    def save_folder(self) -> dict:
        folder = self._save_folder()
        chosen = str(self._settings().get("scan_save_dir") or "").strip()
        return {"path": str(folder), "is_default": folder == downloads_dir(),
                "missing": bool(chosen) and not Path(chosen).is_dir()}

    def choose_folder(self) -> str | None:
        """Folder picker for 掃描檔儲存位置; returns the chosen folder or None when cancelled."""
        import webview

        picked = self._main.create_file_dialog(webview.FileDialog.FOLDER, directory=str(self._save_folder()))
        if not picked:
            return None
        return str(picked[0] if isinstance(picked, (list, tuple)) else picked)

    def open_save_folder(self) -> None:
        os.startfile(str(self._save_folder()))  # noqa: S606

    def open_saved(self, path: str) -> None:
        """Open a file this app saved (nothing else, so a page cannot open arbitrary files)."""
        if path in self._saved and os.path.exists(path):
            os.startfile(path)  # noqa: S606

    def show_saved(self, path: str) -> None:
        if path in self._saved and os.path.exists(path):
            import subprocess

            subprocess.Popen(["explorer", "/select,", path])  # noqa: S603,S607

    def float_resized(self) -> None:
        """Settings changed the box size: resize it now if it is on screen."""
        if self._float is not None:
            try:
                self._float.evaluate_js("applySize()")
            except Exception:
                log.exception("could not resize the floating box")

    def _float_px(self) -> int:
        return clamp_float_size(self._settings().get("float_size", FLOAT_SMALL[0]))

    def to_float(self) -> None:
        self._main.hide()
        with self._lock:
            if self._float is None:
                self._float = self._make_float()  # appears on its own once its page has loaded
            else:
                self._float.show()
                px = self._float_px()
                shape_window(FLOAT_TITLE, round(px * 0.286), 0.82)  # keep it off the taskbar after re-showing

    def open_main(self) -> None:
        if self._float is not None:
            self._float.hide()
        self._main.show()
        self._main.restore()

    def _make_float(self):
        # The window is exactly the box: its corners are cut with a window region and the whole window is drawn
        # see-through (layered window). WebView2 ignores pywebview's transparent background on this setup.
        import webview

        px = self._float_px()
        x, y = floating_position(px)
        win = webview.create_window(FLOAT_TITLE, self._float_url, js_api=self, width=px, height=px, x=x, y=y,
                                    min_size=(40, 40), frameless=True, on_top=True, resizable=False,
                                    shadow=False, focus=False, background_color="#E4ECF7")
        win.events.shown += lambda: shape_window(FLOAT_TITLE, round(px * 0.286), 0.82)
        win.events.loaded += self._place_float
        return win

    def _place_float(self) -> None:
        # WinForms may open the window at a different size than asked; set size and corner position explicitly.
        px = self._float_px()
        x, y = floating_position(px)
        self._float.resize(px, px)
        self._float.move(x, y)
        shape_window(FLOAT_TITLE, round(px * 0.286), 0.82)

    def float_size(self, width: int, height: int, radius: int = 24, opacity: float = 0.82) -> None:
        """Resize the floating box (bottom-right corner stays put), round its corners and set its see-through level."""
        from webview.window import FixPoint

        self._float.resize(int(width), int(height), fix_point=FixPoint.SOUTH | FixPoint.EAST)
        shape_window(FLOAT_TITLE, radius, opacity)

    # ---- notification-area (tray) icon: where the app lives when its window is closed with ×
    def _start_tray(self) -> None:
        try:
            import pystray

            from mfp.appicon import draw
        except Exception:
            log.exception("no tray icon (pystray missing); × will quit the app")
            self._tray = None
            return
        menu = pystray.Menu(
            pystray.MenuItem("開啟雲端事務機", lambda: self.open_main(), default=True),
            pystray.MenuItem("縮成漂浮方塊", lambda: self.to_float()),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("結束", lambda: self.quit()),
        )
        self._tray = pystray.Icon("CloudMFP", draw(64), APP_TITLE, menu)
        self._tray.run_detached()

    def to_tray(self) -> None:
        """× on the main window: hide everything; the tray icon brings it back."""
        self._main.hide()
        if self._float is not None:
            self._float.hide()
        if self._tray is not None and not self._told_tray:
            self._told_tray = True
            try:
                self._tray.notify("雲端事務機仍在背景執行。點右下角的小圖示可以叫回視窗，右鍵選「結束」才會關閉。",
                                  APP_TITLE)
            except Exception:
                pass

    def quit(self) -> None:
        self._quitting = True
        try:
            if self._float is not None:
                self._float.destroy()
        finally:
            self._main.destroy()

    # ---- window events
    def _on_minimized(self) -> None:
        threading.Timer(0.05, self.to_float).start()

    def _on_closing(self):
        if self._quitting or self._tray is None:
            return True
        threading.Timer(0.01, self.to_tray).start()
        return False  # keep running in the notification area

    def _on_main_closed(self) -> None:
        if self._float is not None:
            self._quitting = True
            try:
                self._float.destroy()
            except Exception:
                pass


def _find_window(title: str) -> int:
    """Handle of this process's top-level window with that title (0 if none)."""
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    found: list[int] = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def visit(hwnd, _):
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value == os.getpid():
            buf = ctypes.create_unicode_buffer(128)
            user32.GetWindowTextW(hwnd, buf, 128)
            if buf.value == title:
                found.append(hwnd)
        return True

    user32.EnumWindows(visit, 0)
    return found[0] if found else 0


def shape_window(title: str, radius: int, opacity: float) -> None:
    """Round the window's corners (window region) and make the whole window see-through (layered alpha)."""
    try:
        import ctypes
        from ctypes import wintypes

        user32, gdi32 = ctypes.windll.user32, ctypes.windll.gdi32
        hwnd = _find_window(title)
        if not hwnd:
            return
        rect = wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        d = round(2 * radius * user32.GetDpiForWindow(hwnd) / 96)
        region = gdi32.CreateRoundRectRgn(0, 0, rect.right - rect.left + 1, rect.bottom - rect.top + 1, d, d)
        user32.SetWindowRgn(hwnd, region, True)  # the system owns the region from here on
        GWL_EXSTYLE, WS_EX_LAYERED, LWA_ALPHA = -20, 0x80000, 0x2
        WS_EX_TOOLWINDOW, WS_EX_APPWINDOW = 0x80, 0x40000  # tool window: no button on the taskbar
        style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        wanted = (style | WS_EX_LAYERED | WS_EX_TOOLWINDOW) & ~WS_EX_APPWINDOW
        if wanted != style:
            reshow = not (style & WS_EX_TOOLWINDOW) and user32.IsWindowVisible(hwnd)
            if reshow:
                user32.ShowWindow(hwnd, 0)  # the taskbar only notices the change when the window is re-shown
            user32.SetWindowLongW(hwnd, GWL_EXSTYLE, wanted)
            if reshow:
                user32.ShowWindow(hwnd, 4)  # SW_SHOWNOACTIVATE
        user32.SetLayeredWindowAttributes(hwnd, 0, round(max(0.3, min(1.0, opacity)) * 255), LWA_ALPHA)
    except Exception:
        log.exception("could not shape the floating box")


def work_area() -> tuple[int, int]:
    """Width and height of the primary screen above the taskbar, in logical pixels (what pywebview expects)."""
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)  # same as pywebview; makes the numbers physical
        except OSError:
            pass
        area = wintypes.RECT()
        user32.SystemParametersInfoW(0x30, 0, ctypes.byref(area), 0)  # SPI_GETWORKAREA
        scale = user32.GetDpiForSystem() / 96
        return int(area.right / scale), int(area.bottom / scale)
    except Exception:
        return 1280, 680


def floating_position(size: int = FLOAT_SMALL[0]) -> tuple[int, int]:
    """Bottom-right corner of the work area, where the floating box sits."""
    w, h = work_area()
    return w - size - 12, h - size - 12


def run_windows(base: str, user_token: str, on_start=None, start_float: bool = False,
                data_dir: Path | None = None, settings=None, tray: bool = True) -> None:
    """Open the main window; blocks until it is closed. The floating box is made the first time it is needed.

    on_start(bridge) runs in a background thread once the GUI loop is up (used by the UI check script).
    """
    import webview

    login = f"#token={user_token}"
    bridge = Bridge(f"{base}/float.html{login}", data_dir, settings)
    bridge._base, bridge._token = base, user_token
    webview.settings["ALLOW_DOWNLOADS"] = True  # fallback for plain links: shows a Save dialog instead of failing
    screen_w, screen_h = work_area()  # also sets DPI awareness before the first window exists
    width, height = 460, max(520, min(860, screen_h - 40))
    main = webview.create_window(APP_TITLE, f"{base}/{login}", js_api=bridge, width=width, height=height,
                                 x=max(0, (screen_w - width) // 2), y=max(0, (screen_h - height) // 2),
                                 min_size=(380, 520), background_color="#E9EEF5", text_select=True,
                                 hidden=start_float)
    bridge._main = main
    if start_float and on_start is None:
        def on_start(b: Bridge) -> None:
            b._main.events.loaded.wait(30)
            b.to_float()
    main.events.minimized += bridge._on_minimized
    main.events.closing += bridge._on_closing
    main.events.closed += bridge._on_main_closed
    if tray:
        bridge._start_tray()
    try:
        webview.start(on_start, (bridge,) if on_start else None, gui="edgechromium", private_mode=True)
    finally:
        if bridge._tray is not None:
            bridge._tray.stop()


# ---------------------------------------------------------------- server and agent
def start_server(app, port: int):
    import uvicorn

    server = uvicorn.Server(uvicorn.Config(app, host="0.0.0.0", port=port, log_config=None, access_log=False))
    threading.Thread(target=server.run, name="server", daemon=True).start()
    for _ in range(200):
        if server.started:
            break
        time.sleep(0.05)
    return server


def start_agent(base: str, device_token: str, data_dir: Path, fake: bool, printer: str | None):
    from mfp.agent.runner import Agent

    try:
        if fake:
            from mfp.agent.driver import FakePrinter

            driver = FakePrinter(name="EPSON L4260（模擬）", print_seconds=0.5)
        else:
            from mfp.agent.windows import WindowsPrinter

            driver = WindowsPrinter(printer)
    except Exception:
        log.exception("找不到印表機，代理沒有啟動")
        return None
    agent = Agent(driver, base, device_token, data_dir / "agent-state.json")
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_until_complete, args=(agent.run(),), name="agent", daemon=True).start()
    return agent


def main() -> None:
    p = argparse.ArgumentParser(prog="mfp.desktop", description=__doc__.split("\n\n")[0])
    p.add_argument("--data", type=Path, default=default_data_dir())
    p.add_argument("--port", type=int, default=int(os.environ.get("MFP_PORT", 8080)))
    p.add_argument("--printer", default=os.environ.get("MFP_PRINTER"), help="Windows printer name (auto-detect)")
    p.add_argument("--fake", action="store_true", help="use the simulated printer")
    p.add_argument("--float", action="store_true", help="start as the floating box (used when starting with Windows)")
    args = p.parse_args()

    data_dir: Path = args.data.resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    log_file = open(data_dir / "desktop.log", "a", encoding="utf-8", buffering=1)  # noqa: SIM115
    if sys.stdout is None or sys.stderr is None:  # windowed .exe has no console
        sys.stdout = sys.stderr = log_file
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s",
                        handlers=[logging.StreamHandler(log_file)])

    if not port_free(args.port):
        message_box(f"{APP_TITLE}已經在執行中，或連接埠 {args.port} 被其他程式占用。\n"
                    f"請先關掉另一個{APP_TITLE}視窗（或用 --port 換一個連接埠）。")
        return

    from mfp.server.app import create_app

    app = create_app(data_dir)
    app.state.host = "0.0.0.0"
    user_token, device_token = credentials(app.state.platform.db, data_dir)
    base = f"http://127.0.0.1:{args.port}"
    server = start_server(app, args.port)
    agent = start_agent(base, device_token, data_dir, args.fake, args.printer)
    log.info("desktop app started on port %s (data %s)", args.port, data_dir)
    try:
        run_windows(base, user_token, start_float=args.float, data_dir=data_dir,
                    settings=app.state.platform.db.settings)
    finally:
        if agent:
            agent.stop()
        server.should_exit = True
        time.sleep(0.3)


if __name__ == "__main__":
    main()
