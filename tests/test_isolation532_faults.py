"""5.3.2 fault injection with an isolated LocalApp, loopback HTTP and synthetic inputs."""
from datetime import datetime, timedelta
from threading import Event
import unittest
from unittest.mock import Mock, patch

from app.argos_keys import CredentialStore
from app.argos_newsroom import models
from app.argos_workers import Job

if __package__:
    from . import test_feed52 as market, test_newsroom as news, test_observation54 as local
else:
    import test_feed52 as market, test_newsroom as news, test_observation54 as local


class IsolationFaults(unittest.TestCase):
    # Reuse the disposable loopback fixture without inheriting its tests.
    start = local.OperationTests.start
    close = staticmethod(local.OperationTests.close)
    http = local.OperationTests.http
    wait = local.OperationTests.wait
    run_once = local.OperationTests.run_once

    def setUp(self):
        self.vault_api = self.enterContext(patch.object(CredentialStore, "_api", side_effect=AssertionError))
        self.https = self.enterContext(patch("http.client.HTTPSConnection.connect", side_effect=AssertionError))
        self.gateway = self.enterContext(patch("argos_app.Gateway.command", side_effect=AssertionError))
        local.OperationTests.setUp(self)
        self.before = self.app.app.ledger.statement()

    def assert_no_send(self, report):
        self.assertFalse(report["order_enabled"] or report["observation_passed"])
        self.assertEqual(report["external_requests"], 0)
        self.assertEqual(report["evaluation"]["external_requests"], 0)
        self.assertIsNone(report["rehearsal"])
        self.assertFalse(self.app.gateway.enabled)
        self.assertIsNone(self.app.gateway.db)
        self.assertEqual(self.before, self.app.app.ledger.statement())
        self.vault_api.assert_not_called()
        self.https.assert_not_called()
        self.gateway.assert_not_called()

    def demo(self):
        self.http(dict(action="demo", scenario="normal", revision=self.app.feed.revision,
                       symbols=[market.A], risk=[], capacity=1, wait_ms=2000), "/feed", 202)
        self.app.feed.thread.join(5)
        self.assertFalse(self.app.feed.thread.is_alive())
        self.assertFalse(self.http(path="/feed")["error"])
        return self.wait()

    def test_watch_and_stop_while_model_waits_then_returns_429(self):
        client = market.Client()
        self.app.feed.vault = market.FakeVault()
        self.app.feed.factory = lambda *_: client
        room = self.app.newsroom
        room.vaults = {name: news.FakeVault() for name in room.vaults}
        room.vaults["openai"].registered = True
        self.http(dict(action="collect", revision=0, source="demo"), "/newsroom", 202)
        room.thread.join(5)
        story = self.http(path="/newsroom")["stories"][0]

        waiting, release, returned, cutoff = Event(), Event(), Event(), Event()
        connection = Mock()
        response = Mock(status=429)
        update = self.obs.update

        def publish(report):
            update(report)
            if report["decisions"] and not report["complete"]:
                cutoff.set()

        def slow_response():
            waiting.set()
            if not release.wait(10):
                raise TimeoutError
            returned.set()
            return response

        connection.return_value.getresponse.side_effect = slow_response
        # Exercise the real provider adapter. Replace only its HTTPS transport.
        fetch = models.fetch_once
        with patch.object(models, "fetch_once", lambda *a, **kw: fetch(*a, connection=connection, **kw)), \
                patch.object(self.obs, "update", publish), \
                patch("app.argos_feed.now", return_value=market.at(303)):
            try:
                self.http(dict(action="analyze", revision=room.revision, provider="openai",
                               story_id=story["id"], confirmed=True), "/newsroom", 202)
                self.assertTrue(waiting.wait(3))
                self.http(dict(action="stream", revision=0, symbols=[market.A], risk=[],
                               capacity=1, wait_ms=2000), "/feed", 202)
                self.assertTrue(client.ready.wait(3))
                self.assertTrue(cutoff.wait(3))
                feed = self.http(path="/feed")
                self.assertTrue(feed["connected"] and feed["live"]["subscribed"])
                self.assertEqual(feed["live"]["last_tick_at"], market.at(300, 100))
                self.assertFalse(feed["live"]["order_enabled"])
                self.http(path="/operations")
                watch = self.http()
                self.assertEqual(watch["active"], "watch")
                self.http(dict(action="stop", revision=watch["revision"]), expected=202)
                self.assertTrue(self.app.feed.cancel.is_set())
                self.app.feed.thread.join(3)
                self.assertFalse(self.app.feed.thread.is_alive())
                report = self.wait()
                self.assertTrue(self.http(path="/newsroom")["busy"])
            finally:
                release.set()
                room.thread.join(5)
        self.assertTrue(returned.is_set())
        connection.assert_called_once()
        connection.return_value.request.assert_called_once()
        connection.return_value.close.assert_called_once()
        response.read.assert_not_called()
        result = self.http(path="/newsroom")
        self.assertTrue(result["error"])
        self.assertFalse(result["busy"] or result["results"] or result["order_enabled"])
        self.assertEqual(result["budget"]["used"], 1)
        self.assertEqual(result["budget"]["attempts"][0]["status"], "failed")
        self.assertNotIn("synthetic-credential", str(result))
        self.assertTrue(report["complete"])
        self.assertEqual(report["evaluation"]["scheduled"], 1)
        self.assert_no_send(report)

    def test_failed_notice_retried_once_after_restart_without_reissuing_proposal(self):
        self.app.feed.vault = market.FakeVault()
        self.obs.notify = Mock(side_effect=OSError("private-fault-detail"))
        report = self.demo()
        self.assertGreater(report["evaluation"]["approved"], 0)
        self.obs.notify.assert_called_once()
        pending = self.obs.notify.call_args
        state = self.http()
        self.assertIn("알림", state["message"])
        self.assertNotIn("private-fault-detail", str(state))
        self.assertFalse(state["events"][0]["delivered"])
        self.assert_no_send(report)
        self.close(self.app)
        self.start()
        self.obs.notify = Mock()
        self.assertFalse(self.http()["events"][0]["delivered"])
        self.obs.notify.assert_not_called()
        for _ in range(2):
            replay = self.run_once("verify", run_id=report["run_id"])
            self.assertTrue(replay["verified"])
            self.assertEqual(replay["evaluation"], report["evaluation"])
            self.assert_no_send(replay)
            self.assertEqual(self.obs.notify.call_args_list.count(pending), 1)
            self.assertTrue(all(e["delivered"] for e in self.http()["events"]))
        self.assertEqual(self.obs.notify.call_count, 2)
        self.assertIsNone(self.app.feed.client)

    def test_worker_deadline_boundary_on_identical_committed_inputs(self):
        self.app.feed.vault = market.FakeVault()
        report = self.demo()
        self.assert_no_send(report)
        source = self.app.feed.archive.read(report["run_id"], verify=True)
        self.assertEqual(report["evaluation"]["config"]["ttl_ms"], 5000)

        def evaluate(delay_ms):
            # Inject completion times only. Do not mark a synthetic feed as an official stream.
            completed = {d["occurred"]: (datetime.fromisoformat(d["deadline"]) +
                                         timedelta(milliseconds=delay_ms)).isoformat()
                         for d in source["decisions"]}
            result = Job("decision", seconds=12).run(dict(report=dict(source, completed_at=completed),
                                                         account=report["evaluation"]["account"],
                                                         time_live=True))
            self.assertEqual(result["completed"], completed)
            self.assertFalse(result["assessment"]["live"])
            self.assertEqual(result["evaluation"]["external_requests"], 0)
            return result["evaluation"]

        on_time = evaluate(5000)
        self.assertEqual((on_time["valid"], on_time["approved"]), (2, 1))
        late = evaluate(5001)
        self.assertEqual([r["decision_id"] for r in on_time["rows"]],
                         [r["decision_id"] for r in late["rows"]])
        self.assertEqual((late["valid"], late["approved"], late["deferred"]), (0, 0, 3))
        self.assertNotIn("local_permit", late)
        self.assertEqual(late["reasons"]["판단 기한 초과"], on_time["valid"])
        for original, row in zip(on_time["rows"], late["rows"]):
            # The initial bar already lacks two consecutive cutoffs, even without delay.
            reason = "판단 기한 초과" if original["valid"] else original["reason"]
            self.assertEqual((row["action"], row["reason"]), ("defer", reason))
            self.assertFalse(row["requested"] or row["approved"] or row["fee"] or row["tax"])
        self.assert_no_send(self.http()["report"])
