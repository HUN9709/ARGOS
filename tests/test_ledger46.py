"""4.6.2 deterministic ledger tests. No profiles, files, credentials or broker calls."""
from copy import deepcopy
from datetime import datetime, timedelta
import json
import unittest
from unittest.mock import patch

from app import argos_ledger46 as ledger, argos_studio as studio


SYMBOL = "005930"
START = datetime.fromisoformat("2026-12-11T15:15:00+09:00")


def at(second, day=0):
    return (START+timedelta(days=day, seconds=second)).isoformat()


def tick(second, price=10000, qty=3, **changes):
    when = at(second)
    return dict(dict(kind="tick", id=str(second), market="KRX", symbol=SYMBOL, day=when[:10],
                     occurred=when, collected=when, available=when, source="stream", seq=1,
                     price=price, volume=qty), **changes)


def quote(second, **changes):
    event = tick(second, kind="quote", bid=9990, ask=10010, bid_qty=1, ask_qty=2)
    del event["price"], event["volume"]
    return dict(event, **changes)


def frame(second, price, *ticks, day=0):
    when = at(second, day)
    bar = dict(occurred=when, available=when, confirmed=True, symbol=SYMBOL, close=price)
    return dict(at=when, input_cutoff=when, order_at=when, decision_at=when,
                views={SYMBOL:dict(ready=True, bars=[bar])}, ticks=ticks)


def choice(second, target=None, day=0):
    return dict(at=at(second, day), choices=[dict(symbol=SYMBOL, approved_bps=target,
                                                  intent="keep" if target is None else "target")])


def sample():
    days = [[frame(0, 10000, tick(3)), frame(300, 10000, tick(301, 10100, 2)),
             frame(600, 10100)],
            [frame(0, 9900, day=3), frame(300, 9900, day=3)]]
    return days, [choice(0, 1000), choice(300, 0), choice(0, day=3)]


def split(old=1, new=2):
    return dict(id="split", symbol=SYMBOL, kind="split", day=at(0,3)[:10], available=at(0,3),
                price_basis="unadjusted", old=old, new=new)


class AccountTests(unittest.TestCase):
    def partial(self):
        a = ledger.Account(100000, slippage_bps=0)
        a.submit("b", SYMBOL, "buy", 3, 10000, at(0), at(300))
        self.assertEqual(a.reserved, 30030)
        self.assertEqual(a.equity({}), 100000)
        self.assertTrue(a.execute(tick(3)))
        self.assertEqual(a.basis[SYMBOL], 30030)
        a.submit("s", SYMBOL, "sell", 3, 10100, at(300), at(600))
        self.assertTrue(a.execute(tick(301, 10100, 2)))
        return a

    def test_protocol_example_restart_and_gap(self):
        a = self.partial()
        self.assertEqual(a.cash, 90110)
        self.assertEqual(a.positions, {SYMBOL:1})
        self.assertEqual(a.basis, {SYMBOL:10010})
        self.assertEqual(a.realized, 120)
        self.assertEqual(a.equity({SYMBOL:10100}), 100210)
        state = json.loads(json.dumps(a.checkpoint()))
        resumed = ledger.Account.restore(state)
        self.assertEqual(resumed.snapshot()["reserved_shares"], {SYMBOL:1})
        self.assertEqual(resumed.snapshot()["open_orders"][0]["remaining"], 1)
        self.assertFalse(resumed.execute(tick(301, 10100, 2)))
        self.assertEqual(resumed.expire(at(0, 3)), 1)
        self.assertEqual(resumed.expire(at(0, 3)), 0)
        self.assertEqual(resumed.snapshot()["reserved_shares"], {})
        self.assertEqual(resumed.equity({SYMBOL:9900}), 100010)
        self.assertEqual(resumed.cash, 90110)
        self.assertEqual(resumed.orders["s"]["status"], "expired")
        self.assertEqual(ledger.Account.restore(resumed.checkpoint()).checkpoint(), resumed.checkpoint())

    def test_partial_then_cancel_and_late_notice(self):
        a = self.partial()
        self.assertTrue(a.cancel("s", at(310)))
        self.assertFalse(a.cancel("s", at(310)))
        self.assertFalse(a.execute(tick(320)))
        self.assertEqual(a.orders["s"]["status"], "cancelled")
        self.assertFalse(a.pending)
        self.assertEqual(a.positions, {SYMBOL:1})
        self.assertEqual(ledger.Account.restore(a.checkpoint()).snapshot(), a.snapshot())

    def test_multiple_fills_allocate_full_basis(self):
        a = self.partial()
        self.assertTrue(a.execute(tick(330, 10200, 2)))
        self.assertFalse(a.positions or a.basis or a.reserved or a.pending)
        self.assertEqual(a.cash, 100280)
        self.assertEqual(a.realized, 280)
        self.assertEqual(a.orders["s"]["status"], "filled")

    def test_split_restart_with_remaining_share(self):
        a = self.partial()
        a.expire(at(0,3))
        for bad in (split(2,1), dict(split(), available=at(1,3)), dict(split(), price_basis="adjusted")):
            with self.assertRaises(ValueError):
                a.apply_action(bad, at(0,3))
        a.apply_action(split(), at(0,3))
        resumed = ledger.Account.restore(a.checkpoint())
        self.assertFalse(resumed.apply_action(split(), at(0,3)))
        self.assertEqual(resumed.positions, {SYMBOL:2})
        self.assertEqual(resumed.basis, {SYMBOL:10010})
        self.assertEqual(resumed.equity({SYMBOL:5050}), 100210)

    def test_reject_tampered_restart_or_conflicting_notice(self):
        a = self.partial()
        for key in ("cash", "available", "realized"):
            state = a.checkpoint()
            state["state"][key] += 1
            with self.assertRaises(ValueError):
                ledger.Account.restore(state)
        with self.assertRaises(ValueError):
            a.execute(tick(301, 10099, 2))

    def test_cash_reservations_limit_gap_and_release(self):
        a = ledger.Account(60060, slippage_bps=0)
        a.submit("b", SYMBOL, "buy", 3, 10000, at(0), at(300))
        a.submit("other", "000660", "buy", 3, 10000, at(0), at(300))
        self.assertEqual(a.snapshot()["available"], 0)
        self.assertTrue(a.execute(tick(3, 11000)))
        self.assertEqual(a.positions, {SYMBOL:2})
        self.assertEqual(a.pending["000660"]["reserve"], 30030)
        self.assertEqual(a.snapshot()["available"], 0)
        self.assertTrue(a.cancel("b", at(10)))
        self.assertEqual(a.reserved, 30030)
        self.assertEqual(a.snapshot()["available"], 8008)
        self.assertEqual(a.expire(at(300)), 1)
        self.assertEqual(a.cash, 38038)

    def test_no_short_no_unfunded_order_no_duplicate_open(self):
        a = ledger.Account(10010)
        for side, qty in (("buy", 2), ("sell", 1), ("buy", True), ("buy", -1)):
            with self.assertRaises(ValueError):
                a.submit("b", SYMBOL, side, qty, 10000, at(0), at(300))
        a.submit("b", SYMBOL, "buy", 1, 10000, at(0), at(300))
        with self.assertRaises(ValueError):
            a.submit("b2", SYMBOL, "buy", 1, 10000, at(0), at(300))
        self.assertFalse(a.execute(tick(1)))
        self.assertEqual(a.expire(at(300)), 1)
        self.assertEqual(a.snapshot()["available"], 10010)

    def test_only_timely_original_market_events(self):
        a = ledger.Account(100000)
        a.submit("b", SYMBOL, "buy", 3, 10000, at(2), at(300))
        for event in (tick(2), tick(3, duplicate=True), tick(3, version=2), tick(3, halted=True),
                      tick(3, available=at(300)), tick(3, collected=at(1)), tick(300),
                      tick(4, source="inferred"), tick(4, qty=0), quote(3, ask_qty=0),
                      quote(4, bid=10100)):
            self.assertFalse(a.execute(event))
        self.assertTrue(a.execute(tick(3)))
        self.assertEqual(len(a.receipts), 1)

    def test_bid_ask_depth_and_impact_charged_once(self):
        a = ledger.Account(100000, impact_bps=3)
        a.submit("b", SYMBOL, "buy", 3, 10000, at(0), at(300))
        a.execute(quote(3))
        self.assertEqual(a.positions, {SYMBOL:2})
        b, = a.receipts
        self.assertEqual((b["reference"], b["price"], b["slippage"], b["impact"]), (10010,10020,12,8))
        self.assertEqual(a.cash, 100000-20040-20)
        a.expire(at(300))
        a.submit("s", SYMBOL, "sell", 2, 10000, at(300), at(600))
        a.execute(quote(303))
        s = a.receipts[-1]
        self.assertEqual((s["qty"], s["reference"], s["price"], s["tax"]), (1,9990,9982,19))
        self.assertEqual(a.cash, 79940+9982-9-19)


class SimulationTests(unittest.TestCase):
    def run_sample(self, policy="carry", data=None, **kwargs):
        return ledger.simulate(*(data or sample()), policy, initial=300000, slippage_bps=0, **kwargs)

    def test_partial_liquidation_preserves_failure_and_expires_next_day(self):
        days, events = sample()
        events[1] = choice(300)  # pre-scheduled liquidation overrides a hold.
        out = self.run_sample("liquidate", (days, events))
        first, last = out["days"]
        self.assertTrue(first["liquidation_failed"])
        self.assertEqual(first["reserved_shares"], {SYMBOL:1})
        self.assertEqual((first["cash"], first["equity"]), (290110, 300210))
        self.assertEqual((last["gap_krw"], last["intraday_krw"]), (-200, 0))
        self.assertEqual((out["expired"], out["liquidation_failures"], out["partial_fills"]), (1, 2, 1))
        self.assertEqual(last["positions"], {SYMBOL:1})
        self.assertEqual((out["profit"], out["fills"]), (10,2))

    def test_carry_no_repurchase_gap_once_and_fixed_fills(self):
        out = self.run_sample()
        self.assertEqual(out["liquidation_failures"], 0)
        self.assertEqual(out["gap_krw"], -200)
        self.assertEqual([(r["multiplier"],r["fills"],r["profit"]) for r in out["repriced"]],
                         [(0,2,100), (1,2,10), (2,2,-80)])
        self.assertEqual(out["profit"], sum(d["gap_krw"]+d["intraday_krw"] for d in out["days"]))
        self.assertEqual(out["days"][-1]["basis"], {SYMBOL:10010})
        self.assertFalse(out["days"][-1]["open_orders"])

    def test_no_closing_mark_liquidity(self):
        days, events = sample()
        days[0][1]["ticks"] = []
        days[0][-1]["views"][SYMBOL]["bars"][0]["close"] = 12000
        out = self.run_sample("liquidate", (days, events))
        self.assertEqual(out["fills"], 1)
        self.assertEqual(out["days"][0]["positions"], {SYMBOL:3})
        self.assertEqual(out["days"][0]["profit"], 5970)
        self.assertEqual(out["gap_krw"], -6300)

    def test_split_and_net_credit_count_once_and_reconcile_fixed_costs(self):
        days, events = sample()
        dividend = dict(id="credit", kind="dividend", symbol=SYMBOL, day=at(0,3)[:10],
                        available=at(0,3), price_basis="unadjusted", net_krw_per_share=30)
        days[1] = [frame(0,5050,day=3), frame(300,5050,day=3)]
        days[1][0]["corporate_actions"] = [dividend, dividend, split()]
        out = self.run_sample(data=(days,events))
        self.assertEqual(len(out["actions"]), 2)
        self.assertEqual(out["gap_krw"], 30)
        self.assertEqual(out["days"][-1]["price_gap_krw"], -5050)
        self.assertEqual(out["days"][-1]["corporate_krw"], 5080)
        self.assertEqual([r["profit"] for r in out["repriced"]], [330,240,150])

    def test_latency_and_arrival_order_with_sequence_cutoff(self):
        days, events = sample()
        f = days[0][0]
        f["cutoff_seq"] = f["views"][SYMBOL]["bars"][0]["ingest_seq"] = 4
        f["ticks"] = [tick(5, ingest_seq=6), tick(3, ingest_seq=4), tick(2, ingest_seq=5),
                      tick(4, qty=1, ingest_seq=5)]
        out = self.run_sample(data=(days, events), latency_ms=2000)
        self.assertEqual(out["receipts"][0]["occurred"], at(4))
        self.assertEqual(out["receipts"][0]["qty"], 1)
        self.assertEqual(out["fills"], 1)
        self.assertEqual(out["expired"], 2)
        late = self.run_sample(latency_ms=300000)
        self.assertEqual(late["rejected"]["timeout"], 1)
        self.assertEqual(late["fills"], 0)

    def test_quotes_never_fall_back_to_ticks(self):
        days, events = sample()
        self.assertEqual(self.run_sample(execution="quote")["fills"], 0)
        days[0][0]["quotes"] = [quote(3)]
        out = self.run_sample(data=(days, events), execution="quote")
        self.assertEqual(out["fills"], 1)
        self.assertEqual(out["days"][-1]["positions"], {SYMBOL:2})

    def test_high_first_tick_does_not_allow_a_cheaper_later_tick(self):
        days, events = sample()
        days[0][0]["ticks"] = [tick(1, 400000), tick(2, 10000)]
        out = self.run_sample(data=(days, events))
        self.assertEqual(out["fills"], 0)
        self.assertEqual(out["rejected"]["cash"], 1)
        self.assertEqual(out["expired"], 1)

    def test_unaffordable_fixed_fills_flag_shortfall_without_resizing(self):
        days, events = sample()
        days[0][0]["ticks"] = [tick(1, 99850)]
        out = self.run_sample(data=(days, events))
        self.assertEqual(out["receipts"][0]["qty"], 3)
        self.assertEqual([cost["cash_shortfall"] for cost in out["repriced"]], [0, 0, 149])
        self.assertEqual([cost["fills"] for cost in out["repriced"]], [2, 2, 2])

    def test_bad_order_dates_missing_prices_and_incomplete_logs_rejected(self):
        for kind in ("date", "time", "views", "log", "target", "corporate_actions"):
            days, events = sample()
            if kind == "date":
                days.reverse()
            elif kind == "time":
                days[0][0]["order_at"] = at(-1)
            elif kind == "log":
                events.pop()
            elif kind == "target":
                events[0]["choices"][0]["approved_bps"] = 1001
            else:
                days[0][1][kind] = {} if kind == "views" else [{"cash":5}]
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                self.run_sample(data=(days, events))


class StudioReplayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.groups = studio._synthetic()
        config = dict(source="synthetic", run_ids=[], epochs=1, fee_bps=10, tax_bps=20, slippage_bps=5)
        cls.base = studio._experiment(config, cls.groups, lambda *_:None)

    def test_complete_replay_without_training_or_reinference(self):
        with patch.object(studio.learning, "train", side_effect=AssertionError), \
                patch.object(studio, "_decision", side_effect=AssertionError):
            for policy in ("carry", "liquidate"):
                result = ledger.analyze(self.groups, self.base, policy)
                self.assertEqual(result, json.loads(json.dumps(ledger.analyze(self.groups, self.base, policy))))
                self.assertEqual(result["summary"]["accounts"], 24)
                self.assertFalse(result["summary"]["external_requests"])
                self.assertTrue(result["summary"]["reconciled"])
                for row in result["rows"]:
                    self.assertEqual(row["profit"], row["repriced"][1]["profit"])
                    self.assertEqual(len(row["days"]), 2 if row["period"] == "test" else 1)
                    if policy == "liquidate":
                        self.assertFalse(any(d["positions"] for d in row["days"]))

    def test_reject_changed_inputs_or_missing_seed(self):
        groups = deepcopy(self.groups)
        groups["test"][-1][0]["ticks"][0]["price"] += 1
        with self.assertRaises(ValueError):
            ledger.analyze(groups, self.base, "carry")
        changed = deepcopy(self.base)
        del changed["logs"]["test-43-trade_q"]
        with self.assertRaises(ValueError):
            ledger.analyze(self.groups, changed, "carry")
        changed = deepcopy(self.base)
        changed["report"]["config"]["tax_bps"] = 0
        with self.assertRaises(ValueError):
            ledger.analyze(self.groups, changed, "carry")


if __name__ == "__main__":
    unittest.main()
