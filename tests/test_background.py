"""ARGOS paper engine regressions. No Windows desktop or trading account needed."""
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

from argos_app import LocalApp, Session, default_database


class Background(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.app = Session(clock=lambda: self.now)
        self.addCleanup(self.app.close)
        self.app.command("paper", 0)

    def order(self, action="buy", symbol="000660", qty=2, delay=30):
        return self.app.command(action, self.app.revision, symbol=symbol, qty=qty, delay=delay)["state"]

    def advance(self, seconds):
        for _ in range(seconds):
            self.now += 1
            self.app.tick()

    def test_trade_without_browser_heartbeats(self):
        self.assertIsNotNone(self.order()["pending"])
        self.advance(29)
        self.assertEqual(self.app.state()["count"], 0)
        self.advance(1)
        self.assertEqual(self.app.state()["available"], 9_600_000)
        self.assertIsNone(self.app.state()["pending"])
        self.advance(180)
        self.assertTrue(self.app.state()["paper_enabled"])
        self.assertEqual(self.app.state()["count"], 1)
        self.order("sell")
        self.advance(31)
        self.assertEqual(self.app.state()["available"], 10_000_000)
        self.assertEqual(self.app.state()["count"], 2)

    def test_cancel_or_stop_drops_pending_and_stale_requests(self):
        self.order()
        with self.assertRaises(ValueError):
            self.order(delay=0)
        self.app.command("cancel", self.app.revision)
        self.advance(45)
        self.order()
        self.app.command("off", self.app.revision)
        self.app.command("paper", self.app.revision)
        self.advance(40)
        self.assertEqual(self.app.state()["count"], 0)

    def test_engine_stall_is_not_browser_idle(self):
        self.order()
        self.now = 31
        self.app.tick()
        self.assertEqual(self.app.state()["mode"], "off")
        self.assertIsNone(self.app.state()["pending"])
        self.assertEqual(self.app.state()["count"], 0)

    def test_overdue_signal_and_tray_interrupt_cannot_commit(self):
        self.order()
        self.advance(29)
        self.now = 35
        self.app.tick()
        self.assertEqual(self.app.state()["count"], 0)
        self.assertIsNone(self.app.state()["pending"])
        self.order()
        self.app.interrupt.set()
        self.advance(30)
        self.assertEqual(self.app.ledger.snapshot()["version"], 0)

    def test_reject_non_fixture_and_ambiguous_inputs(self):
        for args in (dict(qty=True), dict(qty=-1), dict(qty=11), dict(qty=1.5),
                     dict(delay="30"), dict(delay=True), dict(delay=1),
                     dict(symbol="A005930"), dict(symbol="999999"), dict(symbol=[])):
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.order(**args)
        self.assertEqual(self.app.state()["count"], 0)

    def test_unknown_or_damaged_account_never_resets_silently(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "paper.sqlite3"
            path.write_bytes(b"unrecognized")
            with self.assertRaises(sqlite3.DatabaseError):
                Session(path)
            self.assertEqual(path.read_bytes(), b"unrecognized")

    def test_persistent_account_starts_off_and_forgets_only_pending(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {"LOCALAPPDATA": temp}):
            path = default_database()
            self.assertEqual(path, Path(temp) / "ARGOS" / "paper.sqlite3")
            first = Session(path)
            try:
                first.command("paper", 0)
                first.command("buy", 1, symbol="005930", qty=2)
                first.command("buy", 2, symbol="000660", qty=1)
                first.command("sell", 3, symbol="000660", qty=1, delay=30)
                before = first.state()
            finally:
                first.close()
            second = Session(path)
            try:
                s = second.state()
                self.assertEqual(s["mode"], "off")
                self.assertIsNone(s["pending"])
                self.assertEqual(s["cash"], 9_620_000)
                self.assertEqual(s["equity"], 10_000_000)
                self.assertEqual(s["receipts"], before["receipts"])
                self.assertEqual([a["held"] for a in s["assets"]], [2, 1])
                second.command("paper", 0)
                second.command("sell", 1, symbol="000660", qty=1)
                self.assertEqual(second.state()["cash"], 9_820_000)
            finally:
                second.close()

    def test_external_writer_stops_engine_and_discards_signal(self):
        self.order()
        self.app.ledger.trade("005930", "buy", 1, 90_000, request_id="outside",
                              expected_version=0, allowed=lambda: True)
        self.advance(35)
        s = self.app.state()
        self.assertEqual((s["mode"], s["pending"], s["count"]), ("off", None, 1))


class Transport(unittest.TestCase):
    def test_web_commands_and_tray_share_the_same_controller(self):
        ready = threading.Event()

        def serve():
            with LocalApp(0) as server:
                self.server = server
                ready.set()
                server.run(False)

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        self.assertTrue(ready.wait(5))
        server = self.server

        def request(action=None, revision=0, **values):
            http = HTTPConnection(server.host, timeout=5)
            headers = {"X-Argos-Session": server.token, "Origin": server.url,
                       "Content-Type": "application/json"}
            if action:
                body = json.dumps(dict(action=action, revision=revision, **values))
                http.request("POST", "/command", body, headers)
            else:
                http.request("GET", "/state", headers=headers)
            response = http.getresponse()
            result = response.status, json.loads(response.read())
            http.close()
            return result

        try:
            self.assertEqual(request("paper")[0], 200)
            self.assertEqual(request("buy", 1, symbol="000660", qty=1, price=1)[0], 400)
            self.assertEqual(request("buy", 1)[0], 400)
            self.assertEqual(request("buy", 1, symbol="000660", qty=1, delay=30)[0], 200)
            self.assertEqual(request("buy", 1, symbol="000660", qty=1)[0], 409)
            server.enqueue("pause")
            for _ in range(3):
                status, state = request()
                if not state["paper_enabled"]:
                    break
            self.assertEqual((status, state["mode"], state["pending"]), (200, "off", None))
            self.assertEqual(request("live", state["revision"])[0], 409)
        finally:
            server.enqueue("exit")
            thread.join(timeout=4)
        self.assertFalse(thread.is_alive())
