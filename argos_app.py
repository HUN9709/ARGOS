"""Local Windows launcher and composition root. No credentials or external orders."""
import argparse
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
from queue import Empty, SimpleQueue
import secrets
import sqlite3
import sys
import threading
import time
import webbrowser

from argos_modules import directory, load


ModeController = load("controller.modes").ModeController
Monitor = load("controller.monitor").Monitor
Portfolio = load("trading.portfolio").Portfolio
paper_quotes = load("data.market").paper_quotes
BASE = directory("interface")
FILES = ("index.html", "app.css", "app.js", "dashboard.html", "recipes.js", "studio.js", "studio.css")
TYPES = {".css": "text/css", ".html": "text/html", ".js": "text/javascript"}
DEMOS = {name: load(name + ".run").demo
         for name in ("controller", "investment", "data", "trading", "ai")}
CAP = 10
DELAY = 30
ORDER_TTL = 5
DEFAULT_PORT = 47831


@dataclass(frozen=True)
class PaperIntent:
    action: str
    symbol: str
    qty: int
    due: float
    due_at: str
    request_id: str
    version: int
    generation: int
    mode_generation: int


def default_database():
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local" / "share")
    return base / "ARGOS" / "paper.sqlite3"


class Session:
    """Per-launch permissions and browser revision, persistent paper account."""

    def __init__(self, db=":memory:", *, clock=time.monotonic):
        self.modes = ModeController()
        self.monitor = Monitor(clock=clock)
        self.revision = 0
        self.review = False
        self.exiting = False
        self.tray = False
        self.pending = None
        self.notice = ""
        self.interrupt = threading.Event()
        self.clock = clock
        self.run_id = secrets.token_hex(16)
        self.quotes = paper_quotes()
        self.storage = "memory" if str(db) == ":memory:" else "disk"
        if self.storage == "disk":
            Path(db).parent.mkdir(parents=True, exist_ok=True)
        self.ledger = Portfolio(db)
        try:
            self.account = self.ledger.snapshot()
            self._validate_account(self.account)
        except BaseException:
            self.ledger.close()
            raise

    def _validate_account(self, account):
        symbols = set(account["positions"])
        symbols.update(o["symbol"] for o in account["open_orders"])
        if symbols.difference(self.quotes):
            raise sqlite3.DatabaseError("계좌에 모의 시세가 없는 종목이 있습니다.")

    def close(self):
        self.stop()
        self.ledger.close()

    def state(self):
        s = self.account
        assets = [dict(symbol=q.symbol, name=q.name, price=q.price, cap=CAP,
                       held=s["positions"].get(q.symbol, 0),
                       cost=s["cost_basis"].get(q.symbol, 0),
                       sellable=s["sellable"].get(q.symbol, 0))
                  for q in self.quotes.values()]
        equity = s["cash"] + sum(row["held"] * row["price"] for row in assets)
        pending = self.pending
        public = None if pending is None else dict(
            symbol=pending.symbol, action=pending.action, qty=pending.qty, due_at=pending.due_at)
        return dict(self.modes.snapshot(), revision=self.revision, review=self.review,
                    pending=public, notice=self.notice, tray=self.tray,
                    storage=self.storage, assets=assets, equity=equity,
                    profit=equity - s["initial_cash"], exiting=self.exiting,
                    **{key: s[key] for key in ("cash", "available", "reserved", "realized",
                                              "initial_cash", "fees", "count", "receipts")})

    def stop(self, reason=""):
        if self.pending:
            reason = (reason + " " if reason else "") + "대기 중인 모의 주문을 취소했습니다."
        self.pending = None
        self.notice = reason
        self.monitor.pause()
        self.modes.set_mode("off")

    def refresh(self):
        latest = self.ledger.snapshot()
        if latest["version"] != self.account["version"]:
            self._validate_account(latest)
            self.account = latest
            self.stop("다른 실행 환경에서 계좌가 변경되어 거래를 중지했습니다.")
            self.revision += 1

    def tick(self):
        """One engine iteration. No UI polling, browser or tray required."""
        if not self.modes.can_trade("paper"):
            return
        self.refresh()
        if not self.modes.can_trade("paper"):
            return
        self.monitor.heartbeat()
        if not all(self.monitor.can_send(s, self.monitor.generation) for s in self.quotes):
            self.stop("엔진 허가가 만료되어 거래를 중지했습니다.")
            self.revision += 1
            return
        intent = self.pending
        if intent and self.clock() >= intent.due:
            self.pending = None  # consume once, including on failure
            self.revision += 1
            try:
                self._fill(intent)
            except ValueError as exc:
                self.notice = "지연 주문 미체결 · " + str(exc)
            else:
                direction = "매수" if intent.action == "buy" else "매도"
                self.notice = f"{intent.symbol} {intent.qty}주 지연 모의 {direction} 체결"

    def _order(self, action, symbol, qty, delay):
        if not self.modes.can_trade("paper"):
            raise ValueError("모의투자를 켠 뒤 주문할 수 있습니다.")
        if self.pending is not None:
            raise ValueError("대기 중인 모의 주문을 먼저 취소하세요.")
        if not isinstance(symbol, str) or symbol not in self.quotes:
            raise ValueError("목록에 있는 종목을 선택하세요.")
        if type(qty) is not int or not 1 <= qty <= CAP:
            raise ValueError(f"주문 수량은 1~{CAP}주 사이의 정수여야 합니다.")
        if type(delay) is not int or delay not in (0, DELAY):
            raise ValueError("지연 시간이 올바르지 않습니다.")
        if action == "buy":
            if qty + self.account["positions"].get(symbol, 0) > CAP:
                raise ValueError("종목별 보유 한도를 초과합니다.")
            if qty * self.quotes[symbol].price > self.account["available"]:
                raise ValueError("주문 가능 금액이 부족합니다.")
        elif qty > self.account["sellable"].get(symbol, 0):
            raise ValueError("매도 가능한 수량이 부족합니다.")
        now = datetime.now(timezone.utc)
        intent = PaperIntent(action, symbol, qty, self.clock() + delay,
                             (now + timedelta(seconds=delay)).isoformat(),
                             f"{self.run_id}-{self.revision}", self.account["version"],
                             self.monitor.generation, self.modes.generation)
        if delay:
            self.pending = intent
            self.notice = "30초 뒤 한 번 주문합니다. 실행 직전에 잔고와 허가를 다시 확인합니다."
        else:
            self._fill(intent)
            self.notice = ""

    def _fill(self, intent):
        def permitted():
            return (intent.due <= self.clock() < intent.due + ORDER_TTL
                    and not self.interrupt.is_set()
                    and self.modes.can_trade("paper")
                    and self.modes.generation == intent.mode_generation
                    and self.monitor.can_send(intent.symbol, intent.generation))

        self.account = self.ledger.trade(
            intent.symbol, intent.action, intent.qty, self.quotes[intent.symbol].price,
            request_id=intent.request_id, expected_version=intent.version, allowed=permitted, cap=CAP)

    def command(self, action, revision, *, symbol=None, qty=None, delay=0):
        if self.exiting or type(revision) is not int or revision != self.revision:
            raise ValueError("상태가 변경됐습니다. 최신 상태를 확인하세요.")
        if action not in ("buy", "sell") and (symbol is not None or qty is not None or delay):
            raise ValueError("주문 외 요청에 종목과 수량을 지정할 수 없습니다.")
        if action == "paper":
            if self.review:
                raise ValueError("실전 준비 화면을 먼저 닫으세요.")
            if not self.modes.can_trade("paper"):
                self.monitor.heartbeat()
                if not self.monitor.resume():
                    raise ValueError("운영 허가를 확인하세요.")
                self.modes.set_mode("paper")
                self.notice = ""
        elif action in ("off", "exit"):
            self.stop()
            self.review = False
            self.exiting = action == "exit"
        elif action == "review":
            if self.modes.mode != "off":
                raise ValueError("모의투자를 먼저 끄세요.")
            self.review = True
            self.notice = ""
        elif action == "live":
            self.modes.set_mode("live")
        elif action in ("buy", "sell"):
            self._order(action, symbol, qty, delay)
        elif action == "cancel":
            if self.pending is None:
                raise ValueError("취소할 대기 주문이 없습니다.")
            self.pending = None
            self.notice = "대기 중인 모의 주문을 취소했습니다."
        elif action in DEMOS:
            return dict(state=self.state(), demo=DEMOS[action]())
        else:
            raise ValueError("등록되지 않은 요청입니다.")
        self.revision += 1
        return dict(state=self.state())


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
        if (not self.authorized() or self.headers.get("Origin") != self.server.url
                or self.headers.get("Content-Type") != "application/json" or self.path != "/command"):
            return self.reply(403, {})
        app = self.server.app
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 512:
                raise ValueError
            body = json.loads(self.rfile.read(size), object_pairs_hook=unique_fields)
            if type(body) is not dict or not isinstance(body.get("action"), str):
                raise ValueError
            fields = {"action", "revision"}
            if body["action"] in ("buy", "sell"):
                fields.update(("symbol", "qty"))
                if "delay" in body:
                    fields.add("delay")
            if set(body) != fields:
                raise ValueError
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
            self.app.close()
            if self.tray:
                self.tray.close()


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
