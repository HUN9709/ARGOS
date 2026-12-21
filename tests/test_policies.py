"""Integration of real Studio artifacts, candidate signals and symbol-level comparison books."""
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from app import argos_policies as api
from app import argos_studio as studio
from app.argos_scope import open_scope


def minutes(n=45, us=False):
    start = datetime.fromisoformat("2026-12-18T14:30:00+00:00" if us else "2026-12-18T09:00:00+09:00")
    rows = []
    for i in range(1, n+1):
        close = str(100+i) if us else 90000 + i*30
        rows.append(dict(at=(start+timedelta(minutes=i)).isoformat(), open=close, high=close, low=close,
                         close=close, volume=20+i))
    return rows


class PolicyIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        config = dict(source="synthetic", run_ids=[], epochs=1, fee_bps=10, tax_bps=20, slippage_bps=5)
        tape = studio._synthetic()
        cls.archive = studio._experiment(config,tape,lambda *_:None)
        cls.report = cls.archive["report"]
        cls.rid = cls.report["run_id"]
        replay = dict(models=cls.archive["models"], model_id=cls.report["model_id"], input_id=cls.report["input_id"])
        cls.replayed = studio._experiment(config,tape,lambda *_:None,replay)["report"]["replay_id"]

    def make(self, verified=True, db=":memory:"):
        session = studio.Studio(open_scope(db),"local-test")
        self.addCleanup(session.close)
        session.state()
        session._record("train",self.rid,self.archive)
        if verified:
            self.assertEqual(self.replayed,self.report["replay_id"])
            session._record("verify",self.rid)
        return session

    def test_replay_required_and_reverification_temporarily_revokes_access(self):
        obj = self.make(verified=False)
        self.assertEqual([x["id"] for x in api.catalog(obj)],["rule"])
        obj._record("verify",self.rid)
        policies = api.catalog(obj)
        self.assertEqual(len(policies),7)
        self.assertEqual({x["seed"] for x in policies[1:]},set(studio.SEEDS))
        self.assertEqual({x["role"] for x in policies[1:]},{"trade","risk"})
        self.assertTrue(all(x["training"]["epochs"] == 1 for x in policies[1:]))
        self.assertNotIn('"q":',json.dumps(policies))
        obj._record("review",self.rid)
        with self.assertRaises(ValueError):
            api.validate(obj,policies[1]["id"],"KR",5)

    def test_invalid_policy_references_and_market_or_interval_mismatch(self):
        obj = self.make()
        token = api.catalog(obj)[1]["id"]
        for wrong in ("PPO", "trade", token.replace(":trade:",":risk:"), token.replace(":7:",":19:"),
                      token.replace(self.rid,"f"*32), {}, None):
            with self.assertRaises(ValueError):
                api.validate(obj,wrong,"KR",5)
        for market,interval in (("US",5), ("KR",1), ("KR",15), ("KR",True)):
            with self.assertRaises(ValueError):
                api.validate(obj,token,market,interval)
        with self.assertRaises(ValueError):
            api.validate(self.make(verified=False),token,"KR",5)

    def test_real_table_read_only_no_retraining_and_no_parameter_alias(self):
        obj = self.make()
        before = obj.export(self.rid)
        policies = api.catalog(obj)
        policies[1]["actions"].clear()
        policies[1]["training"]["epochs"] = 999
        with patch.object(studio.learning,"train",side_effect=AssertionError("unexpected training")):
            for item in policies[1:]:
                token = item["id"]
                verified = api.validate(obj,token,"KR",5)
                self.assertEqual(verified["training"]["epochs"],1)
                self.assertEqual(len(verified["actions"]),3)
                result = api.evaluate(obj,token,"KR:005930",5,minutes(),cost=12,capital=10000000)
                self.assertFalse(result["order_enabled"])
                self.assertEqual(result["decisions"],7)
                self.assertNotEqual(result["signal"],"보류")
                self.assertEqual(result["history"][0]["at"],minutes()[14]["at"])
                self.assertEqual(result,json.loads(json.dumps(result,allow_nan=False)))
        self.assertEqual(before,obj.export(self.rid))

    def test_persistent_verified_policy_restores_in_own_profile(self):
        db = Path(self.enterContext(TemporaryDirectory()))/"모의.sqlite3"
        with closing(studio.load("trading.portfolio").Portfolio(db)) as portfolio:
            self.assertTrue(portfolio.snapshot()["account_id"])
        obj = self.make(db=db)
        policies = api.catalog(obj)
        obj.close()
        restored = studio.Studio(open_scope(db),"local-test")
        self.addCleanup(restored.close)
        self.assertEqual(api.catalog(restored),policies)
        other = studio.Studio(open_scope(db),"different-ledger")
        self.addCleanup(other.close)
        with self.assertRaises(ValueError):
            api.validate(other,policies[1]["id"],"KR",5)

    def test_cached_policy_requires_valid_studio_archive(self):
        obj = self.make()
        token = api.catalog(obj)[1]["id"]
        with obj.memory:
            obj.memory.execute("UPDATE studio_models SET archive=?", (b"damaged",))
        with self.assertRaises(ValueError):
            api.validate(obj,token,"KR",5)
        self.assertEqual([x["id"] for x in api.catalog(obj)],["rule"])


class ComparisonTests(unittest.TestCase):
    def replay(self, bars, *, cost=20, interval=5):
        return api.evaluate(None,"rule","KR:005930",interval,bars,cost=cost,capital=10000000)

    def test_no_same_bar_fill_or_forced_exit_and_first_missing_minute_expires(self):
        bars = minutes(16)
        first = self.replay(bars[:10])
        self.assertEqual((first["signal"],first["fills"]),("증액",0))
        next_close = self.replay(bars[:11])
        self.assertEqual(next_close["fills"],1)
        self.assertEqual(next_close["held"],10)
        self.assertEqual((next_close["at"],next_close["valued_at"]),(bars[9]["at"],bars[10]["at"]))
        self.assertEqual(next_close["cash"],10_000_000-90330*10-903)
        self.assertEqual(self.replay(bars)["signal"],"유지")
        self.assertEqual(next_close["history"],first["history"])
        skipped = self.replay(bars[:10]+bars[11:])
        self.assertEqual((skipped["signal"],skipped["fills"],skipped["gaps"]),("보류",0,1))
        self.assertIsNone(skipped["return_pct"])

    def test_identical_bars_independent_ledgers_and_costs(self):
        bars = minutes()
        frozen = deepcopy(bars)
        free = self.replay(bars,cost=0)
        paid = self.replay(bars)
        self.assertEqual(free,self.replay(bars,cost=0))
        self.assertEqual(free["input_id"],paid["input_id"])
        self.assertEqual(free["profit"]-paid["profit"],paid["fees"])
        self.assertEqual(frozen,bars)
        self.assertEqual(self.replay([],interval=1)["signal"],"보류")
        self.assertEqual(len(self.replay(bars,interval=1)["history"]),20)

    def test_us_local_clock_and_decimal_amounts(self):
        result = api.evaluate(None,"rule","US:IONQ",15,minutes(45,True),cost=25,capital=10000)
        self.assertEqual(result["currency"],"USD")
        self.assertEqual(result["at"],"2026-12-18T10:15:00-05:00")
        self.assertEqual(result["decisions"],2)
        self.assertEqual((result["held"],result["fees"]),(7,"1.15"))
        self.assertEqual(result["profit"],"96.85")

    def test_bad_input_is_not_reinterpreted_as_a_valid_signal(self):
        for changes in (dict(symbol="000660"),dict(currency="USD"),dict(confirmed=False),
                        dict(volume=True),dict(high=1),dict(close="123"),dict(at="2026-12-18T09:03:00")):
            bars = minutes()
            bars[2].update(changes)
            with self.assertRaises(ValueError):
                self.replay(bars)
        with self.assertRaises(ValueError):
            self.replay(minutes()*2)
