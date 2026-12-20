"""End-to-end order, reconciliation and accounting paths on isolated paper accounts."""
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from app.argos_engine import Session, KST


A, B = "005930", "000660"


class Acceptance(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "검증 계좌.sqlite3"
        self.instant = datetime(2026, 12, 17, 10, 30, tzinfo=KST)
        self.seconds = 0
        self.start()

    def start(self):
        self.app = Session(self.db, clock=lambda: self.seconds, wall_clock=lambda: self.instant)
        self.addCleanup(self.app.close)

    def restart(self):
        self.app.close()
        self.start()
        self.assertEqual(self.app.state()["mode"], "off")

    def cmd(self, action, **args):
        return self.app.command(action, self.app.revision, **args)["state"]

    def key(self, symbol=A):
        return next(o["request_id"] for o in self.app.state()["open_orders"] if o["symbol"] == symbol)

    def test_one_million_cash_two_symbols_cannot_both_reserve_700k(self):
        self.cmd("cash", amount=-9_000_000)
        for symbol in (A, B):
            self.cmd("quote", symbol=symbol, price=100_000)
        self.cmd("paper")
        self.cmd("buy", symbol=A, qty=7, staged=True)
        with self.assertRaisesRegex(ValueError, "현금"):
            self.cmd("buy", symbol=B, qty=7, staged=True)
        state = self.app.state()
        self.assertEqual((state["reserved"], state["available"]), (700_000, 300_000))
        self.assertEqual(state["events"][0]["kind"], "보류")
        self.assertIn("현금", state["events"][0]["message"])
        self.cmd("buy", symbol=B, qty=3, staged=True)
        with self.assertRaises(ValueError):
            self.cmd("cash", amount=-1)
        self.restart()
        self.assertEqual(self.app.state()["reserved"], 1_000_000)
        self.assertNotEqual(self.key(A), self.key(B))

    def test_restarted_cancel_matches_continuous_execution(self):
        def path(interrupt):
            self.cmd("costs", enabled=True)
            self.cmd("paper")
            self.cmd("buy", symbol=A, qty=5, staged=True)
            key = self.key()
            self.cmd("fill", request_id=key, qty=1)
            self.cmd("request_cancel", request_id=key)
            if interrupt:
                self.restart()
                self.cmd("paper")
            self.cmd("quote", symbol=A, price=80000)
            late = self.cmd("fill", request_id=key, qty=1)
            self.assertEqual(late["reserved"], 270270)
            self.cmd("confirm_cancel", request_id=key)
            with self.assertRaises(ValueError):
                self.cmd("fill", request_id=key, qty=1)
            self.cmd("quote", symbol=A, price=100000)
            self.cmd("sell", symbol=A, qty=2)
            self.cmd("cash", amount=50000)
            s = self.cmd("cash", amount=-10000)
            self.assertEqual((s["profit"], s["realized"], s["day_profit"]), (29230,)*3)
            self.assertEqual((s["fees"], s["taxes"], s["daily_flow"]), (370, 400, 40000))
            self.assertEqual(s["cash"], 10069230)
            self.assertEqual(s["withdrawable"], s["cash"]-199400)
            self.assertEqual(s["settlements"], [
                {"day": "2026-12-21", "buy": 170170, "sell": 199400, "net": 29230}])
            self.cmd("next_day")
            if interrupt:
                self.restart()
            s = self.cmd("next_day")
            self.assertEqual((s["day_profit"], s["daily_flow"], s["daily_fees"]), (0, 0, 0))
            self.assertEqual(s["withdrawable"], s["cash"])
            self.assertEqual(s["settlements"], [])
            self.assertEqual(s["daily"][0]["profit"], 29230)
            self.assertEqual(s["daily"][1]["profit"], 0)
            self.assertFalse(self.app.audit.verify())
            return {key: s[key] for key in ("cash", "equity", "assets", "daily", "fees",
                                           "taxes", "available", "reserved", "count", "profit")}
        reference = path(False)
        self.app.close()
        self.db = self.db.with_name("restarted.sqlite")
        self.start()
        self.assertEqual(path(True), reference)

    def test_external_unknown_and_cancel_recover_independently(self):
        self.cmd("paper")
        self.cmd("external", symbol=A, qty=3, side="buy")
        external = self.key()
        for action in ("request_cancel", "confirm_cancel"):
            with self.assertRaises(ValueError):
                self.cmd(action, request_id=external)
        with self.assertRaises(ValueError):
            self.cmd("buy", symbol=A, qty=1, delay=30)
        self.cmd("fill", request_id=external, qty=1)
        self.cmd("unknown", symbol=B, qty=1, side="buy")
        unknown = self.key(B)
        self.restart()
        with self.assertRaises(ValueError):
            self.cmd("paper")
        s = self.cmd("reconcile")
        self.assertFalse(s["locked"])
        self.assertFalse(s["paper_enabled"])
        self.assertEqual((s["reserved"], s["count"]), (380000, 1))
        self.assertEqual(self.key(B), unknown)
        self.cmd("paper")
        self.cmd("request_cancel", request_id=unknown)
        self.cmd("confirm_cancel", request_id=unknown)
        self.assertEqual(self.app.state()["reserved"], 180000)
        s = self.cmd("fill", request_id=external, qty=2)
        self.assertEqual(s["count"], 2)
        self.assertEqual(s["assets"][0]["held"], 3)
        self.assertEqual(self.app.ledger.db.execute("SELECT count(*) FROM orders").fetchone()[0], 2)
        self.assertFalse(self.app.audit.verify())

    def test_unacknowledged_order_survives_abrupt_process_death(self):
        self.app.close()
        script = """import os,sys
from datetime import datetime
from app.argos_engine import Session, KST
app = Session(sys.argv[1], wall_clock=lambda: datetime(2026,12,17,10,30,tzinfo=KST))
app.command('paper',0)
app.command('unknown',1,side='buy',symbol='005930',qty=2)
os._exit(37)
"""
        result = subprocess.run([sys.executable, "-B", "-c", script, str(self.db)],
                                cwd=Path(__file__).resolve().parents[1], timeout=15)
        self.assertEqual(result.returncode, 37)
        self.restart()
        self.assertTrue(self.app.locked)
        self.assertEqual(self.app.state()["reserved"], 180000)
        self.cmd("reconcile")
        self.restart()
        self.assertEqual(len(self.app.state()["open_orders"]), 1)
        self.assertEqual(self.app.state()["count"], 0)
        self.assertFalse(self.app.locked)

    def test_missing_event_never_unlocks_even_if_account_totals_balance(self):
        self.cmd("paper")
        self.cmd("buy", symbol=A, qty=2, staged=True)
        self.cmd("fill", request_id=self.key(), qty=1)
        self.app.close()
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("DELETE FROM paper_activity WHERE version=1")
        self.restart()
        self.assertTrue(self.app.locked)
        for action in ("paper", "reconcile", "next_day"):
            with self.assertRaises(ValueError):
                self.cmd(action)
        self.assertEqual(self.app.state()["reserved"], 90000)
        self.assertFalse(self.app.state()["paper_enabled"])

    def test_account_diff_before_new_day_keeps_reservations(self):
        self.cmd("paper")
        self.cmd("buy", symbol=A, qty=2, staged=True)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE orders SET price=85000")
        self.instant += timedelta(days=1)
        self.app.tick()
        self.assertTrue(self.app.locked)
        self.assertEqual(self.app.state()["day"], "2026-12-17")
        self.assertEqual(self.app.state()["reserved"], 170000)
        with self.assertRaises(ValueError):
            self.cmd("reconcile")

    def test_rollover_cancels_only_unsubmitted_delay(self):
        self.cmd("paper")
        self.cmd("buy", symbol=A, qty=2, staged=True)
        self.cmd("buy", symbol=B, qty=1, delay=30)
        self.instant += timedelta(days=1)
        self.app.tick()
        s = self.app.state()
        self.assertEqual((s["day"], s["mode"], s["reserved"]), ("2026-12-18", "off", 180000))
        self.assertIsNone(s["pending"])
        self.cmd("paper")
        self.cmd("fill", request_id=self.key(), qty=2)
        self.cmd("sell", symbol=A, qty=2, staged=True)
        self.restart()
        self.assertEqual(self.app.state()["assets"][0]["sellable"], 0)
        self.cmd("paper")
        with self.assertRaises(ValueError):
            self.cmd("sell", symbol=A, qty=1)

    def test_approval_fields_are_checked_individually(self):
        self.cmd("paper")
        self.cmd("buy", symbol=A, qty=1, delay=30)
        pending = self.app.pending
        # Simulate a healthy engine throughout the delay.
        self.seconds = 10
        self.app.tick()
        self.seconds = 20
        self.app.tick()
        self.seconds = 30
        for key, value in vars(pending.approval).items():
            broken = value+"x" if isinstance(value, str) else value+1
            if key == "deadline":
                broken = self.seconds
            changed = replace(pending.approval, **{key: broken})
            with self.subTest(field=key), self.assertRaises(ValueError):
                self.app._submit(replace(pending, approval=changed), "delayed")
        self.assertEqual(self.app.ledger.snapshot()["count"], 0)
        self.app.tick()
        self.assertEqual(self.app.ledger.snapshot()["count"], 1)
        stored = self.app.ledger.db.execute(
            "SELECT approval FROM paper_activity WHERE version=1").fetchone()[0]
        self.assertEqual(json.loads(stored), vars(pending.approval))

    def test_write_failure_rolls_back_ledger_and_receipt_together(self):
        self.cmd("paper")
        self.app.ledger.db.execute("""CREATE TRIGGER fault BEFORE INSERT ON paper_activity
            WHEN NEW.version IS NOT NULL BEGIN SELECT RAISE(ABORT, 'simulated fault'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.cmd("buy", symbol=A, qty=1)
        self.restart()
        self.assertEqual(self.app.state()["count"], 0)
        self.assertEqual(self.app.state()["cash"], 10000000)
        self.assertFalse(self.app.locked)
