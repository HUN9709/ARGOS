"""Disposable research workspaces, synthetic evidence and local-only worker lifecycle."""
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from app import argos_studio as studio
from argos_lab import Lab
from app.argos_scope import open_scope
from app.argos_training_data import dataset
if __package__:
    from .test_training_data import TrainingDataTests as _Fixtures
else:
    from test_training_data import TrainingDataTests as _Fixtures

# Import a fixture generator only; do not duplicate its unittest suite here.
capture = _Fixtures.capture
del _Fixtures


def config(**changes):
    return dict(dict(source="synthetic", run_ids=[], epochs=2, fee_bps=10, tax_bps=20, slippage_bps=5),
                **changes)


def dense(day):
    """Daily series with exact minute prints and a separate actionable trade after the cutoff."""
    begin = datetime.fromisoformat(day + "T09:00:00+09:00")
    stamp = lambda seconds: (begin + timedelta(seconds=seconds)).isoformat()
    rows = [dict(kind="subscribed", collected=stamp(-2))]
    cumulative = 0
    for i in range(31):
        for sec in (0,20):
            if i == 30 and sec:
                break
            t = 60*i+sec
            cumulative += 10+i
            rows.append(dict(kind="tick", symbol="005930", occurred=stamp(t), collected=stamp(t+.02),
                             available=stamp(t+.04), price=90000+i*20+sec, volume=10+i,
                             cumulative=cumulative))
    rows.extend([dict(kind="clock", collected=stamp(1803)), dict(kind="stop", collected=stamp(1804))])
    return rows


class StudyTest(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory())) / "검증.sqlite3"
        self.scope = open_scope(self.base)
        with closing(studio.load("trading.portfolio").Portfolio(self.scope.db)) as ledger:
            self.ledger_id = ledger.snapshot()["account_id"]
        self.ids = ["a"*32, "b"*32, "c"*32]

    def instance(self, scope=None, ledger=None):
        obj = studio.Studio(scope or self.scope, ledger or self.ledger_id)
        self.addCleanup(obj.close)
        return obj

    def screen(self, obj, action="train", **args):
        state = obj.command(dict(revision=obj.state()["revision"], action=action, **args))
        if state["busy"]:
            obj.thread.join(60)
        state = obj.state()
        self.assertFalse(state["busy"] or state["error"] or state["order_enabled"], state["error"])
        return state

    def seed(self):
        for rid, day in zip(self.ids, ["2026-12-16","2026-12-17","2026-12-18"]):
            capture(self, rid=rid, events=dense(day), source="stream", official=True, reviewed=True)

    def test_synthetic_split_reproduce_restore_and_legacy_lab(self):
        original = self.base.read_bytes()
        obj = self.instance()
        first = self.screen(obj, **config())
        rid = first["selected"]
        report = first["report"]
        self.assertEqual(report["periods"], dict(train=72, validation=24, test=48))
        self.assertEqual(report["run_id"], rid)
        self.assertEqual(len(report["results"]), 24)
        self.assertFalse(report["promoted"] or report["external_requests"] or report["verified"])
        archive = json.loads(obj.export(rid))
        self.assertEqual(archive["report"], report)
        self.assertNotIn(self.ledger_id, str(archive))
        self.assertEqual(len(archive["diagnostics"]), (1+2)*6*3*4)
        for result in report["results"]:
            daily = [r for r in archive["diagnostics"]
                     if all(r[x] == result[x] for x in ("period","strategy","seed"))]
            for field in ("profit","attempts","unseen","holds","failures","evaluated"):
                self.assertEqual(sum(r[field] for r in daily),result[field])
            self.assertEqual(sum(r["buys"]+r["sells"] for r in daily),result["fills"])
            for r in daily:
                self.assertTrue(0 <= r["buys"] <= r["approved"] <= r["proposals"] <= r["candidates"])
                self.assertEqual(r["approval_pct"] is None, not r["proposals"])
                self.assertEqual(r["buy_fill_pct"] is None, not r["approved"])
            self.assertEqual(result["profit"], sum(sum(frame["rewards"].values()) for frame in archive[
                "logs"][f"{result['period']}-{result['seed']}-{result['strategy']}"]))
            if result["strategy"] == "hold":
                self.assertGreater(result["slippage"], 0)
                self.assertEqual(result["taxes"], 0)
                self.assertIsNone(result["unseen_pct"])
            elif result["strategy"] == "trade_q":
                self.assertEqual(result["evaluated"], result["attempts"])
        reviewed = self.screen(obj,"verify",run_id=rid)
        self.assertTrue(reviewed["report"]["verified"])
        self.assertEqual(reviewed["report"]["results"], report["results"])
        second = self.screen(obj, **config(slippage_bps=10))
        self.assertNotEqual(second["report"]["model_id"], report["model_id"])
        self.assertEqual(second["report"]["input_id"], report["input_id"])
        old = self.screen(obj,"select",run_id=rid)
        self.assertEqual(old["selected"], second["selected"])
        self.assertIsNotNone(old["comparison"])
        back = self.screen(obj,"rollback",run_id=rid)
        self.assertEqual(back["selected"], rid)
        self.assertEqual(back["report"]["model_id"], report["model_id"])
        obj.close()
        restored = self.instance().state()
        self.assertEqual(restored["selected"], rid)
        self.assertTrue(restored["report"]["verified"])
        self.assertEqual(len(restored["history"]), 2)
        self.assertEqual(Lab(self.base).recent(), [])
        self.assertEqual(self.base.read_bytes(), original)

    def test_holdout_changes_do_not_affect_model_or_training(self):
        groups = studio._synthetic()
        cfg = config(epochs=1)
        a = studio._experiment(cfg, groups, lambda *_:None)
        changed = deepcopy(groups)
        changed["test"][0][0]["ticks"][0]["price"] += 1999
        b = studio._experiment(cfg, changed, lambda *_:None)
        self.assertEqual(a["models"], b["models"])
        self.assertEqual(a["report"]["model_id"], b["report"]["model_id"])
        self.assertNotEqual(a["report"]["input_id"], b["report"]["input_id"])
        self.assertNotEqual(a["report"]["replay_id"], b["report"]["replay_id"])
        frozen = dict(models=a["models"], input_id=a["report"]["input_id"], model_id=a["report"]["model_id"])
        with patch.object(studio.learning, "train", side_effect=AssertionError):
            verified = studio._experiment(cfg, groups, lambda *_:None, frozen)
            self.assertEqual(verified["report"]["replay_id"], a["report"]["replay_id"])
            with self.assertRaises(ValueError):
                studio._experiment(cfg, changed, lambda *_:None, frozen)

    def test_verified_history_uses_real_eligibility_and_strictly_later_original_print(self):
        self.seed()
        original = {p:p.read_bytes() for p in self.base.parent.glob("*.sqlite3")}
        obj = self.instance()
        result = self.screen(obj, **config(source="archive",run_ids=self.ids))
        self.assertEqual(result["report"]["periods"], dict(train=3, validation=3, test=3))
        self.assertEqual(result["report"]["days"]["test"], ["2026-12-18"])
        self.assertEqual(result["report"]["source"], "archive")
        archive = json.loads(obj.export(result["selected"]))
        receipt, = archive["logs"]["test-7-hold"][0]["fills"]
        self.assertEqual(receipt["reference"],90000+15*20+20)
        self.assertTrue(receipt["occurred"].startswith("2026-12-18T09:15:20"))
        self.assertEqual(receipt["slippage"], receipt["qty"] * 46)
        self.assertTrue(self.screen(obj, "verify", run_id=result["selected"])["report"]["verified"])
        for path, source in original.items():
            self.assertEqual(path.read_bytes(), source)
        with closing(sqlite3.connect(self.feed_path)) as conn, conn:
            conn.execute("UPDATE batches SET payload=? WHERE id=?", (b"bad", self.ids[-1]))
        obj.command(dict(action="verify", revision=obj.revision, run_id=result["selected"]))
        obj.thread.join(20)
        self.assertTrue(obj.state()["error"])
        self.assertFalse(obj.state()["report"]["verified"])

    def test_history_refuses_non_live_data_scrambled_days_and_missing_minute(self):
        capture(self, rid=self.ids[0])
        with self.assertRaises(ValueError):
            studio._frames(dataset(self.scope,self.ledger_id,self.ids[0]))
        for rid, day in zip(self.ids[1:], ["2026-12-17","2026-12-18"]):
            capture(self, rid=rid, events=dense(day), source="stream", official=True, reviewed=True)
        data = dataset(self.scope,self.ledger_id,self.ids[-1])
        f = studio._frames(data)
        with self.assertRaises(ValueError):
            studio._ordered([f, f, f])
        data["rows"][-1]["state"]["market"]["current_5m"]["minutes"][-2] = None
        with self.assertRaises(ValueError):
            studio._frames(data)

    def test_invalid_request_cannot_select_a_model_provider_or_order(self):
        s = self.instance()
        for options in (dict(action="buy"), dict(action="train",**config(epochs=True)),
                        dict(action="train",**config(slippage_bps=-1)),
                        dict(action="train",**config(model="new")),
                        dict(action="train",**config(run_ids=self.ids)),
                        dict(action="train",**config(source="archive",run_ids=self.ids[:2])),
                        dict(action="train",**config(source="archive",run_ids=self.ids*2)),
                        dict(action="train",**config(source="archive",run_ids=["/a","b","c"])),
                        dict(action="rollback",run_id=self.ids[0])):
            with self.assertRaises(ValueError):
                s.command(dict(options,revision=0))
        self.assertIsNone(s.state()["report"])
        self.assertFalse(s.path.exists())

    def test_stop_prevents_partial_model_and_stale_revisions(self):
        s = self.instance()
        started = s.command(dict(action="train",revision=0,**config(epochs=50)))
        self.assertTrue(started["busy"])
        with self.assertRaises(ValueError):
            s.command(dict(action="stop", revision=0))
        s.command(dict(action="stop",revision=started["revision"]))
        s.thread.join(15)
        self.assertFalse(s.state()["busy"])
        self.assertIsNone(s.state()["selected"])
        self.assertFalse(s.path.exists())

    def test_legacy_tables_preserved_named_profile_and_corrupt_checksum(self):
        scope = open_scope(self.base, owner="demo", account="training")
        with closing(sqlite3.connect(scope.db)) as conn:
            ledger, = conn.execute("SELECT account_id FROM account").fetchone()
        Lab(scope.db)._write("normal",failure="fixture")
        obj = self.instance(scope,ledger)
        rid = self.screen(obj,**config())["selected"]
        with closing(sqlite3.connect(obj.path)) as conn, conn:
            self.assertEqual(conn.execute("SELECT reason FROM failures").fetchall(), [("fixture",)])
            conn.execute("UPDATE studio_log SET checksum='broken'")
        self.assertFalse(self.instance(scope,ledger).state()["history"])
        self.assertTrue(self.instance(scope,ledger).state()["error"])
        self.assertEqual(obj.state()["selected"], rid)
