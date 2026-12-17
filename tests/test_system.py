"""Cross-module offline checks. Run from the project root."""
import json
import unittest

from examples.execution.ledger import ACCOUNT, Ledger, order
from examples.market import Request, paper_price, schedule, stock, subscriptions
from examples.monitor.monitor import Monitor


class MarketTests(unittest.TestCase):
    def test_instrument_and_venue(self):
        self.assertEqual(stock("A005930"), stock("005930"))
        self.assertEqual(paper_price("A005930", "005930", "KRX", 90000), 90000)
        for quote, venue in [("005930", "NXT"), ("000660", "KRX"), ("Q005930", "KRX")]:
            with self.assertRaises(ValueError):
                paper_price("005930", quote, venue, 90000)

    def test_mandatory_first_and_no_partial_coverage(self):
        args = (["005930"], ["A005930", "000660"], ["005380", "005930", "035420"])
        active, deferred = subscriptions(*args, capacity=3)
        self.assertEqual(active, ["000660", "005930", "005380"])
        self.assertEqual(deferred, ["035420"])
        with self.assertRaises(ValueError):
            subscriptions(*args, capacity=1)

    def test_one_tr_per_second_and_expiry_before_completion(self):
        slots = schedule([Request("backfill", "ka10080", 60)] * 80)
        self.assertEqual(slots, list(range(59)) + [None] * 21)

    def test_account_checks_get_first_slot_and_buckets_are_separate(self):
        batch = [Request("backfill", str(i), 2) for i in range(5)]
        batch += [Request("reconcile", "balance", 2), Request("cancel", "cancel", 2)]
        self.assertEqual(schedule(batch), [0, 0, 0, 0, None, 0, 0])


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.m = Monitor(clock=lambda: self.now)
        self.m.heartbeat()
        self.assertTrue(self.m.resume())
        self.l = Ledger(":memory:")
        self.addCleanup(self.l.db.close)
        self.assertTrue(self.l.reconcile(account=ACCOUNT, complete=True, since=0,
                        held=8, available=1000, sellable=8, orders={
                            "old": order("BUY", 5, 100, 20261217)}))
        self.l.control(True)

    def event(self, code, key, seq, **extras):
        msg = dict(type=code, incident_id=key, seq=seq, **extras)
        return self.m.propose(json.dumps(msg))

    def queue(self, seq, target=20, cap=100):
        generation = self.m.generation
        ticket = self.l.issue(seq, 20261217, expires=60)
        price = paper_price("005930", "A005930", "KRX", 100)
        return lambda: self.l.submit(ticket, target=target, price=price, cap=cap,
                    now=self.now, allowed=lambda: self.m.can_send("005930", generation))

    def test_partial_recovery_never_sends_and_old_ticket_stays_invalid(self):
        self.event("order_unknown", "o", 1)
        self.event("feed_disconnected", "f", 1, symbol="005930")
        self.event("ledger_error", "l", 1)
        self.event("feed_reconciled", "f", 2, symbol="005930")
        self.assertFalse(self.m.resume())
        self.assertEqual(self.queue(1)(), "BLOCKED")
        self.event("order_reconciled", "o", 2)
        self.assertFalse(self.m.resume())
        self.assertEqual(self.queue(2)(), "BLOCKED")
        previous = self.queue(3)
        self.event("ledger_reconciled", "l", 2)
        self.assertTrue(self.m.resume())
        self.assertEqual(previous(), "BLOCKED")
        self.assertEqual(self.l.read()["commands"], [])
        self.assertEqual(self.queue(4)(), "BUY")
        self.assertEqual(self.l.read()["orders"]["demo-4"]["qty"], 7)

    def test_pause_and_lease_expiry_during_queue_wait(self):
        old = self.queue(1)
        self.m.pause()
        self.assertTrue(self.m.resume())
        self.assertEqual(old(), "BLOCKED")
        waiting = self.queue(2)
        self.now = 15
        self.assertEqual(waiting(), "BLOCKED")
        self.assertEqual(self.l.read()["commands"], [])

    def test_cap_tightening_cancels_only_the_excess_order(self):
        self.assertEqual(self.queue(1, target=20, cap=10)(), "CANCEL")
        self.assertEqual(self.l.read()["commands"][0]["value"], "old")
        self.assertTrue(self.l.report("old", 2, "CANCELLED"))
        self.assertEqual(self.queue(2, target=20, cap=10)(), "LIMIT")
        self.assertEqual(self.l.read()["held"], 10)
        self.assertEqual(len(self.l.read()["commands"]), 1)
