"""Integrated source, selection, recipe and simulated trading acceptance checks."""
from contextlib import closing
from http.client import HTTPConnection
from importlib import import_module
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
from argos_compare import (Comparisons, DEFAULT, SECOND, SCENARIOS, compare, providers,
                           sample_records, verify_report)
from argos_research import capture, historical
from app.argos_samples import sample


ROOT = Path(__file__).resolve().parents[1]
A, B = "005930", "000660"


def picked(report, symbol=A, step=0):
    return next(r for r in report["frames"][step]["rows"] if r["symbol"] == symbol)


def change(version=1, action="apply", **kwargs):
    return {**DEFAULT, "provider":"anthropic", "action":action, "version":version,
            "scenario":"normal", **kwargs}


class Decisions(unittest.TestCase):
    def test_same_story_at_same_instant_and_late_evidence(self):
        report = compare(DEFAULT, 1)
        f = report["frames"][0]
        self.assertEqual(f["at"][11:16], "10:00")
        self.assertEqual(f["duplicates"], 2)
        self.assertEqual({e["kind"] for e in f["events"][0]["evidence"]},
                         {"disclosure","news","sns"})
        row = picked(report)
        self.assertEqual(row["primary"]["event_id"], row["shadow"]["event_id"])
        self.assertEqual(row["primary"]["as_of"], row["shadow"]["as_of"])
        self.assertIsNone(picked(report, "035420")["primary"])
        self.assertEqual(picked(report, "035420", 1)["primary"]["collected_at"][11:16], "10:01")
        self.assertFalse(picked(report, A, 2)["primary"]["current"])
        self.assertEqual(picked(report, A, 2)["side"], "sell")

    def test_weighted_entry_preserves_the_trading_decision_and_limits(self):
        for weight, expected, qty in ((0,.60,10), (20,.32,10), (30,.18,0), (100,-.80,0)):
            report = compare(dict(DEFAULT, mode="weighted", weight=weight), 2)
            r = picked(report)
            self.assertEqual(r["proposal"]["target_bps"], 1000)
            self.assertEqual((r["review"]["score"], r["qty"]), (expected, qty))
            self.assertEqual(r["review"]["passed"], bool(qty))
            self.assertLessEqual(r["qty"], r["approved_qty"])
            if qty:
                self.assertEqual((r["planned_qty"], r["approved_qty"], r["price"]), (11,10,90100))
                self.assertEqual(picked(report, A, 1)["proposal"]["intent"], "keep")
                self.assertIsNone(picked(report, A, 1)["order_id"])

    def test_shadow_can_add_to_watchlist_but_cannot_generate_orders(self):
        report = compare(dict(DEFAULT, provider="anthropic"), 1)
        f = report["frames"][0]
        self.assertIn(B, f["shadow_candidates"])
        self.assertNotIn(B, f["candidates"])
        self.assertIn(B, f["active"])
        self.assertIsNone(picked(report, B)["order_id"])
        self.assertEqual(report["baseline"]["profit"], -93114)
        self.assertEqual(report["final"]["profit"], -27507)

    def test_no_fallback_no_order_when_primary_fails(self):
        for fault in ("timeout", "expired", "invalid", "mismatch"):
            with patch.object(providers,"fetch_once",side_effect=AssertionError):
                r = picked(compare(dict(DEFAULT,mode="weighted",weight=20),1,fault))
            self.assertEqual(r["shadow"]["status"], "ok")
            self.assertFalse(r["review"]["passed"])
            self.assertIsNone(r["order_id"])
            self.assertEqual(r["qty"], 0)
            if fault == "expired":
                self.assertFalse(r["primary"]["current"])
            if fault == "mismatch":
                self.assertNotEqual(r["trade"]["calibration_id"], r["primary"]["calibration_id"])

    def test_matrix_of_policies_and_failures(self):
        ids = set()
        for provider in SECOND:
            for mode in ("sequential", "weighted"):
                for scenario in SCENARIOS:
                    for weight in (0,20,30,100):
                        config = dict(provider=provider,mode=mode,weight=weight)
                        result = compare(config, 7, scenario)
                        ids.add(result["run_id"])
                        self.assertEqual(result["external_calls"], 0)
                        for frame in result["frames"]:
                            self.assertEqual(len(frame["rows"]), 6)
                            for row in frame["rows"]:
                                if row["status"] != "filled":
                                    self.assertTrue(row["detail"])
                                    continue
                                self.assertTrue(row["review"]["passed"])
                                self.assertGreater(row["filled_at"], frame["at"])
                                self.assertLessEqual(row["qty"],10)
                                if row["side"] == "buy":
                                    self.assertTrue(row["primary"]["current"])
                                    self.assertIn(row["symbol"], frame["candidates"])
                                    self.assertEqual(row["proposal"]["intent"], "target")
        self.assertEqual(len(ids), 80)


class RecipeHistory(unittest.TestCase):
    def test_preview_apply_stale_client_restart_and_rollback(self):
        with tempfile.TemporaryDirectory() as folder:
            db = Path(folder)/"paper.sqlite3"
            with closing(Comparisons(db)) as app:
                original = app.request()
                preview = app.request(change(action="preview"))
                self.assertEqual(app.request(), original)
                applied = app.request(change())
                preview_id = preview["report"]["execution_id"]
                self.assertNotEqual(preview_id, applied["report"]["execution_id"])
                self.assertEqual(preview["report"], dict(applied["report"], execution_id=preview_id))
                with self.assertRaises(ValueError):
                    app.request(change(action="rollback"))
            with closing(Comparisons(db)) as app:
                self.assertEqual(app.request(), applied)
                restored = app.request(change(2,"rollback"))
                self.assertEqual(restored["version"], 3)
                self.assertEqual(restored["history"][:2], applied["history"])
                self.assertEqual(restored["active"], DEFAULT)
                self.assertEqual(restored["report"]["final"], original["report"]["final"])
                self.assertEqual(picked(restored["report"])["primary"]["recipe_version"], 3)
            self.assertFalse(db.exists())

    def test_no_partial_recipe_changes_or_unknown_adapter(self):
        with closing(Comparisons(":memory:")) as app:
            original = app.request()
            for body in (change(scenario="timeout"),change(weight=True),change(weight=101),
                         change(mode="force"),change(provider="external"),change(action="trade"),
                         change(version=True),change(model="bad"),change(action="rollback")):
                with self.assertRaises(ValueError):
                    app.request(body)
            self.assertEqual(app.request(), original)

    def test_corrupt_previous_report_cannot_be_restored(self):
        with closing(Comparisons(":memory:")) as app:
            applied = app.request(change())
            with app.db:
                app.db.execute("UPDATE revisions SET report='{}' WHERE version=1")
            with self.assertRaises(sqlite3.DatabaseError):
                app.request(change(2,"rollback"))
            self.assertEqual(app.request(), applied)
            with app.db:
                app.db.execute("UPDATE revisions SET entry='{}' WHERE version=2")
            with self.assertRaises(sqlite3.DatabaseError):
                app.request()

    def test_http_auth_and_paper_isolation(self):
        ready = threading.Event()
        def serve():
            with LocalApp(0) as server:
                self.server = server
                ready.set()
                server.run(False)
        worker = threading.Thread(target=serve)
        worker.start()
        self.assertTrue(ready.wait(5))
        server = self.server
        def call(body=None, code=200, token=server.token, origin=server.url, path="/compare"):
            headers = {"X-Argos-Session":token,"Origin":origin,"Content-Type":"application/json"}
            with closing(HTTPConnection(server.host,timeout=5)) as conn:
                conn.request("GET" if body is None else "POST", path, body, headers)
                response = conn.getresponse()
                self.assertEqual(response.status, code)
                return json.loads(response.read())
        try:
            call(code=403,token="")
            call("{}",403,origin="null")
            call('{"version":1,"version":1}',400)
            call(json.dumps(change(send=True)),409)
            before = call(path="/state")
            self.assertEqual(call()["version"],1)
            self.assertEqual(call(json.dumps(change()))["version"],2)
            call(json.dumps(change()),409)
            self.assertEqual(call(path="/state"), before)
        finally:
            server.enqueue("exit")
            worker.join(timeout=5)
        self.assertFalse(worker.is_alive())


class Research(unittest.TestCase):
    def test_files_to_candidate_to_replay_with_two_recorded_answers(self):
        feeds = import_module("modules.argos-data.feed_import")
        directory = ROOT/"modules"/"argos-data"/"examples"
        records = []
        for kind, fmt, instant in (("disclosure","json","09:59:15"),
                                   ("news","rss","09:59:30"),("sns","atom","10:05:00")):
            records += feeds.parse((directory/f"{kind}.{fmt}").read_bytes(),fmt,source=kind,
                                   kind=kind,symbol=A,captured="2026-12-17T"+instant+"+09:00")
        self.assertEqual(len({r["event_id"] for r in records}),1)
        observations = []
        for provider in SECOND:
            payload = json.dumps(dict(eligible=True,score=.55,reason="테스트"))
            with patch.object(providers,"fetch_once",return_value=(payload,None)) as fetch:
                instants = iter(["2026-12-17T09:59:50+09:00","2026-12-17T09:59:59+09:00"])
                result = capture(records,records[0]["event_id"],provider,send=True,
                                 clock=lambda:next(instants))
                fetch.assert_called_once()
                self.assertEqual(len(result["event"]["evidence"]),2)
                observations.append(result)
        outcome = historical(sample(),observations,DEFAULT)
        r = picked(outcome)
        self.assertEqual((r["primary"]["provider"],r["shadow"]["provider"]),("openai","anthropic"))
        self.assertEqual((r["qty"],r["price"],r["fee"]),(10,90100,901))
        self.assertEqual(outcome["external_calls"],0)

    @staticmethod
    def captured(provider="openai", at="09:59:58", error=None):
        raw = json.dumps(dict(eligible=True,score=.65,reason="모의"))
        with patch.object(providers,"fetch_once", return_value=(raw,error)) as fn:
            record = capture(sample_records(),"plant",provider,send=True,
                             clock=lambda: "2026-12-17T"+at+"+09:00")
            fn.assert_called_once()
            return record

    def test_online_path_requires_explicit_send_and_unique_event(self):
        with patch.object(providers,"fetch_once",side_effect=AssertionError):
            with self.assertRaises(ValueError):
                capture(sample_records(),"plant","openai")
            with self.assertRaises(ValueError):
                capture(sample_records(),"missing","openai",send=True)

    def test_recorded_inputs_do_not_backdate_or_switch(self):
        early = self.captured()
        late = self.captured(at="10:00:01")
        good = self.captured(provider="anthropic")
        failed = self.captured(error="timeout")
        with patch.object(providers,"fetch_once",side_effect=AssertionError):
            self.assertEqual(picked(historical(sample(),[early],DEFAULT))["qty"],10)
            self.assertIsNone(picked(historical(sample(),[late],DEFAULT))["primary"])
            mixed = picked(historical(sample(),[failed,good],DEFAULT))
            self.assertEqual(mixed["primary"]["status"],"abstain")
            self.assertEqual(mixed["shadow"]["status"],"ok")
            self.assertEqual(mixed["qty"],0)
            with self.assertRaises(ValueError):
                historical(sample(),[early,late],DEFAULT)
            early["signal"]["symbol"] = B
            with self.assertRaises(ValueError):
                historical(sample(),[early],DEFAULT)

    def test_exported_comparison_and_capture_cli(self):
        def run(*args):
            return subprocess.run([sys.executable,"-B",str(ROOT/"argos_research.py"),*args],
                                  capture_output=True,timeout=10).returncode
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            output, source, market = (root/name for name in ("result.json","signal.json","market.json"))
            source.write_text(json.dumps(self.captured()),encoding="utf-8")
            market.write_text(json.dumps(sample()),encoding="utf-8")
            self.assertEqual(run("replay","--market",market,"--responses",source,
                                 "--provider","openai","--output",output),0)
            self.assertEqual(run("verify",output),0)
            report = compare(DEFAULT,1)
            output.write_text(json.dumps(report),encoding="utf-8")
            self.assertEqual(run("verify",output),0)
            report["final"]["cash"] += 1
            with self.assertRaises(ValueError):
                verify_report(report)
