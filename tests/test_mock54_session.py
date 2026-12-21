"""Exercise the bounded broker workflow without a network, a Windows key or user files."""
import copy
import json
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from app import argos_mock54 as m
from app.argos_scope import open_scope

AT = m.END.replace(hour=10)
BEFORE = dict(account="a"*64, cash=10000000, available=10000000, held=0, sellable=0,
              pending=[], history=[])
QUOTE = dict(price=175000, lower=130000, upper=215000)


def report():
    row = dict(action="buy", candidate=True, approved=4, input_reason="eligible", symbol=m.SYMBOL,
               price=175000, valid=True, decision_id="b"*32, cutoff_seq=7,
               occurred=AT.isoformat(), deadline=(AT + m.timedelta(seconds=2)).isoformat(),
               completed_at=(AT + m.timedelta(seconds=3)).isoformat(),
               expires_at=(AT + m.timedelta(seconds=7)).isoformat())
    return dict(run_id="a"*32, complete=False, assessment=dict(live=True, ready=True),
                missed=0, gaps=[], external_requests=0, order_enabled=False,
                evaluation=dict(rows=[row], strategy=m.STRATEGY))


class Wire:
    def __init__(self):
        self.calls = []
        self.active = {}
        self.history = []

    def send(self, op, side, symbol, qty, price, *, original, root, allowed):
        if not allowed():
            raise m.Halt("disabled")
        self.calls.append((op, side, symbol, qty, price, original, root))
        oid = str(1234500+len(self.calls))
        fill = len(self.calls) == 1
        row = dict(order=oid, original=original or "0000000", side=side, symbol=symbol, qty=qty,
                   price=price, operation=op, remaining=0 if fill or op=="cancel" else 1,
                   fill="0123456" if fill else "0000000", units=int(fill),
                   execution=175000 if fill else 0, fee=150 if fill else None, tax=0)
        self.history.append(row)
        if original:
            self.active.pop(original)
        if row["remaining"]:
            self.active[oid] = row
        return oid

    def pending(self):
        return list(self.active.values())

    def query(self):
        return dict(BEFORE, cash=9824850, available=9824850, held=1, sellable=1,
                    pending=self.pending(), history=copy.deepcopy(self.history))


class SessionTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.scope = open_scope(Path(folder)/"paper.sqlite3")
        self.enterContext(patch.object(m, "now", return_value=AT+m.timedelta(seconds=4)))
        server = SimpleNamespace(scope=self.scope, app=SimpleNamespace(account=dict(account_id="id")))
        ex = self.ex = m.Exercise(server, m.APPROVAL)
        ex.api = m.load("trading.kiwoom_mock54")
        ex.wire = Wire()
        ex.enabled = lambda: True
        ex.checked_account = BEFORE["account"]
        ex.checked = time.monotonic()
        ex.state = dict(rev=0, status="watching", orders=[], reserved=0, before=m.balance(BEFORE))
        ex.row = report()["evaluation"]["rows"][0]
        ex.signal = lambda: ex.row
        ex.book.save(ex.state)

    def test_signal_only_in_new_live_window(self):
        r = report()
        test = lambda: m.fresh(r, "a"*32, AT-m.timedelta(minutes=11), m.now())
        self.assertTrue(test())
        self.assertFalse(m.fresh(r, "c"*32, AT-m.timedelta(minutes=11), m.now()))
        self.assertFalse(m.fresh(r, "a"*32, AT, m.now()))
        self.assertFalse(m.fresh(r, "a"*32, AT-m.timedelta(minutes=11), AT+m.timedelta(seconds=8)))
        for k, v in (("complete", True), ("missed", 1), ("gaps", [1]), ("external_requests", 1)):
            r = {**report(), k:v}
            self.assertFalse(test())
        for k, v in (("approved", 1), ("symbol", "000660"), ("valid", False), ("action", "keep"),
                     ("price", 200001), ("input_reason", "partial")):
            r = report()
            r["evaluation"]["rows"][0][k] = v
            self.assertFalse(test())

    def test_one_fill_amend_cancel_restart(self):
        ex = self.ex
        ex.execute(QUOTE)
        self.assertEqual([c[0] for c in ex.wire.calls], ["submit","submit","amend","cancel"])
        self.assertTrue(all(c[1:4] == ("buy","005930",1) for c in ex.wire.calls))
        ex.compare()
        self.assertEqual(ex.state["status"], "matched")
        view = m.display(self.scope, "id")
        self.assertEqual((view["filled"], view["fees"], view["reserved"]), (1,150,0))
        self.assertEqual([o["status"] for o in view["orders"]], ["filled","amended","cancelled","accepted"])
        self.assertNotIn("1234501", json.dumps(view))
        self.assertNotIn("0123456", json.dumps(view))
        self.assertNotIn(BEFORE["account"], json.dumps(view))
        self.assertEqual(m.display(self.scope, "another")["status"], "blocked")
        other = m.Book(self.scope,"id").read()
        snap = ex.wire.query()
        snap["history"].append(copy.deepcopy(snap["history"][0]))
        m.reconcile(other, snap)
        self.assertEqual(other["filled"], 1)
        self.assertEqual(other["fees"], 150)
        self.assertEqual(len(ex.wire.calls), 4)
        with self.assertRaises(m.Halt):
            ex.issue("submit", 150000)

    def test_outstanding_missing_and_cash_mismatch(self):
        ex = self.ex
        ex.execute(QUOTE)
        for field, bad in (("pending", [{}]), ("account", "b"*64), ("cash", 9824849),
                           ("available", 9824851), ("held", 0), ("history", [])):
            snapshot = dict(ex.wire.query(), **{field:bad})
            with self.assertRaises(m.Halt):
                m.reconcile(copy.deepcopy(ex.state), snapshot)
        self.assertEqual(ex.book.read()["status"], "pending")

    def test_unknown_never_repeats(self):
        ex = self.ex
        def lost(*args, **kwargs):
            self.assertEqual(ex.book.read()["orders"][0]["status"], "pending")
            raise ex.api.Unknown("no_response")
        with patch.object(ex.wire, "send", side_effect=lost) as send:
            with self.assertRaises(ex.api.Unknown):
                ex.execute(QUOTE)
            with self.assertRaises(m.Halt):
                ex.execute(QUOTE)
            self.assertEqual(send.call_count, 1)
        self.assertEqual(ex.book.read()["orders"][0]["status"], "unknown")
        self.assertGreater(ex.book.read()["reserved"], 0)

    def test_guard_blocks_third_party_cancel_and_price(self):
        ex = self.ex
        for args in (("cancel",0,"1234567","1234567"), ("submit",200100), ("amend",5)):
            with self.assertRaises(m.Halt):
                ex.issue(*args)
        self.assertEqual(ex.wire.calls, [])
        for override in (dict(available=10), dict(pending=[{}]), dict(sellable=5)):
            with self.assertRaises(m.Halt):
                m.account_from({**BEFORE, **override})
        with self.assertRaises(m.Halt):
            m.prices(dict(QUOTE,price=200500))
        self.assertFalse(m.window(m.END))
        self.assertFalse(m.window(m.END-m.timedelta(days=1)))

    def test_modified_book_blocks_dispatch(self):
        prior = self.ex.book.read()
        self.ex.book.save(prior)
        with self.assertRaises(m.Halt):
            self.ex.issue("submit", 175000)
        self.assertFalse(self.ex.wire.calls)

    def reject_first(self):
        ex = self.ex
        ex.run_id = "a"*32
        with patch.object(ex.wire, "send", side_effect=ex.api.Rejected("20", "kt10000")):
            with self.assertRaises(ex.api.Rejected):
                ex.execute(QUOTE)
        self.assertFalse(m.unused_resting_leg(ex.state))
        self.assertGreater(ex.state["reserved"], 0)
        for conflict in ({"pending":[{}]}, {"cash":10}, {"history":[{}]}):
            with self.assertRaises(m.Halt):
                m.reconcile(ex.state, dict(BEFORE, **conflict))
        m.reconcile(ex.state, BEFORE)
        self.assertEqual((ex.state["status"],ex.state["reserved"]), ("partial",0))
        self.assertTrue(m.unused_resting_leg(ex.state))
        ex.state.update(resting_only=True, rejection_checked=False)
        ex.mode = m.RESTING_ONLY
        return ex

    def test_no_reuse_of_rejected_order(self):
        ex = self.reject_first()
        with self.assertRaises(m.Halt):
            ex.execute(QUOTE)
        self.assertFalse(ex.wire.calls)
        self.assertFalse(m.unused_resting_leg(ex.state))

    def test_second_leg_has_distinct_id_and_cannot_submit_again(self):
        ex = self.reject_first()
        ex.row = dict(ex.row, decision_id="c"*32)
        ex.run_id = "d"*32
        ex.wire.calls.append(None)  # Simulate the resting order in the fixture.
        ex.execute(QUOTE)
        self.assertEqual([entry[0] for entry in ex.wire.calls[1:]], ["submit","amend","cancel"])
        self.assertLess(ex.wire.calls[1][4], QUOTE["price"])
        self.assertEqual(len({o["decision_id"] for o in ex.state["orders"]}),2)
        m.reconcile(ex.state, dict(BEFORE,history=ex.wire.history))
        self.assertEqual((ex.state["status"],ex.state["filled"],ex.state["reserved"]),("partial",0,0))
        with self.assertRaises(m.Halt):
            ex.issue("submit", 150000)

    def test_rejected_both_no_remaining_leg(self):
        ex = self.reject_first()
        ex.row = dict(ex.row, decision_id="c"*32)
        with patch.object(ex.wire, "send", side_effect=ex.api.Rejected("20","kt10000","(RC5006:reason)")):
            with self.assertRaises(ex.api.Rejected):
                ex.execute(QUOTE)
        m.reconcile(ex.state, BEFORE)
        self.assertFalse(m.unused_resting_leg(ex.state))
        self.assertIn("개인공매도",m.public(ex.state)["reason"])
