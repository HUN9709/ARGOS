"""Local Windows launcher and composition root. No credentials or external orders."""
import argparse
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
from queue import Empty, SimpleQueue
import secrets
import sqlite3
import re
import zlib
import sys
import threading
import time
import webbrowser

from argos_engine import DEMOS, Session, check_fields
from argos_modules import directory
from argos_replay import replay
from argos_compare import Comparisons
from argos_lab import Lab


BASE = directory("interface")
FILES = ("index.html", "app.css", "app.js", "dashboard.html", "recipes.js", "studio.js", "studio.css",
         "replay.js", "replay.css", "compare.js", "compare.css", "lab.js", "lab.css")
TYPES = {".css": "text/css", ".html": "text/html", ".js": "text/javascript"}
DEFAULT_PORT = 47831


def default_database():
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local" / "share")
    return base / "ARGOS" / "paper.sqlite3"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, payload, mime="application/json"):
        data = payload if isinstance(payload, bytes) else json.dumps(
            payload, ensure_ascii=False, allow_nan=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    def authorized(self):
        token = self.headers.get("X-Argos-Session", "")
        return (self.headers.get("Host") == self.server.host and token.isascii()
                and secrets.compare_digest(token, self.server.token))

    def do_GET(self):
        if self.headers.get("Host") != self.server.host:
            return self.reply(403, {})
        route, _, query = self.path.partition("?")
        if route in ("/lab", "/lab/export"):
            return self.laboratory()
        if self.path == "/compare":
            return self.comparison()
        if route == "/replay":
            if not self.authorized():
                return self.reply(403, {})
            try:
                report = replay(query, self.server.db)
            except ValueError:
                return self.reply(400, dict(error="시나리오, 구독 한도와 관심 종목을 확인하세요."))
            except (OSError, sqlite3.Error):
                return self.reply(503, dict(error="전략 재생 기록을 열거나 대조할 수 없습니다."))
            self.server.last = time.monotonic()
            return self.reply(200, report)
        if self.path == "/state":
            if not self.authorized():
                return self.reply(403, {})
            try:
                self.server.touch()
            except sqlite3.Error:
                return self.storage_failure()
            return self.reply(200, self.server.app.state())
        name = "index.html" if self.path == "/" else self.path[1:]
        if name == "favicon.ico":
            return self.reply(200, Path(__file__).with_name("argos.ico").read_bytes(), "image/x-icon")
        if name not in FILES:
            return self.reply(404, {})
        file = BASE / name
        content = file.read_bytes()
        if name == "index.html":
            content = content.replace(b'content="offline"', b'content="' + self.server.token.encode() + b'"')
        self.reply(200, content, TYPES[file.suffix])

    def do_POST(self):
        if self.path == "/lab":
            return self.laboratory()
        if self.path == "/compare":
            return self.comparison()
        if (not self.authorized() or self.headers.get("Origin") != self.server.url
                or self.headers.get("Content-Type") != "application/json" or self.path != "/command"):
            return self.reply(403, {})
        app = self.server.app
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 512:
                raise ValueError
            body = json.loads(self.rfile.read(size), object_pairs_hook=unique_fields)
            if type(body) is not dict or "revision" not in body:
                raise ValueError
            check_fields(body.get("action"), set(body) - {"action", "revision"})
        except ValueError:
            return self.reply(400, {})
        try:
            self.server.touch()
            result = app.command(**body)
        except sqlite3.Error:
            return self.storage_failure()
        except ValueError as exc:
            return self.reply(409, dict(error=str(exc), state=app.state()))
        self.reply(200, result)

    def laboratory(self):
        if not self.authorized():
            return self.reply(403, {})
        self.server.last = time.monotonic()
        lab = self.server.lab
        if self.command == "GET":
            if self.path == "/lab":
                return self.reply(200, lab.status())
            match = re.fullmatch(r"/lab/export\?run_id=([a-f0-9]{32})", self.path)
            if not match:
                return self.reply(400, {})
            try:
                payload = lab.export(match[1])
            except (ValueError, OSError, sqlite3.Error, zlib.error, KeyError, TypeError):
                return self.reply(404, dict(error="실험 기록을 확인할 수 없습니다."))
            return self.reply(200, payload)
        if (self.headers.get("Origin") != self.server.url
                or self.headers.get("Content-Type") != "application/json"):
            return self.reply(403, {})
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 128:
                raise ValueError
            body = json.loads(self.rfile.read(size), object_pairs_hook=unique_fields)
            if not isinstance(body, dict) or set(body) != {"scenario"}:
                raise ValueError
            state = lab.start(body["scenario"])
        except ValueError:
            return self.reply(400,dict(error="실험 조건을 확인하세요."))
        return self.reply(202,state) if state else self.reply(409,lab.status())

    def comparison(self):
        if not self.authorized():
            return self.reply(403, {})
        body = None
        if self.command == "POST":
            if (self.headers.get("Origin") != self.server.url
                    or self.headers.get("Content-Type") != "application/json"):
                return self.reply(403, {})
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 512:
                    raise ValueError
                body = json.loads(self.rfile.read(size), object_pairs_hook=unique_fields)
                if not isinstance(body, dict):
                    raise ValueError
            except ValueError:
                return self.reply(400, dict(error="비교 요청 형식을 확인하세요."))
        try:
            result = self.server.comparisons.request(body)
        except ValueError as exc:
            return self.reply(409, dict(error=str(exc)))
        except sqlite3.Error:
            return self.reply(503, dict(error="모델 변경 기록을 확인할 수 없습니다. 기존 기록을 보존하세요."))
        self.server.last = time.monotonic()
        self.reply(200, result)

    def storage_failure(self):
        self.server.app.stop()
        self.server.app.revision += 1
        self.reply(503, dict(error="계좌 저장소를 확인할 수 없어 거래를 중지했습니다."))


def unique_fields(items):
    obj = dict(items)
    if len(obj) != len(items):
        raise ValueError
    return obj


class LocalApp(HTTPServer):
    """One request at a time. Keep the SQLite owner on the same thread."""
    allow_reuse_address = False

    def __init__(self, port, db=":memory:"):
        super().__init__(("127.0.0.1", port), Handler)
        self.host = "127.0.0.1:" + str(self.server_port)
        self.url = "http://" + self.host
        self.timeout = 0.5
        self.token = secrets.token_urlsafe(32)
        self.last = time.monotonic()
        self.actions = SimpleQueue()
        self.db = db
        self.comparisons = Comparisons(db)
        self.lab = Lab(db)
        self.tray = None
        try:
            self.app = Session(db)
        except BaseException:
            self.server_close()
            raise

    def get_request(self):
        conn, addr = super().get_request()
        conn.settimeout(1.5)
        return conn, addr

    def touch(self):
        self.app.refresh()
        self.last = time.monotonic()

    def enqueue(self, action):
        # Tray callbacks run on the Win32 thread. Never hand it a DB connection.
        if action in ("pause", "exit"):
            self.app.interrupt.set()
        self.actions.put(action)

    def _process_tray(self):
        while True:
            try:
                action = self.actions.get_nowait()
            except Empty:
                return
            if action == "open":
                webbrowser.open(self.url)
            elif action in ("pause", "exit"):
                self.app.command("exit" if action == "exit" else "off", self.app.revision)
                if action == "exit":
                    return
                self.app.interrupt.clear()

    def _start_tray(self):
        from argos_tray import Tray
        tray = Tray(Path(__file__).with_name("argos.ico"), self.enqueue)
        try:
            tray.start()
        except OSError:
            tray.close()
            return False
        self.tray = tray
        self.app.tray = True
        return True

    def run(self, browser, *, tray=False):
        try:
            if tray and not self._start_tray():
                browser = True  # A tray-only start must never leave the user locked out.
            if browser:
                webbrowser.open(self.url)
            if sys.stdout:
                print(self.url, flush=True)
            while not self.app.exiting and (self.tray or time.monotonic() - self.last < 120):
                self._process_tray()
                if self.app.exiting:
                    break
                try:
                    self.app.tick()
                except sqlite3.Error:
                    self.app.stop("모의 계좌 조회 오류로 거래를 중지했습니다.")
                    self.app.revision += 1
                if self.tray:
                    self.tray.set_status(self.app.modes.can_trade("paper"))
                self.handle_request()
        finally:
            self.comparisons.close()
            self.app.close()
            if self.tray:
                self.tray.close()
            self.lab.close()


def show_existing(silent=False):
    """Another double-click on the default launcher reopens the existing window."""
    import ctypes
    from ctypes import wintypes
    from argos_tray import CLASS_NAME, CMD_OPEN

    user = ctypes.WinDLL("user32")
    user.FindWindowW.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR)
    user.FindWindowW.restype = wintypes.HWND
    hwnd = user.FindWindowW(CLASS_NAME, "ARGOS")
    if not hwnd:
        return False
    user.PostMessageW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
    return silent or bool(user.PostMessageW(hwnd, 0x0111, CMD_OPEN, 0))


def main():
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--headless", action="store_true", help="Run without a browser or system tray.")
    mode.add_argument("--tray", action="store_true", help="Start in the Windows tray only.")
    mode.add_argument("--no-tray", action="store_true", help="Use only the browser.")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--db", default=default_database(),
                        help="Path to the local ARGOS paper account, or :memory: to discard it on exit.")
    args = parser.parse_args()
    tray = sys.platform == "win32" and not (args.headless or args.no_tray)
    try:
        with LocalApp(args.port, args.db) as server:
            server.run(not args.headless and not (tray and args.tray), tray=tray)
    except (OSError, sqlite3.Error) as exc:
        if args.headless or sys.platform != "win32":
            raise
        if (tray and args.port == DEFAULT_PORT and getattr(exc, "winerror", None) == 10048
                and show_existing(args.tray)):
            return
        import ctypes
        message = ("모의 계좌 파일을 열 수 없습니다. 파일과 저장 위치를 확인하세요."
                   if isinstance(exc, sqlite3.Error) else "앱 실행 상태, 저장 폴더와 로컬 포트를 확인하세요.")
        ctypes.windll.user32.MessageBoxW(0, message, "ARGOS", 48)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
