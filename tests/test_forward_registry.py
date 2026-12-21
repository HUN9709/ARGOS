"""Exercise the research boundary, holdout leases, restore and independent account results."""
from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from app import argos_backup as backup, argos_forward as f
from app.argos_engine import Session
from app.argos_registry import Registry, verify_result, Job
from app.argos_scope import open_scope
from app.argos_studio import Studio


CFG = dict(f.DEFAULT, days=24, train_days=6, validation_days=2, test_days=5, gap_days=1,
           holdout_days=4, epochs=1, window="expanding")


class Experiments(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory()))
        self.scope = open_scope(self.base / "forward.sqlite3")
        with closing(Session(self.scope.db)) as app:
            self.ledger = app.account["account_id"]
            self.original = app.account.copy()
        self.worker = self.open()

    def open(self, ledger=None):
        owner = Studio(self.scope, ledger or self.ledger)
        self.addCleanup(owner.close)
        worker = Registry(owner)
        self.addCleanup(worker.close)
        return worker

    def command(self, action, **args):
        w = self.worker
        result = w.command(dict(action=action,revision=w.state()["revision"],**args))
        self.assertFalse(result["order_enabled"])
        return result

    def register(self, **changes):
        return self.command("register",label="조건 고정",config=dict(CFG,**changes))["registration"]

    def finish(self):
        self.worker.thread.join(90)
        state = self.worker.state()
        self.assertFalse(state["busy"])
        return state

    def test_workload_and_unregistered_fields(self):
        for changes in (dict(days=15),dict(policy="live"),dict(epochs=True),dict(seed=1.0),
                        dict(days=756,test_days=2),dict(latency_ms=60001),dict(impact_bps=-1),
                        dict(max_trials=1000),dict(token="none"),dict(window="auto"),dict(holdout_days=0),
                        dict(days=1260,train_days=660,test_days=120,epochs=20)):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.register(**changes)
        self.assertEqual(self.worker.state()["revision"],0)
        self.assertFalse(self.worker.owner.path.exists())
        for op in ("walk","final","cancel","select","buy","promote","train"):
            with self.assertRaises(ValueError):
                self.command(op)

    def test_stale_revision_registration_identity_and_profile_binding(self):
        alternate = self.open()
        alternate.state()
        original = self.register()
        original["config"]["epochs"] = 9
        self.assertEqual(self.worker.state()["registration"]["config"],CFG)
        with self.assertRaises(ValueError):
            alternate.command(dict(action="register",revision=0,label="다른 창",config=CFG))
        self.assertEqual(alternate.state()["revision"],1)
        with self.assertRaises(ValueError):
            self.open("another-profile").state()
        self.register(epochs=2)
        with self.assertRaises(ValueError):
            self.command("walk",registration_id=original["id"])
        with self.assertRaises(ValueError):
            self.command("walk",registration_id=self.worker.current,qty=1)
        with self.assertRaises(ValueError):
            self.command("final",registration_id=self.worker.current)
        with self.assertRaises(ValueError):
            self.worker.export("f"*32)

    def test_wrong_chain_and_no_write_after_close(self):
        self.register()
        with closing(sqlite3.connect(self.worker.owner.path)) as db, db:
            db.execute("UPDATE forward_log SET info='{}'")
        with self.assertRaises(ValueError):
            self.open().state()
        self.worker.close()
        with self.assertRaises(ValueError):
            self.worker.state()

    def test_same_prefix_has_one_attempt_budget_after_restart(self):
        for trial in range(f.MAX_TRIALS):
            record=self.register(days=24+trial,holdout_days=4+trial)
            with patch.object(Job,"run",side_effect=ValueError()):
                self.command("walk", registration_id=record["id"])
                state=self.finish()
                self.assertEqual(state["history"][0]["status"],"failed")
                self.assertIsNone(state["report"])
                self.assertIsNone(state["benchmark"])
        self.worker=self.open()
        for change in (dict(days=29,holdout_days=9),dict(epochs=2),dict(window="rolling")):
            with self.assertRaises(ValueError):
                self.register(**change)
        self.register(seed=77)

    def test_cancel_and_interrupted_durable_attempts(self):
        def block(job,*args):
            job.cancelled.wait(10)
            raise ValueError
        record=self.register()
        with patch.object(Job,"run",block):
            start=self.command("walk",registration_id=record["id"])
            self.assertTrue(start["busy"])
            self.assertEqual(start["history"][0]["status"],"running")
            with self.assertRaises(ValueError):
                self.register()
            self.assertEqual(self.open().state()["history"][0]["status"],"interrupted")
            self.command("cancel")
            self.assertEqual(self.finish()["history"][0]["status"],"cancelled")
        self.assertIsNone(self.open().state()["report"])

    def test_malformed_job_is_not_published(self):
        item=self.register()
        with patch.object(Job,"run",return_value=dict(order_enabled=True)):
            self.command("walk",registration_id=item["id"])
            state=self.finish()
        self.assertTrue(state["error"])
        self.assertIsNone(self.open().state()["report"])

    def test_walk_final_restart_archive_and_backup(self):
        from app.argos_benchmark import compare

        self.assertIsNone(self.worker.state()["benchmark"])
        item=self.register()
        self.assertIsNone(self.worker.state()["benchmark"])
        self.command("walk",registration_id=item["id"])
        state=self.finish()
        self.assertFalse(state["error"], state["error"])
        self.assertEqual(state["next_action"],"final")
        source=state["source"]
        original=self.worker.export(source)
        report=original["report"]
        walk_table=compare(report,item)
        self.assertEqual(state["benchmark"],walk_table)
        self.assertEqual(walk_table["source"],"synthetic")
        self.assertIsNone(walk_table["data_id"])
        self.assertEqual(walk_table["days"],10)
        self.assertEqual(report["days"],10)
        self.assertEqual([r["fills"] for r in report["reference"]],[2,0,0])
        self.assertEqual(len(report["rows"]),15)
        for p in original["evidence"]:
            self.assertEqual(len(p["accounts"]),15)
            self.assertEqual(len(p["comparisons"]),3)
            self.assertLess(p["validation_dates"][-1],p["test_dates"][0])
            for r in p["comparisons"]:
                self.assertLessEqual(r["quantities"]["risk_qty"],r["quantities"]["qty"])
        self.assertEqual(original["evidence"][1]["split"]["train"],[0,11])
        self.assertEqual(original["selection"]["frozen"]["split"]["test"],[20,24])
        self.worker=self.open()
        self.assertEqual(self.worker.state()["report"],report)
        self.assertEqual(self.worker.state()["benchmark"],walk_table)
        with self.assertRaises(ValueError):
            self.command("final",registration_id=item["id"],source=source,selection_id="0"*64)
        args=dict(registration_id=item["id"],source=source,selection_id=report["selection_id"])
        self.command("final",**args)
        result=self.finish()
        self.assertEqual(result["error"],"")
        final=self.worker.export(result["selected"])
        self.assertEqual(final["selection"],original["selection"])
        self.assertEqual(final["report"]["days"],4)
        final_table=compare(final["report"],item)
        self.assertEqual(result["benchmark"],final_table)
        self.assertEqual(final_table["days"],4)
        self.assertLess(walk_table["end"],final_table["start"])
        self.assertNotIn("reference",final["report"])
        self.assertEqual(self.command("select",run_id=source)["report"],report)
        self.assertEqual(self.worker.state()["benchmark"],walk_table)
        self.assertEqual(self.worker.export(source),original)
        self.assertEqual(self.worker.state()["selected"],source)
        self.assertEqual(self.worker.state()["benchmark"],walk_table)
        self.worker=self.open()
        self.assertEqual(self.worker.state()["report"],final["report"])
        self.assertEqual(self.worker.state()["benchmark"],final_table)
        with self.assertRaises(ValueError):
            self.command("final",**args)
        with self.assertRaises(ValueError):
            self.register(epochs=2)
        self.register(seed=65)
        self.assertIsNone(self.worker.state()["benchmark"])
        self.assertEqual(self.open().export(source),original)
        # Selecting an older run must use the registration bound to that run.
        selected=self.command("select",run_id=source)
        self.assertNotEqual(selected["registration"]["id"],item["id"])
        self.assertEqual(selected["report"],report)
        self.assertEqual(selected["benchmark"],walk_table)
        with closing(Session(self.scope.db)) as app:
            self.assertEqual(app.account, self.original)
        self.assertEqual(backup.automatic(self.scope)["status"],"saved")
        name=backup.catalog(self.scope)[0]["id"]
        backup.verify(self.scope,name)
        stage=self.base/"restore"
        backup.recover(self.scope,name,stage)
        backup.verify_stage(self.scope,name,stage)
        altered=original["evidence"][0]["accounts"][0]
        altered["days"].pop()
        with self.assertRaises(ValueError):
            verify_result(original,item,"walk",source)
        with closing(sqlite3.connect(self.worker.owner.path)) as db, db:
            db.execute("UPDATE forward_log SET evidence=x'00' WHERE evidence IS NOT NULL")
        with self.assertRaises(ValueError):
            self.open().export(source)

    def test_final_consumed_even_if_publication_interrupted(self):
        record=self.register()
        self.command("walk",registration_id=record["id"])
        state=self.finish()
        args=dict(registration_id=record["id"],source=state["source"],selection_id=state["report"]["selection_id"])
        append=self.worker._append
        def simulate_disk_failure(event,blob=None):
            if event["kind"]=="complete":
                raise OSError
            append(event,blob)
        with patch.object(self.worker,"_append",side_effect=simulate_disk_failure):
            self.command("final",**args)
            self.assertTrue(self.finish()["error"])
        self.worker=self.open()
        self.assertEqual(self.worker.state()["history"][0]["status"],"interrupted")
        self.assertEqual(self.worker.state()["report"],state["report"])
        self.assertEqual(self.worker.state()["benchmark"],state["benchmark"])
        with self.assertRaises(ValueError):
            self.command("final",**args)
        with self.assertRaises(ValueError):
            self.register(days=25,holdout_days=4)


class ForwardBoundary(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cfg=dict(f.DEFAULT,fee_bps=0,slippage_bps=0,tax_bps=0,tolerance_bps=1000)
        cls.record=dict(config=cfg,plan=f.plan(cfg))
        cls.walk=f.experiment(dict(phase="walk",run_id="b"*32,registration=cls.record),lambda *_:None)

    def test_active_and_ineligible_risk_pairs_are_kept_separate(self):
        report=self.walk["report"]
        self.assertEqual([r["fills"] for r in report["rows"] if r["strategy"]=="trade_q"],[89,37,37])
        self.assertEqual((report["matched"],report["comparisons"]),(4,6))
        for p in self.walk["evidence"]:
            for r in p["comparisons"]:
                if r["comparable"]:
                    self.assertTrue(r["matched"])
                    self.assertLessEqual(r["exposure_gap_bps"],1000)
                    self.assertGreater(r["proposal_count"],0)
        self.assertEqual(report["days"],30)
        self.assertEqual(report["metrics"]["zero_trade_seeds"],[])
        self.assertIsNotNone(report["metrics"]["ci95_bps"])

    def test_same_eligible_state_explains_seed_difference(self):
        sample=[r["example"] for r in self.walk["report"]["reference"]]
        self.assertEqual(len({s["key"] for s in sample}),1)
        self.assertEqual([s["action"] for s in sample],["enter","keep","keep"])
        for row in sample:
            self.assertEqual(row["action"],max(row["allowed"],key=row["q_micro_bps"].get))

    def test_final_never_trains_or_calibrates(self):
        args=dict(phase="final",run_id="f"*32,registration=self.record,
                  selection=self.walk["selection"],selection_id=self.walk["report"]["selection_id"])
        with patch.object(f,"_fit",side_effect=AssertionError), \
                patch("app.argos_diagnostics46.calibrate",side_effect=AssertionError), \
                patch.object(f.learning,"train",side_effect=AssertionError):
            final=f.experiment(args,lambda *_:None)
        self.assertEqual(final["report"]["days"],20)
        self.assertTrue(self.walk["evidence"][-1]["test_dates"][1] < final["evidence"][0]["test_dates"][0])
        with self.assertRaises(ValueError):
            f.experiment(dict(args,selection_id="0"*64),lambda *_:None)
