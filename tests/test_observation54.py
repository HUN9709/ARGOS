"""5.2.3 through 5.4. Real loopback HTTP, disposable workers, no external connections."""
from contextlib import closing
from http.client import HTTPConnection
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
import time
import unittest
from unittest.mock import patch

from argos_app import LocalApp
from app.argos_feed import Capture, tape
from app.argos_workers import Job, WorkerStopped
from app.argos_observe_store import Hypothetical


class OperationTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "paper.sqlite3"
        self.start()

    def start(self, account="default"):
        app = self.app = LocalApp(0, self.path, account=account)
        self.obs = app.observation
        self.addCleanup(self.close, app)
        return app

    @staticmethod
    def close(app):
        if not app.feed.closed:
            app.server_close()
            app.feed.close()
            app.gateway.close()
            app.lab.close()
            app.diagnostics.close()
            app.comparisons.close()
            app.app.close()

    def http(self, body=None, path="/observation", expected=200, **headers):
        server = self.app
        opts = {"Origin":server.url, "X-Argos-Session":server.token, "Content-Type":"application/json"}
        opts.update(headers)
        if isinstance(body, dict):
            body = json.dumps(body)
        with closing(HTTPConnection(server.host, timeout=5)) as conn:
            conn.request("POST" if body is not None else "GET", path, body, opts)
            server.handle_request()
            response = conn.getresponse()
            data = json.loads(response.read())
            self.assertEqual(response.status, expected, data.get("error"))
            return data

    def wait(self, failed=False):
        self.obs.thread.join(15)
        self.assertFalse(self.obs.thread.is_alive())
        state = self.http()
        self.assertFalse(state["busy"] or state["order_enabled"])
        self.assertEqual(bool(state["error"]), failed, state["error"])
        return state["report"]

    def run_once(self, action="demo", **extras):
        if action in ("demo", "rehearse", "kiwoom_fixture"):
            extras.setdefault("scenario", "normal")
        state = self.http(dict(action=action, revision=self.http()["revision"], **extras), expected=202)
        self.assertTrue(state["busy"])
        return self.wait()

    def test_operations_and_training_stay_in_local_profile(self):
        self.http(path="/operations", expected=403, **{"X-Argos-Session": ""})
        self.http(path="/training", expected=403, **{"X-Argos-Session": ""})
        self.http(dict(run_id="a"*32), "/training", expected=403, Origin="https://example.invalid")
        self.http(dict(run_id="a"*32, path="b"), "/training", expected=400)
        self.http(dict(run_id="../"), "/training", expected=409)
        health = self.http(path="/operations")
        self.assertFalse(health["backup"]["enabled"] or health["watch"]["enabled"])
        self.assertNotIn(str(self.path), json.dumps(health))
        self.assertNotIn(self.app.app.account["account_id"], json.dumps(health))
        self.http(path="/training/download?run_id="+"a"*32, expected=404)
        report = self.run_once()
        result = self.export(report["run_id"])
        self.assertEqual((result["summary"]["rows"], result["summary"]["trainable"]), (6,0))
        self.assertEqual(result["external_requests"], 0)
        self.assertNotIn(self.app.app.account["account_id"], json.dumps(result))
        self.http(path="/training/download?run_id="+"b"*32, expected=404)

    def export(self, rid):
        self.http(dict(run_id=rid), "/training", expected=202)
        self.app.export.thread.join(30)
        summary = self.http(path="/training?run_id="+rid)
        self.assertFalse(summary["error"] or summary["busy"], summary)
        export = self.http(path="/training/download?run_id="+rid)
        self.assertEqual(summary["summary"], export["summary"])
        return export

    def test_kiwoom_fixture_only_fresh_synthetic_decisions_and_replay(self):
        statement = self.app.app.ledger.statement()
        self.http(dict(action="kiwoom_fixture", revision=0, scenario="normal", run_id="a"*32), expected=409)
        self.http(dict(action="kiwoom_fixture", revision=0, scenario="live"), expected=409)
        issued = set()
        for scenario in ("normal", "reject", "unknown", "blocked"):
            result = self.run_once("kiwoom_fixture", scenario=scenario)
            exercise = result["rehearsal"]
            self.assertEqual(exercise["transport"], "loopback")
            self.assertTrue(exercise["locked"] and exercise["environment"] == "local")
            self.assertEqual(exercise["external_requests"], 0)
            self.assertFalse(result["assessment"]["live"] or result["order_enabled"])
            if exercise["decision_id"]:
                self.assertNotIn(exercise["decision_id"], issued)
                issued.add(exercise["decision_id"])
            check = self.run_once("verify", run_id=result["run_id"])
            self.assertEqual(check["rehearsal"], exercise)
            self.assertEqual(len(self.obs.journal.used()), len(issued))
            export = self.export(result["run_id"])
            self.assertEqual(export["summary"]["local_fills"], len(exercise["fill_ids"]))
            self.assertEqual(export["summary"]["trainable"], 0)
            self.assertIsNone(export["broker_orders"])
        self.assertEqual(statement, self.app.app.ledger.statement())
        self.assertFalse(self.app.gateway.enabled or self.app.feed.connected)

    def test_snapshot_and_replay_cannot_move_cash_or_issue_an_order(self):
        paper = self.app.app.ledger.statement()
        normal = self.run_once()
        self.assertEqual(self.app.app.ledger.statement(), paper)
        self.assertFalse(self.app.gateway.enabled)
        self.assertFalse(normal["assessment"]["live"] or normal["assessment"]["passed"])
        self.assertTrue(normal["assessment"]["ready"])
        evaluated = normal["evaluation"]
        self.assertEqual((evaluated["scheduled"], evaluated["valid"], evaluated["approved"]), (6,4,2))
        self.assertEqual(len({row["decision_id"] for row in evaluated["rows"]}), 6)
        self.assertNotIn("account_id", evaluated["account"])
        self.assertEqual(normal["external_requests"], 0)
        verified = self.run_once("verify", run_id=normal["run_id"])
        self.assertTrue(verified["verified"])
        self.assertEqual(verified["evaluation"], evaluated)
        self.assertTrue(verified["counterfactuals"])
        self.assertTrue(any(x["net"] is None for x in verified["counterfactuals"]))
        gap = self.run_once(scenario="gap")
        self.assertEqual((gap["missed"], gap["evaluation"]["approved"]), (2,0))
        self.assertFalse(gap["assessment"]["ready"])
        previous = self.http(path="/observation?run_id="+normal["run_id"])
        self.assertEqual(previous["report"]["evaluation"], evaluated)
        self.assertEqual(self.app.app.ledger.statement(), paper)

    def test_mock_accept_reject_lost_reply_and_block_never_replay_orders(self):
        before = self.app.app.ledger.statement()
        for case, sent in (("normal",3), ("reject",1), ("unknown",1), ("blocked",0)):
            with self.subTest(case=case):
                record = self.run_once("rehearse", scenario=case)
                receipt = record["rehearsal"]
                self.assertEqual(receipt["local_requests"], sent)
                self.assertTrue(receipt["locked"])
                self.assertEqual(receipt["external_requests"], 0)
                self.assertEqual(receipt["reconciled"], bool(sent))
                if case == "normal":
                    self.assertEqual((receipt["filled"], receipt["cancelled"], receipt["fees"],
                                      receipt["cash"], receipt["duplicates"]), (2,8,182,9816518,1))
                if case == "unknown":
                    self.assertEqual((receipt["filled"], receipt["reserved"]), (1,826125))
                replayed = self.run_once("verify", run_id=record["run_id"])
                self.assertEqual(replayed["rehearsal"], receipt)
        self.assertEqual(len(self.obs.journal.used()), 3)
        self.close(self.app)
        self.start()
        self.assertEqual(len(self.obs.journal.used()), 3)
        self.assertFalse(self.http()["busy"])
        self.assertEqual(self.app.app.ledger.statement(), before)
        self.assertIsNone(self.app.gateway.db)

    def test_auth_origin_stale_revision_and_cross_profile_guards(self):
        for path in ("/observation", "/memory"):
            self.http(path=path, expected=403, **{"X-Argos-Session":""})
            self.http({}, path, 403, Origin="https://invalid.example")
            self.http('{"action":"chat","action":"buy"}', path, 400)
            self.http(path=path+"?account=other", expected=400)
            for action in ("order","buy","live","submit","amend","cancel"):
                self.http(dict(action=action, revision=0), path, 409)
        for key in ("url", "appkey", "authorization", "price", "amount", "owner", "account", "decision_id"):
            state = self.http(dict(action="rehearse", scenario="normal", revision=0, **{key:"redaction-fixture"}),
                              expected=409)
            self.assertNotIn("redaction-fixture", json.dumps(state))
        normal = self.run_once()
        self.http(dict(action="demo", scenario="normal", revision=0), expected=409)
        self.close(self.app)
        self.start("second")
        self.assertFalse(self.http()["recent"])
        self.http(path="/observation?run_id="+normal["run_id"], expected=409)

    def test_corrupt_source_never_counts_as_verified(self):
        report = self.run_once()
        rid = report["run_id"]
        self.assertTrue(self.run_once("verify", run_id=rid)["verified"])
        other = self.run_once(scenario="gap")
        self.assertTrue(self.run_once("verify", run_id=other["run_id"])["verified"])
        with self.app.feed.archive.conn as conn:
            conn.execute("UPDATE batches SET payload=x'00' WHERE id=?", (rid,))
        self.http(dict(action="verify", run_id=rid, revision=self.obs.revision), expected=202)
        self.assertFalse(self.wait(True)["verified"])
        self.assertFalse(self.obs.state()["order_enabled"])
        self.close(self.app)
        self.start()
        self.assertFalse(self.obs.state(rid)["report"]["verified"])
        self.assertTrue(self.obs.state(other["run_id"])["report"]["verified"])

    def test_worker_measures_allocation_before_freezing_new_completion(self):
        from app.argos_modules import load
        from app.argos_workers import _compute
        strategy = load("investment.observation")
        report = self.run_once()
        feed = self.app.feed.archive.read(report["run_id"])
        first = feed["decisions"][0]
        feed["completed_at"] = {first["occurred"]:first["deadline"]}
        results = []
        original = strategy.evaluate
        def measure(*args):
            out = original(*args)
            results.append(out)
            return out
        with patch.object(strategy, "evaluate", side_effect=measure):
            result = _compute("decision", dict(report=feed, account=report["evaluation"]["account"],
                                               time_live=True), None)
        self.assertEqual(results[0]["approved"], 2)
        self.assertEqual(result["completed"][first["occurred"]], first["deadline"])
        self.assertEqual(len(result["completed"]), 3)
        self.assertEqual(results[-1], result["evaluation"])

    def test_observer_error_stops_only_the_current_collection(self):
        report = self.run_once()
        feed = self.app.feed.archive.read(report["run_id"])
        self.obs.begin(self.app.account_view(), False)
        with patch.object(self.obs, "_compute", side_effect=WorkerStopped):
            self.obs.update(feed)
            self.wait(True)
        self.assertTrue(self.app.feed.cancel.is_set())
        self.assertFalse(self.obs.state()["order_enabled"])

    def test_notice_failure_is_visible_and_recovery_does_not_duplicate(self):
        self.obs.notify = lambda *_: (_ for _ in ()).throw(OSError("private"))
        self.run_once()
        s = self.http()
        self.assertIn("알림", s["message"])
        self.assertFalse(s["events"][0]["delivered"])
        self.assertNotIn("private", json.dumps(s))
        messages = []
        self.obs.notify = lambda key, msg: messages.append(key)
        self.run_once()
        self.assertEqual(len(set(messages)), 2)
        self.assertEqual(len(messages), 2)
        self.assertTrue(all(e["delivered"] for e in self.http()["events"]))

    def test_stream_assessment_requires_evidence_before_stop_and_fresh_restart(self):
        # Synthetic stream archive replay alone may never count as a provider connection.
        p = tape.plan(symbols=["005930"])
        saved = []
        cap = Capture(self.app.feed.archive, "stream", p, 2000, saved.append)
        for event in tape.demo(p):
            cap.accept(event)
        cap.save(True)
        record = self.run_once("inspect", run_id=saved[-1]["run_id"])
        self.assertFalse(record["assessment"]["live"] or record["assessment"]["passed"])
        self.close(self.app)
        self.start()
        checked = self.run_once("verify", run_id=record["run_id"])
        self.assertFalse(checked["assessment"]["passed"])
        self.assertTrue(checked["verified"])
        self.assertIsNone(self.app.feed.client)

    def test_summary_tamper_and_account_copy_fail_closed(self):
        self.run_once()
        with self.obs.journal.conn as conn:
            conn.execute("UPDATE decisions SET body=x'00'")
        self.close(self.app)
        self.start()
        self.http(expected=409)
        self.assertFalse(self.http(path="/state")["live_enabled"])

    def test_chat_cannot_trigger_trading_or_unfreeze_observation(self):
        status = self.http(path="/memory")
        s = self.http(dict(action="chat", revision=status["revision"], text="반도체에 관심 있어"), "/memory")
        job = self.http(dict(action="research", revision=s["revision"]), "/memory")
        self.assertEqual(job["external_calls"], 0)
        self.assertEqual(job["orders"], 0)
        self.assertFalse(self.http()["busy"])
        self.assertEqual(self.http(path="/state")["mode"], "off")
        self.assertIsNone(self.app.feed.thread)
        self.assertIsNone(self.app.gateway.db)

    def test_terminated_worker_does_not_disable_tray_or_create_a_live_route(self):
        self.app.lab.start("normal")
        end = time.monotonic() + 4
        from app.argos_workers import cancel_computation
        while self.app.lab.status()["status"] == "running" and time.monotonic() < end:
            cancel_computation(self.app.lab.thread)
            time.sleep(.025)
        self.assertEqual(self.app.lab.status()["status"], "failed")
        self.assertGreater(self.run_once()["evaluation"]["valid"], 0)
        self.app.enqueue("pause")
        self.app._process_tray()
        self.assertEqual(self.http(path="/state")["mode"], "off")
        self.assertFalse(self.http()["order_enabled"])

    def test_worker_deadline_fails_closed(self):
        job = Job("lab", seconds=.001)
        with self.assertRaises(WorkerStopped):
            job.run(dict(scenario="normal"))
        self.assertTrue(job.expired.is_set())
        self.assertIsNone(job.process)

    def test_watch_drains_cumulative_cutoffs_and_preserves_stop_for_replay(self):
        entered, release = Event(), Event()
        compute = self.obs._compute

        def delayed(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(5))
            return compute(*args, **kwargs)

        plan = tape.plan(symbols=["005930"])
        self.obs.begin(self.app.account_view(), False)
        capture = Capture(self.app.feed.archive, "stream", plan, 2000, self.obs.update)
        with patch.object(self.obs, "_compute", side_effect=delayed):
            for item in tape.demo(plan, momentum=True):
                if item["kind"] == "stop":
                    break
                capture.accept(item)
                capture.save(False)
                if self.obs.seen > 0:
                    self.assertTrue(entered.wait(3))
            self.assertEqual(len(self.obs.inbox), 1)
            self.http(dict(action="stop", revision=self.obs.revision), expected=202)
            self.assertTrue(self.app.feed.cancel.is_set())
            capture.accept(item)
            capture.save(True)
            self.obs.finish("")
            release.set()
            result = self.wait()
        self.assertTrue(result["complete"])
        self.assertEqual(result["evaluation"]["scheduled"], 3)
        self.assertFalse(result["assessment"]["live"])
        checked = self.run_once("verify", run_id=result["run_id"])
        self.assertEqual(checked["evaluation"], result["evaluation"])
        self.assertEqual(checked["lag_ms"], result["lag_ms"])

    def test_cutoffs_first_published_at_stop_have_no_measured_completion(self):
        plan = tape.plan(symbols=["005930"])
        snapshots = []
        capture = Capture(self.app.feed.archive, "stream", plan, 2000, snapshots.append)
        for item in tape.demo(plan, momentum=True):
            capture.accept(item)
        capture.save(True)
        self.obs.begin(self.app.account_view(), True)
        self.app.feed.cancel.set()
        self.obs.update(snapshots[-1])
        self.obs.finish("")
        report = self.wait()
        self.assertFalse(report["observed_before_stop"] or report["observation_passed"])
        self.assertEqual(report["evaluation"]["deferred"], 3)
        self.assertTrue(all(row["completed_at"] is None for row in report["evaluation"]["rows"]))
        self.close(self.app)
        self.start()
        checked = self.run_once("verify", run_id=report["run_id"])
        self.assertFalse(checked["assessment"]["passed"] or checked["observation_passed"])
