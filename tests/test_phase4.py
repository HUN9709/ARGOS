"""Integration and reproducibility of the offline shared Q policy lab."""
from contextlib import closing
from copy import deepcopy
from http.client import HTTPConnection
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from argos_app import LocalApp
from argos_compare import DEFAULT, sample_records
from app.argos_experiment import (INITIAL, SEEDS, STRATEGIES, data, evaluate, experiment,
                              learning, prepare, providers)
from argos_lab import Lab, _digest, _recorded, _serialize, verify
from argos_research import capture


ROOT = Path(__file__).resolve().parents[1]


def trending_day():
    """Mechanical execution control. Never used for model selection."""
    tape = data.generate()
    code = "005930"
    tape["universe"] = {code:"테스트"}
    for day in tape["sessions"]:
        for minutes in (1,5):
            name = f"bars{minutes}"
            bars = day[name][code]
            day[name] = {code:bars}
            for j, row in enumerate(bars):
                start = 80000+100*j*minutes
                end = start+100*minutes
                row.update(open=start,low=start,high=end,close=end,volume=(100+j*minutes)*minutes+minutes*(minutes-1)//2)
        day["ticks"] = [tick for tick in day["ticks"] if tick["symbol"] == code]
        for j,tick in enumerate(day["ticks"]):
            tick.update(price=81500+j*500)
    return tape


class Experiments(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with patch.object(providers, "fetch_once", side_effect=AssertionError):
            cls.normal = experiment()
            cls.gap = experiment("gap")

    def test_matrix_uses_frozen_models_and_independent_ledgers(self):
        report = self.normal["summary"]
        self.assertEqual(report["model_digest"], _digest(self.normal["checkpoints"]))
        self.assertEqual(report["gaps"], 0)
        self.assertEqual(len(report["runs"]), 36)
        for t in report["training"]:
            self.assertEqual(t["transitions"], 72*12*6)
            self.assertGreater(t["fills"], 0)
            self.assertGreater(t["risk_fills"], 0)
        for run in report["runs"]:
            code, seed, split = run["strategy"], run["seed"], run["period"]
            steps = self.normal["logs"][f"{split}-{seed}-{code}"]
            self.assertEqual(len(steps), 24 if split == "validation" else 48)
            self.assertEqual(run["metrics"]["profit"], sum(step["reward"] for step in steps))
            self.assertEqual(run["metrics"]["attempts"], len(steps)*6)
            self.assertEqual(run["metrics"]["failures"], 0)
            self.assertEqual(run["metrics"]["ai_cost"], 0)
            self.assertEqual(len(run["trace"]), len(steps))
            for i, step in enumerate(steps):
                if i % 24 == 0:
                    self.assertEqual(step["before"]["cash"], INITIAL)
                if i % 24 == 23:
                    self.assertTrue(step["terminal"])
                    self.assertIsNone(step["next_id"])
                else:
                    self.assertEqual(step["next_id"], steps[i+1]["id"])
                    self.assertEqual(step["after"], steps[i+1]["before"])
                self.assertEqual(len(step["rows"]), 6)
                for row in step["rows"]:
                    if row["status"] == "filled":
                        self.assertLess(step["at"], row["filled_at"])
                        self.assertLess(row["observed_at"], step["next_at"])
                        self.assertLessEqual(row["qty"], 10)
                        self.assertLessEqual(row["approved_bps"], 1000)
                        if row["side"] == "buy":
                            self.assertTrue(row["candidate"])

    def test_baselines_and_zero_exposure_cannot_promote(self):
        expected = {"A":(83221,10),"B":(-22422,13),"H":(244753,12),
                    "C":(0,0),"D":(0,0),"E":(0,0)}
        summary = self.normal["summary"]
        for run in summary["runs"]:
            if run["period"] == "test":
                m = run["metrics"]
                self.assertEqual((m["profit"],m["count"]),expected[run["strategy"]])
        self.assertFalse(summary["gate"]["promoted"])
        self.assertFalse(summary["gate"]["passed"])
        self.assertTrue(any("최소 체결" in r for r in summary["gate"]["reasons"]))

    def test_gaps_break_transitions_and_block_held_symbol(self):
        self.assertEqual(self.gap["summary"]["gaps"], 9)
        for t in self.gap["summary"]["training"]:
            self.assertEqual((t["skipped"],t["transitions"],t["risk_transitions"]), (4,4896,4896))
        for seed in SEEDS:
            for key in STRATEGIES:
                day = self.gap["logs"][f"test-{seed}-{key}"]
                self.assertEqual([i for i,s in enumerate(day) if s["end"] == "gap"], [6,7,8,9])
                for step in day[6:10]:
                    self.assertTrue(step["terminal"])
                    self.assertIsNone(step["reward"])
                    self.assertIsNone(step["next_id"])
                self.assertFalse(day[10]["missing"])
                if key == "H":
                    self.assertTrue(all(s["blocked"] for s in day[7:10]))
                    self.assertFalse(day[10]["blocked"])

    def test_out_of_time_data_cannot_change_checkpoints(self):
        tape = deepcopy(self.normal["dataset"])
        tape["sessions"][-1]["ticks"][0]["price"] += 100
        other = prepare(tape)[0]
        model = learning.train(other["train"],7)
        self.assertEqual(model,self.normal["checkpoints"]["7"])
        tape["sessions"][-1]["split"] = "train"
        with self.assertRaises(ValueError):
            prepare(tape)
        tape["sessions"][-1]["split"] = "test"
        tape["sessions"][0]["times"].pop(4)
        with self.assertRaises(ValueError):
            prepare(tape)

    def test_true_learning_can_reach_the_execution_ledger(self):
        days = prepare(trending_day())[0]
        models = learning.train(days["train"], 7)
        for key in ("C","E"):
            run, logs = evaluate(days["test"], key, 7, "test", models)
            self.assertEqual(run["metrics"]["count"],2)
            first = logs[0]["rows"][0]
            self.assertEqual((first["price"],first["qty"],first["fee"]),(81500,10,815))
            self.assertEqual(first["approved_bps"],815)

    def test_bad_policy_output_does_not_bypass_risk(self):
        days = prepare(trending_day())[0]
        models = learning.train(days["train"], 7)
        for key, method in (("C","propose"), ("E","reduce_risk")):
            bad = dict(intent="target",target_bps=2000,reason="invalid")
            with patch.object(learning,method,return_value=bad):
                run, _ = evaluate(days["test"],key,7,"test",models)
                self.assertEqual(run["metrics"]["count"],0)
                self.assertEqual(run["metrics"]["failures"],48)

    def test_export_and_retraining_detect_changes(self):
        report = json.loads(_serialize(self.normal))
        self.assertEqual(verify(report), report["summary"]["run_id"])
        report["summary"]["gate"]["passed"] = True
        with self.assertRaises(ValueError):
            verify(report)
        report.pop("checksum")
        report["checksum"] = _digest(report)
        with self.assertRaises(ValueError):
            verify(report)
        report = deepcopy(self.normal)
        report["logs"]["test-7-A"][0]["reward"] += 1
        report.pop("checksum")
        report["checksum"] = _digest(report)
        with self.assertRaises(ValueError):
            verify(report)

    def test_recorded_answers_are_unavailable_before_receipt(self):
        records = sample_records()[:3]
        for row in records:
            for k in ("occurred","collected","available"):
                row[k] = "2026-12-11" + row[k][10:]
        response = json.dumps(dict(eligible=True,score=.75,reason="test"))
        with patch.object(providers,"fetch_once",return_value=(response,None)):
            sample = capture(records,"plant","openai",send=True,
                             clock=lambda:"2026-12-11T10:00:01+09:00")
        with patch.object(providers,"fetch_once",side_effect=AssertionError):
            result = experiment("custom", dataset=trending_day(), recorded=_recorded([sample],DEFAULT))
            self.assertFalse(result["logs"]["test-7-B"][0]["candidates"])
            self.assertEqual(result["logs"]["test-7-B"][1]["candidates"],["005930"])
            for run in result["summary"]["runs"]:
                if run["strategy"] in ("B","D"):
                    self.assertIsNone(run["metrics"]["ai_cost"])
            self.assertTrue(verify(result))

    def test_cli_market_export_and_retraining(self):
        def run(*args):
            return subprocess.run([sys.executable,"-B",str(ROOT/"argos_lab.py"),*args],
                                  capture_output=True,timeout=25).returncode
        with tempfile.TemporaryDirectory() as folder:
            market = Path(folder)/"data.json"
            market.write_text(_serialize(trending_day()),encoding="utf-8")
            out = Path(folder)/"lab.json"
            self.assertEqual(run("--market",market,"--output",out),0)
            self.assertEqual(run("--verify",out),0)
            self.assertNotEqual(run("--market",market,"--output",out),0)
            self.assertNotEqual(run("--verify",out,"--output",market),0)

    def test_storage_tamper_and_job_failure(self):
        with tempfile.TemporaryDirectory() as folder:
            db = Path(folder)/"paper.sqlite3"
            lab = Lab(db)
            with patch("argos_lab.experiment",return_value=self.normal):
                lab.start("normal")
                lab.close()
            run_id = lab.status()["report"]["run_id"]
            self.assertEqual(Lab(db).export(run_id),lab.export(run_id))
            with patch("argos_lab.experiment",side_effect=ValueError("sensitive input")):
                lab.start("gap")
                lab.close()
            self.assertEqual(lab.status()["status"],"failed")
            self.assertNotIn("sensitive",lab.status()["error"])
            self.assertEqual(Lab(db).status()["report"]["run_id"],run_id)
            with closing(sqlite3.connect(lab.path)) as con, con:
                self.assertEqual(con.execute("SELECT count(*) FROM failures").fetchone()[0],1)
                con.execute("UPDATE runs SET summary='{}'")
            self.assertEqual(Lab(db).status()["status"],"failed")
            self.assertFalse(db.exists())

    def test_authenticated_api_duplicate_job_and_paper_isolation(self):
        ready, release = threading.Event(), threading.Event()
        def serve():
            with LocalApp(0) as server:
                self.server = server
                ready.set()
                server.run(False)
        thread = threading.Thread(target=serve)
        thread.start()
        self.assertTrue(ready.wait(5))
        server = self.server
        def call(body=None, status=200, token=server.token, origin=server.url, path="/lab"):
            headers = {"X-Argos-Session":token,"Origin":origin,"Content-Type":"application/json"}
            with closing(HTTPConnection(server.host,timeout=10)) as conn:
                conn.request("GET" if body is None else "POST",path,body,headers)
                response = conn.getresponse()
                self.assertEqual(response.status,status)
                return json.loads(response.read())
        def job(scenario,progress):
            progress(10,scenario)
            release.wait(5)
            return self.normal
        try:
            before = call(path="/state")
            call(status=403,token="")
            call("{}",403,origin="null")
            call('{"scenario":"normal","scenario":"gap"}',400)
            call('{"scenario":"custom"}',400)
            call('{"scenario":"normal","live":true}',400)
            for timing in (None, False, {"wait_ms":-1}, {"compute_ms":True},
                           {"cutoff_seq":-1}, {"wait_ms":300000}, {"unknown":0}):
                call(json.dumps(dict(scenario="delay", timing=timing)),400)
            call(path="/lab?run_id=../",status=400)
            call(path="/lab?run_id="+"a"*32,status=404)
            call(path="/lab?run_id="+"a"*32,status=403,token="")
            call(path="/lab/export?run_id=../",status=400)
            self.assertEqual(call()["status"],"idle")
            with patch("argos_lab.experiment",side_effect=job):
                self.assertEqual(call('{"scenario":"normal"}',202)["status"],"running")
                self.assertEqual(call('{"scenario":"gap"}',409)["status"],"running")
                self.assertEqual(call(path="/state"),before)
                release.set()
                server.lab.close()
            self.assertEqual(call()["status"],"done")
            url = "/lab/export?run_id="+self.normal["summary"]["run_id"]
            call(token="",path=url,status=403)
            self.assertEqual(call(path=url)["checksum"], self.normal["checksum"])
            self.assertEqual(call(path="/state"),before)
        finally:
            release.set()
            server.enqueue("exit")
            thread.join(5)
        self.assertFalse(thread.is_alive())
