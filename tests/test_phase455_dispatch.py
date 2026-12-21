"""4.5.5 final dispatch fence through LocalApp, Exercise and the 5.4 adapter.

Never launch the broker task. A synthetic signal starts valid. Each failure
arrives after the intent has been durably reserved, at the transport boundary.
"""
from collections import deque
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import RLock
import time
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from argos_app import LocalApp
from app import argos_mock54 as mock54, argos_watchdog as watchdog
from app.argos_keys import CredentialStore
from app.argos_modules import load


class DispatchTests(TestCase):
    def setUp(self):
        self.vault = self.enterContext(patch.object(CredentialStore, "_api", side_effect=AssertionError))
        self.outgoing = self.enterContext(patch("socket.socket.connect", side_effect=AssertionError))
        root = self.enterContext(TemporaryDirectory(prefix="argos-455-fence-"))
        now = mock54.END.replace(hour=10, minute=5, second=3)
        self.enterContext(patch.object(mock54, "now", return_value=now))
        channel = Mock()
        channel.poll.return_value = True
        channel.recv.side_effect = lambda: (channel.send.call_args.args[0][1], [], True)
        server = self.enterContext(LocalApp(0, Path(root) / "paper.sqlite3", channel=channel))
        self.addCleanup(server.app.close)
        self.addCleanup(server.gateway.close)
        self.addCleanup(server.feed.close)
        self.server = server
        server.tray = object()
        self.assertTrue(server.guard.pulse())
        worker = server.mock54 = self.worker = mock54.Exercise(server, mock54.APPROVAL)
        worker.started = now - timedelta(seconds=303)
        worker.clock = time.monotonic() - 303
        worker.run_id = "1" * 32
        worker.api = api = load("trading.kiwoom_mock54")
        self.transport = self.enterContext(patch.object(api, "HTTPSConnection")).return_value
        worker.wire = api.KiwoomMock54.__new__(api.KiwoomMock54)
        worker.wire._init(SimpleNamespace(_rest=RLock(), _authorize=Mock(), _pace=Mock(),
                                          _next={}, _token="synthetic-test"))
        worker.checked_account = worker.wire._account = "synthetic"
        worker.checked = time.monotonic()
        worker.state = dict(rev=0, orders=[], reserved=0, before=dict(account=worker.checked_account))
        worker.row = dict(valid=True, candidate=True, symbol=mock54.SYMBOL, price=90_000, approved=2,
                          input_reason="eligible", action="buy", decision_id="2" * 32,
                          occurred=(now-timedelta(seconds=3)).isoformat(),
                          deadline=(now-timedelta(seconds=1)).isoformat(),
                          completed_at=now.isoformat(), expires_at=(now+timedelta(seconds=4)).isoformat())
        watch, feed = server.observation, server.feed
        feed.active, feed.connected = "stream", True
        feed.live.update(subscribed=True, last_tick_at=now.isoformat())
        feed.report = dict(run_id=worker.run_id, gaps=[], plan=dict(active=[mock54.SYMBOL]))
        watch.active, watch.inbox = "watch", deque()
        watch.report = dict(run_id=worker.run_id, complete=False, external_requests=0,
                            assessment=dict(live=True, ready=True), order_enabled=False, gaps=[], missed=0,
                            evaluation=dict(strategy=mock54.STRATEGY, rows=[worker.row]))
        self.assertEqual(worker.signal(), worker.row)

    def check_interruption(self, interrupt):
        worker = self.worker

        def during_handshake():
            reserved = worker.book.read()
            self.assertEqual((reserved["reserved"], reserved["orders"][0]["status"]), (90_000, "pending"))
            interrupt()

        self.transport.connect.side_effect = during_handshake
        with self.assertRaises(worker.api.MockError) as failure:
            worker.issue("submit", 90_000)
        self.assertEqual(failure.exception.code, "disabled")
        self.transport.connect.assert_called_once()
        self.transport.request.assert_not_called()
        self.vault.assert_not_called()
        self.outgoing.assert_not_called()
        journal = worker.book.read()
        self.assertEqual(journal["reserved"], 90_000)
        self.assertEqual([o["status"] for o in journal["orders"]], ["unknown"])
        self.assertFalse(worker.signal())
        self.assertFalse(self.server.app.ledger.snapshot()["count"])

    def test_tray_interrupt_after_reservation_prevents_post(self):
        self.check_interruption(lambda: self.server.enqueue("pause"))
        self.assertTrue(self.worker.stop.is_set())

    def test_watchdog_expiry_after_reservation_prevents_post(self):
        guard = self.server.guard
        self.check_interruption(lambda: setattr(guard, "ack", guard.ack - watchdog.LEASE - 1))
        self.assertTrue(guard.lost)
        guard.clear()
        self.assertFalse(guard.pulse())

    def test_required_subscription_lost_after_reservation_prevents_post(self):
        self.check_interruption(lambda: self.server.feed.report["plan"].update(active=[]))
        self.assertTrue(self.worker.enabled())
