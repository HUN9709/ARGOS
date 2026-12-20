"""Synthetic, broker-free tests of account-dependent inference and execution."""
from copy import deepcopy
from datetime import datetime, timedelta
from hashlib import sha256
import json
import unittest

from app import argos_feedback as feedback, argos_studio as studio
from argos_replay import _serialize


CODE = "005930"


def session(prices=(100000,101000,102000), day=11):
    """One candidate with a valid 3-bar history and a trade three seconds later."""
    start = datetime.fromisoformat(f"2026-12-{day:02d}T10:00:00+09:00")
    frames = []
    for i, price in enumerate(prices):
        dt = start+timedelta(minutes=5*i)
        at = dt.isoformat()

        def evidence(kind, when, value, volume):
            stamp = when.isoformat()
            item = dict(kind=kind, market="KRX", symbol=CODE, day=at[:10], available=stamp,
                        occurred=stamp, collected=stamp, volume=volume)
            if kind == "bar":
                return dict(item, confirmed=True, close=value)
            return dict(item, price=value, id=stamp, seq=i+1, source="stream")

        bars = [evidence("bar", dt-timedelta(minutes=5*j),
                         prices[i-j] if i >= j else prices[0]+i-j, 30+i-j) for j in (2,1,0)]
        minutes = [evidence("bar", dt-timedelta(minutes=j), price-j, 5) for j in (2,1,0)]
        view = dict(symbol=CODE, ready=True, at=at, input_cutoff=at, cutoff_seq=None,
                    bars=bars, minutes=minutes)
        tick = evidence("tick", dt+timedelta(seconds=3), price, 20)
        frames.append(dict(at=at, input_cutoff=at, cutoff_seq=None, decision_at=at, order_at=at,
                           candidates=[CODE], views={CODE:view}, ticks=[tick] if i < len(prices)-1 else []))
    return frames


def bundle():
    """Keep Q inference real. Force exit when held, otherwise enter whenever possible."""
    def model(kind, scores):
        table = {f"{i:09b}":scores.copy() for i in range(512)}
        m = dict(version=studio.learning.VERSION, seed=7, kind=kind, fee_bps=10, tax_bps=20, q=table)
        return dict(m, digest=studio.learning._digest(m))
    return dict(model=model("trade",dict(keep=0, enter=1, exit=2)),
                risk_model=model("risk",{"veto":0,"half":2,"pass":1}))


class FeedbackTest(unittest.TestCase):
    def setUp(self):
        self.bundle = bundle()

    def run_days(self, days, strategy="trade_q", **opts):
        return feedback.evaluate(days, strategy, 7, self.bundle, trace=True, **opts)

    def test_partial_execution_changes_next_inference_and_all_cashflows(self):
        day = session()
        day[0]["ticks"][0]["volume"] = 2
        day[1]["candidates"] = []
        out = self.run_days([day], impact_bps=2)
        first, second = out["trace"]
        self.assertEqual(first["orders"][0]["remaining"], 8)
        self.assertEqual(first["after"]["reserved"], 800800)
        self.assertEqual(first["after"]["cash"], 9799660)
        self.assertEqual(first["after"]["positions"], {CODE:2})
        self.assertEqual(second["before"]["positions"], {CODE:2})
        self.assertEqual(second["before"]["reserved"], 0)
        self.assertEqual(second["expired"][0]["remaining"], 8)
        self.assertEqual(second["expired"][0]["status"], "expired")
        self.assertEqual(first["next_state_keys"][CODE], second["choices"][0]["state_key"])
        self.assertEqual(second["choices"][0]["proposal"]["target_bps"], 0)
        self.assertEqual(second["fills"][0]["qty"], 2)
        self.assertEqual(second["fills"][0]["price"], 100928)
        self.assertEqual((out["fee"],out["tax"],out["impact"],out["slippage"]), (401,403,82,202))
        self.assertEqual(out["profit"], 912)
        self.assertEqual(out["diagnostics"]["partial_fills"], 1)
        self.assertEqual(out["diagnostics"]["expired"], 1)
        self.assertEqual(second["after"]["positions"], {})
        self.assertGreater(second["reward_bps"], second["risk_reward_bps"])
        self.assertAlmostEqual(out["max_drawdown_pct"], second["after"]["drawdown_pct"])

    def test_no_fill_changes_exit_to_entry_without_reusing_an_old_intent(self):
        day = session()
        full = self.run_days([day])
        day[0]["ticks"] = []
        missed = self.run_days([day])
        self.assertEqual(full["trace"][0]["choices"], missed["trace"][0]["choices"])
        self.assertEqual(full["trace"][1]["choices"][0]["execution_bps"], 0)
        self.assertEqual(missed["trace"][1]["choices"][0]["execution_bps"], 1000)
        self.assertEqual(missed["trace"][1]["fills"][0]["side"], "buy")
        self.assertEqual(missed["trace"][0]["after"]["reserved"], 1001000)
        self.assertEqual(missed["diagnostics"]["unfilled"], 1)
        self.assertNotEqual(full["trace_id"], missed["trace_id"])

    def test_explicit_latency_cutoff_and_timeout(self):
        data = [session()]
        late = self.run_days(data, latency_ms=3000)
        self.assertEqual(late["fills"], 0)
        self.assertEqual(late["diagnostics"]["unfilled"], 2)
        self.assertEqual(late["days"][0]["reserved"], 909909)
        self.assertEqual(self.run_days(data, latency_ms=2999)["fills"], 2)
        timeout = self.run_days(data, latency_ms=300000)
        self.assertEqual(timeout["diagnostics"]["timeout"], 2)
        self.assertEqual(timeout["days"][0]["reserved"], 0)

    def test_explicit_orderbook_uses_opposite_side_even_when_ticks_exist(self):
        day = session()
        for frame in day[:-1]:
            tick = frame["ticks"][0]
            frame["quotes"] = [dict(tick, kind="quote", bid=99990, ask=100010, bid_qty=1, ask_qty=2)]
        out = self.run_days([day])
        first, second = [step["fills"][0] for step in out["trace"]]
        self.assertEqual((first["qty"], first["reference"]), (2,100010))
        self.assertEqual((second["qty"], second["reference"]), (1,99990))
        self.assertEqual(out["days"][0]["reserved_shares"], {CODE:1})
        del day[1]["quotes"]
        with self.assertRaises(ValueError):
            self.run_days([day])

    def test_liquidation_failure_and_carry_keep_distinct_gap_exposure(self):
        days = [session(), session((99000,99000),14)]
        days[0][1]["ticks"][0]["volume"] = 2
        carry = self.run_days(days, "hold")
        close = self.run_days(days, "hold", policy="liquidate")
        self.assertEqual(close["days"][0]["reserved_shares"], {CODE:8})
        self.assertEqual(close["days"][0]["positions"], {CODE:8})
        self.assertEqual(close["trace"][2]["before"]["positions"], {CODE:8})
        self.assertEqual(close["trace"][2]["expired"][0]["remaining"], 8)
        self.assertEqual(close["trace"][2]["fills"][0]["qty"], 8)
        self.assertEqual(close["liquidation_failures"], 1)
        self.assertEqual(close["gap_krw"], -24000)
        self.assertEqual(carry["gap_krw"], -30000)
        self.assertEqual(carry["fills"], 1)
        self.assertEqual(carry["days"][-1]["positions"], {CODE:10})
        self.assertEqual(close["days"][-1]["positions"], {})
        self.assertTrue(close["trace"][1]["liquidation"])
        self.assertEqual(close["trace"][1]["choices"][0]["approved"]["intent"], "keep")
        self.assertEqual(close["trace"][1]["choices"][0]["execution_bps"], 0)

    def test_scaled_rule_only_reduces_increases_and_zero_is_keep(self):
        data = [session((100000, 97000, 96000))]
        raw = self.run_days(data, "rule")
        scaled = self.run_days(data, "scaled", scale_bps=5000)
        zero = self.run_days(data, "scaled", scale_bps=0)
        self.assertEqual(raw["trace"][0]["fills"][0]["qty"], 10)
        self.assertEqual([step["fills"][0]["qty"] for step in scaled["trace"]], [5,5])
        self.assertEqual(scaled["trace"][1]["choices"][0]["execution_bps"], 0)
        self.assertEqual(zero["trace"][0]["choices"][0]["approved"]["intent"], "keep")
        self.assertEqual(zero["fills"], 0)
        self.assertEqual(zero["profit"], 0)

    def test_same_eligible_proposal_before_risk_and_scaled_controls(self):
        data = [session()]
        items = []
        rule = self.run_days(data, "rule", proposal_sink=items.append, proposal_scale_bps=3000)
        self.assertEqual(rule["trace_id"], self.run_days(data, "rule")["trace_id"])
        self.assertEqual(rule["proposal_count"], 1)
        self.assertEqual(rule["proposal_digest"], sha256(_serialize(items[0]).encode()).hexdigest())
        self.assertEqual(items[0]["proposal_id"], rule["trace"][0]["choices"][0]["proposal_id"])
        self.assertEqual((items[0]["qty"], items[0]["scaled_qty"], items[0]["risk_qty"]), (10,3,5))
        self.assertTrue(items[0]["risk_known"])
        self.assertEqual(self.run_days(data, "risk_q")["trace"][0]["fills"][0]["qty"], 5)

    def test_gap_adjustments_are_applied_only_once_and_not_net_of_reservations(self):
        days = [session(), session((51000,51000),14)]
        action = dict(kind="split", old=1, new=2, symbol=CODE, id="x", available=days[1][0]["at"],
                      price_basis="unadjusted", day=days[1][0]["at"][:10])
        days[1][0]["corporate_actions"] = [action, action]
        out = self.run_days(days, "hold")
        self.assertEqual(out["trace"][2]["before"]["positions"], {CODE:20})
        self.assertEqual(out["gap_krw"], 0)
        self.assertEqual(out["days"][-1]["corporate_krw"], 510000)

    def test_model_validation_options_and_missing_valuation_fail_closed(self):
        for kwargs in (dict(scale_bps=-1), dict(policy="reset"), dict(latency_ms=True),
                       dict(proposal_sink=list().append), dict(fee_bps=-1)):
            with self.subTest(opts=kwargs), self.assertRaises(ValueError):
                self.run_days([session()], **kwargs)
        with self.assertRaises(ValueError):
            feedback.evaluate([session()], "risk_q", 19, self.bundle)
        with self.assertRaises(ValueError):
            self.run_days([session(),session()])
        bad = session()
        bad[1]["views"][CODE]["ready"] = False
        with self.assertRaises(ValueError):
            self.run_days([bad])
        bad = session()
        bad[0]["views"][CODE]["input_cutoff"] = bad[1]["at"]
        with self.assertRaises(ValueError):
            self.run_days([bad])
        self.bundle["model"]["q"].clear()
        with self.assertRaises(ValueError):
            self.run_days([session()])


class StudioFeedbackTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        groups = studio._synthetic()
        cls.days = groups["test"]
        cls.models = {s:studio.learning.train(groups["train"],s,epochs=12,slippage_bps=5)
                      for s in studio.SEEDS}

    def test_lookup_matches_direct_inference_every_symbol_and_every_step(self):
        for strategy, model_key in (("trade_q","model"), ("risk_q","risk_model")):
            model = self.models[7]
            out = feedback.evaluate(self.days, strategy, 7, model, trace=True)
            frames = [f for day in self.days for f in day[:-1]]
            for index, (frame, step) in enumerate(zip(frames, out["trace"])):
                for choice in step["choices"]:
                    view = frame["views"][choice["symbol"]]
                    raw, approved, _, error = studio._decision(studio._POLICIES[strategy], model, view,
                        step["before"], choice["candidate"], index % 24 == 0)
                    self.assertFalse(error)
                    self.assertEqual(choice["proposal"], raw)
                    self.assertEqual(choice["approved"], approved)
                    known = studio.learning.state_known(model[model_key], view, step["before"],
                                                        choice["candidate"],raw)
                    self.assertEqual(choice["known"], known)

    def test_streamed_summary_digest_identical_to_full_trace_and_rewards(self):
        original = deepcopy((self.days, self.models))
        out = feedback.evaluate(self.days, "rule", 7, self.models[7], trace=True)
        summary = feedback.evaluate(iter(self.days), "rule", 7, self.models[7])
        self.assertEqual(summary, dict(out, trace=[]))
        self.assertEqual(out, json.loads(json.dumps(out,allow_nan=False)))
        self.assertEqual((self.days,self.models), original)
        self.assertEqual((out["steps"],out["fills"],out["profit"]), (48,7,23403))
        self.assertTrue(out["reconciled"])
        self.assertFalse(out["external_requests"] or out["promoted"])
        self.assertEqual(sum(t["reward_krw"]+t["gap_krw"] for t in out["trace"]),out["profit"])
        self.assertEqual(sum(t["reward_krw"] for t in out["trace"]),out["profit"]-out["gap_krw"])
        for t in out["trace"]:
            self.assertEqual(t["reward_krw"], sum(t["rewards"].values()))
            self.assertEqual(t["reward_krw"], t["after"]["equity"]-t["before"]["equity"])
        for key in ("profit","fills","fee","tax","slippage","impact","turnover_krw"):
            self.assertEqual(out[key],sum(d[key] for d in out["days"]))

    def test_untraded_seed_reports_known_candidate_holds(self):
        for seed, expected in ((7,2),(19,0),(43,0)):
            row = feedback.evaluate(self.days, "trade_q", seed, self.models[seed])
            self.assertEqual(row["fills"], expected)
            d = row["diagnostics"]
            self.assertEqual((d["decisions"],d["candidates"],d["no_candidate"]), (288,58,230))
            if not expected:
                self.assertEqual(d["known_keep"],58)
                self.assertEqual(d["buy_proposals"],0)
                self.assertEqual(d["unfilled"],0)

    def test_future_tick_never_changes_previous_choices_or_rewards(self):
        data = deepcopy(self.days)
        for tick in data[-1][-2]["ticks"]:
            tick["price"] += 100
        a, b = [feedback.evaluate(days,"rule",7,self.models[7],policy="liquidate",trace=True)
                for days in (self.days,data)]
        self.assertEqual(a["trace"][:-1],b["trace"][:-1])
        self.assertEqual(a["trace"][-1]["choices"],b["trace"][-1]["choices"])
        self.assertNotEqual(a["profit"],b["profit"])
        self.assertNotEqual(a["trace_id"],b["trace_id"])


if __name__ == "__main__":
    unittest.main()
