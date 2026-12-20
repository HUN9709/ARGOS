"""Preregistration, cancellation, isolation, evidence replay and restart on temporary profiles."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from app import argos_backup as backup
from app.argos_engine import Session
from app.argos_scope import open_scope
from app.argos_studio import Studio
from app.argos_study46 import Study, Job, _validate
from tools.verify_study46 import verify


CFG = dict(policy="liquidate", capacity=4, latency_ms=0, impact_bps=0,
           min_trades=1, min_days=20, min_edge_bps=0)


class SyntheticStudy(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory()))
        self.scope = open_scope(self.base / "study.sqlite3")
        with closing(Session(self.scope.db)) as account:
            self.identity = account.account["account_id"]
        self.obj = self.open()

    def open(self, identity=None):
        owner = Studio(self.scope, identity or self.identity)
        self.addCleanup(owner.close)
        obj = Study(owner)
        self.addCleanup(obj.close)
        return obj

    def register(self, **kwargs):
        state = self.obj.command(dict(action="register", config=dict(CFG, **kwargs),
                                      revision=self.obj.state()["revision"]))
        return state["registration"]

    def start(self, registration):
        state = self.obj.command(dict(action="run", registration_id=registration["id"],
                                      revision=self.obj.state()["revision"]))
        self.assertTrue(state["busy"])
        self.assertFalse(state["order_enabled"])
        return state["revision"]

    def done(self):
        self.obj.thread.join(90)
        state = self.obj.state()
        self.assertFalse(state["busy"])
        return state

    def test_no_storage_on_read_and_no_arbitrary_inputs(self):
        self.assertIsNone(self.obj.state()["registration"])
        for field, value in (("capacity", 0), ("policy", "live"), ("min_days", True),
                             ("latency_ms", 60001), ("min_trades", 0), ("min_edge_bps", -1),
                             ("impact_bps", 101), ("source", "live"), ("qty", 2)):
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.register(**{field:value})
        _validate(dict(CFG, min_days=1, capacity=6, latency_ms=60000, impact_bps=100, policy="carry"))
        self.assertFalse(self.obj.owner.path.exists())

    def test_frozen_config_and_optimistic_revision_after_restart(self):
        second = self.open()
        second.state()
        item = self.register()
        item["config"]["policy"] = "carry"
        self.assertEqual(self.obj.state()["registration"]["config"], CFG)
        with self.assertRaises(ValueError):
            second.command(dict(action="register", config=CFG, revision=0))
        self.assertEqual(second.state(), self.obj.state())
        item2 = self.register(capacity=1)
        self.assertNotEqual(item["id"], item2["id"])
        with self.assertRaises(ValueError):
            self.start(item)
        with self.assertRaises(ValueError):
            self.obj.command(dict(action="run", revision=2, registration_id=item2["id"], config=CFG))
        with self.assertRaises(ValueError):
            self.open("unrelated").state()
        self.assertEqual(self.open().state()["registration"], item2)

    def test_cancel_before_publication_no_partial_and_late_replay(self):
        def wait(job, *args):
            job.cancelled.wait(10)
            raise ValueError
        item = self.register()
        with patch.object(Job, "run", wait):
            revision = self.start(item)
            with self.assertRaises(ValueError):
                self.register()
            with self.assertRaises(ValueError):
                self.obj.command(dict(action="cancel", revision=revision-1))
            self.obj.command(dict(action="cancel", revision=revision))
            state = self.done()
        self.assertFalse(state["error"])
        self.assertIsNone(self.open().state()["report"])
        self.assertGreater(state["revision"], revision)

    def test_bad_child_output_is_not_saved(self):
        item = self.register()
        with patch.object(Job, "run", return_value=dict(order_enabled=True)):
            self.start(item)
            state = self.done()
        self.assertTrue(state["error"])
        self.assertIsNone(self.open().state()["report"])

    def test_tamper_detected_on_reload(self):
        self.register()
        with closing(sqlite3.connect(self.obj.owner.path)) as db, db:
            db.execute("UPDATE study46_log SET checksum='wrong'")
        with self.assertRaises(ValueError):
            self.open().state()

    def test_stressed_carry_replayed_and_tampered_account_rejected(self):
        self.start(self.register(policy="carry", capacity=1, latency_ms=3000, impact_bps=2))
        report = self.done()["report"]
        self.assertIsNone(report["metrics"]["interaction_bps"])
        self.assertGreater(report["cohort"]["missing"], 0)
        self.assertTrue(any(r["gap"] and r["open_qty"] for r in report["ledger"]))
        data = self.obj.export(report["run_id"])
        path = self.base / "evidence.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        self.assertEqual(verify(path), report)
        data["ledgers"]["1"]["rows"][0]["profit"] += 1
        path.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaises(ValueError):
            verify(path)

    def test_duplicate_keys_and_unsafe_json_rejected_before_computation(self):
        path = self.base / "invalid.json"
        path.write_text('{"registration":0,"registration":1}', encoding="utf-8")
        with self.assertRaises(ValueError):
            verify(path)

    def test_real_worker_reconciles_all_costs_history_and_backup(self):
        item = self.register()
        self.start(item)
        state = self.done()
        self.assertEqual(state["error"], "")
        report = state["report"]
        self.assertEqual(report["decision"], "판정 불가")
        self.assertEqual(report["metrics"]["days"], 2)
        self.assertEqual(report["metrics"]["zero_trade_seeds"], [19, 43])
        self.assertEqual(report["cohort"], dict(observations=144, selected=163, controls=413, missing=0))
        self.assertEqual((len(report["ledger"]), len(report["comparison"])), (12, 72))
        for row in report["ledger"]:
            pair = [r for r in report["comparison"] if r["strategy"] == row["strategy"]
                    and r["seed"] == row["seed"] and r["cost_multiplier"] == 1]
            self.assertEqual({r["mode"] for r in pair}, {"fixed", "retrained"})
            self.assertEqual({r["profit"] for r in pair}, {row["pnl"]})
        rid = report["run_id"]
        archive = self.open().export(rid)
        self.assertEqual(archive["registration"], item)
        self.assertEqual(archive["report"], report)
        self.assertEqual(len(archive["contrast"]["rows"]), 24)
        self.assertFalse(self.obj.owner.state()["report"])
        self.register(policy="carry")
        self.assertIsNone(self.obj.state()["report"])
        self.assertEqual(self.open().export(rid), archive)
        with self.assertRaises(ValueError):
            self.obj.export("b"*32)
        self.assertEqual(backup.automatic(self.scope)["status"], "saved")
        name = backup.catalog(self.scope)[0]["id"]
        backup.verify(self.scope, name)
        out = self.base / "recovery"
        backup.recover(self.scope, name, out)
        backup.verify_stage(self.scope, name, out)
