"""Local Windows launcher and composition root. No credentials or external orders."""
import argparse
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import secrets
import sys
import time
import webbrowser

from modules.ai.run import demo as research_demo
from modules.controller.modes import ModeController
from modules.controller.monitor import Monitor
from modules.controller.run import demo as control_demo
from modules.data.market import paper_price
from modules.data.run import demo as market_demo
from modules.investment.run import demo as selection_demo
from modules.trading.ledger import ACCOUNT, Ledger, balance
from modules.trading.run import demo as order_demo


BASE = Path(__file__).resolve().parent / "modules" / "interface"
FILES = ("index.html", "app.css", "app.js", "dashboard.html", "recipes.js", "studio.js", "studio.css")
TYPES = {".css": "text/css", ".html": "text/html", ".js": "text/javascript"}
DEMOS = dict(controller=control_demo, investment=selection_demo, data=market_demo,
             trading=order_demo, ai=research_demo)


class Session:
    """One serialized demo session. The UI never passes in a price, symbol or order ID."""

    def __init__(self):
        self.modes = ModeController()
        self.monitor = Monitor()
        self.ledger = Ledger(":memory:")
        self.revision = 0
        self.review = False
        self.receipts = []
        self.exiting = False
        quote = market_demo()["result"]["quote"]
        self.symbol = quote["symbol"]
        self.price = paper_price(self.symbol, self.symbol, quote["venue"], quote["price_krw"])
        if not self.ledger.reconcile(account=ACCOUNT, complete=True, since=0,
                                     held=0, available=10000000, sellable=0, orders={}):
            raise RuntimeError("초기 모의 계좌 대조 실패")

    def close(self):
        self.monitor.pause()
        self.modes.set_mode("off")
        self.ledger.db.close()

    def state(self):
        s = self.ledger.read()
        return dict(self.modes.snapshot(), revision=self.revision, review=self.review,
                    held=s["held"], cash=balance(s)["available"], symbol=self.symbol,
                    price=self.price, receipts=self.receipts[-5:], count=len(self.receipts),
                    exiting=self.exiting)

    def stop(self):
        self.monitor.pause()
        self.modes.set_mode("off")
        self.ledger.control(False)

    def tick(self):
        # The local UI heartbeat is for this simulator only.
        if self.modes.can_trade("paper"):
            self.monitor.heartbeat()
            if not self.monitor.can_send(self.symbol, self.monitor.generation):
                self.stop()
                self.revision += 1

    def _fill(self, action):
        if not self.modes.can_trade("paper"):
            raise ValueError("모의투자를 켠 뒤 주문할 수 있습니다.")
        s = self.ledger.read()
        target = s["held"] + (1 if action == "buy" else -1)
        if not 0 <= target <= 10:
            raise ValueError("이 예제에서 보유할 수 있는 수량은 0~10주입니다.")
        seq, gen = s["latest"] + 1, self.monitor.generation
        ticket = self.ledger.issue(seq, day=20261217, expires=int(time.monotonic()) + 5)
        result = self.ledger.submit(
            ticket, target=target, price=self.price, cap=10, now=int(time.monotonic()),
            allowed=lambda: self.modes.can_trade("paper") and self.monitor.can_send(self.symbol, gen))
        if result != action.upper() or not self.ledger.report("demo-" + str(seq), 1, "FILLED"):
            self.stop()
            raise ValueError("체결 대조 실패로 모의투자를 중지했습니다.")
        self.receipts.append(dict(id=seq, action=action, price=self.price, held=target))

    def command(self, action, revision):
        if self.exiting or type(revision) is not int or revision != self.revision:
            raise ValueError("상태가 변경됐습니다. 최신 상태를 확인하세요.")
        if action == "paper":
            if self.review:
                raise ValueError("실전 준비 화면을 먼저 닫으세요.")
            if not self.modes.can_trade("paper"):
                self.monitor.heartbeat()
                if not self.monitor.resume():
                    raise ValueError("운영 허가를 확인하세요.")
                self.ledger.control(True)
                self.modes.set_mode("paper")
        elif action in ("off", "exit"):
            self.stop()
            self.review = False
            self.exiting = action == "exit"
        elif action == "review":
            if self.modes.mode != "off":
                raise ValueError("모의투자를 먼저 끄세요.")
            self.review = True
        elif action == "live":
            self.modes.set_mode("live")  # No live capability in this build.
        elif action in ("buy", "sell"):
            self._fill(action)
        elif action in DEMOS:
            # Isolated fixtures do not receive this session or its ledger.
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
        token = self.headers.get("X-Stock-Session", "")
        return (self.headers.get("Host") == self.server.host and token.isascii()
                and secrets.compare_digest(token, self.server.token))

    def do_GET(self):
        if self.headers.get("Host") != self.server.host:
            return self.reply(403, {})
        if self.path == "/state":
            if not self.authorized():
                return self.reply(403, {})
            self.server.touch()
            return self.reply(200, self.server.app.state())
        name = "index.html" if self.path == "/" else self.path[1:]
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
            if (type(body) is not dict or set(body) != {"action", "revision"}
                    or not isinstance(body["action"], str)):
                raise ValueError
        except ValueError:
            return self.reply(400, {})
        self.server.touch()
        try:
            result = app.command(**body)
        except ValueError as exc:
            return self.reply(409, dict(error=str(exc), state=app.state()))
        self.reply(200, result)


def unique_fields(items):
    obj = dict(items)
    if len(obj) != len(items):
        raise ValueError
    return obj


class LocalApp(HTTPServer):
    """One request at a time. Keep the SQLite owner on the same thread."""
    allow_reuse_address = False

    def __init__(self, port):
        super().__init__(("127.0.0.1", port), Handler)
        self.host = "127.0.0.1:" + str(self.server_port)
        self.url = "http://" + self.host
        self.timeout = 0.5
        self.token = secrets.token_urlsafe(32)
        self.last = time.monotonic()
        self.app = Session()

    def get_request(self):
        conn, addr = super().get_request()
        conn.settimeout(1.5)
        return conn, addr

    def touch(self):
        self.app.tick()
        self.last = time.monotonic()

    def run(self, browser):
        try:
            if browser:
                webbrowser.open(self.url)
            if sys.stdout:
                print(self.url, flush=True)
            while not self.app.exiting and time.monotonic() - self.last < 120:
                self.handle_request()
        finally:
            self.app.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--headless", action="store_true")
    parser.add_argument("--port", type=int, default=47831)
    args = parser.parse_args()
    try:
        with LocalApp(args.port) as server:
            server.run(not args.headless)
    except OSError:
        if args.headless or sys.platform != "win32":
            raise
        import ctypes
        ctypes.windll.user32.MessageBoxW(0, "앱 실행 상태와 로컬 포트를 확인하세요.", "Stock", 48)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
