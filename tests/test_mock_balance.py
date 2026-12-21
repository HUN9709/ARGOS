"""The mock balance button has one authenticated read action, never an order command."""
from threading import Event
import unittest
from unittest.mock import Mock, patch

from app.argos_modules import load

if __package__:
    from . import test_observation54 as local
else:
    import test_observation54 as local


class BalanceTests(unittest.TestCase):
    start = local.OperationTests.start
    close = staticmethod(local.OperationTests.close)
    http = local.OperationTests.http

    def setUp(self):
        local.OperationTests.setUp(self)
        self.enterContext(patch("argos_app.default_database", return_value=self.path))
        self.url = "/mock54/balance"
        self.body = {"action": "refresh"}
        self.app.feed.client = object()
        self.wire = Mock()
        self.wire.balances.return_value = dict(account="internal-account", deposit=101, cash=99,
                                               available=80, held=2, sellable=1)
        self.factory = self.enterContext(patch.object(load("trading.kiwoom_mock54").KiwoomMock54,
                                                     "from_client", return_value=self.wire))

    def test_read_only_no_automatic_refresh_or_order(self):
        self.assertIsNone(self.http(path="/mock54")["balance_at"])
        self.factory.assert_not_called()
        self.http(self.body, self.url, 202)
        self.app.mock_balance.thread.join(2)
        data = self.http(path="/mock54")
        self.assertEqual([data[k] for k in ("deposit","cash","available","held","sellable")], [101,99,80,2,1])
        self.assertTrue(data["locked"] and data["balance_at"])
        self.assertNotIn("internal-account", str(data))
        self.assertFalse(data["balance_error"] or data["balance_busy"])
        self.wire.balances.assert_called_once()
        self.wire.send.assert_not_called()

    def test_inputs_scope_and_session(self):
        self.http(self.body, self.url, 403, Origin="https://example.invalid")
        self.http(self.body, self.url, 403, **{"X-Argos-Session":""})
        for bad in ({"action":"submit"}, dict(self.body, symbol="000660"), dict(self.body, account="live")):
            self.http(bad, self.url, 400)
        self.http(self.body, "/mock54", 403)
        self.close(self.app)
        self.start("another")
        self.http(self.body, self.url, 403)
        self.factory.assert_not_called()

    def test_parallel_and_backfill_disabled(self):
        self.app.feed.backfill = True
        self.http(self.body, self.url, 409)
        self.app.feed.backfill = False
        release = Event()
        result = self.wire.balances.return_value
        self.wire.balances.side_effect = lambda: (release.wait(5),result)[1]
        try:
            self.http(self.body, self.url, 202)
            self.assertTrue(self.http(path="/mock54")["balance_busy"])
            self.http(self.body, self.url, 409)
        finally:
            release.set()
            self.app.mock_balance.thread.join(2)
        self.wire.balances.assert_called_once()
        self.assertFalse(self.app.feed.backfill)

    def test_error_is_redacted_and_releases_feed(self):
        self.wire.balances.side_effect = RuntimeError("private")
        self.http(self.body, self.url, 202)
        self.app.mock_balance.thread.join(2)
        data = self.http(path="/mock54")
        self.assertTrue(data["balance_error"])
        self.assertNotIn("private", str(data))
        self.assertFalse(self.app.feed.backfill)

    def test_key_change_while_request_is_in_flight_discards_response(self):
        ready, release = Event(), Event()
        result = self.wire.balances.return_value
        def delayed():
            ready.set()
            release.wait(4)
            return result
        self.wire.balances.side_effect = delayed
        try:
            self.http(self.body, self.url, 202)
            self.assertTrue(ready.wait(2))
            self.app.mock_balance.reset()
        finally:
            release.set()
            self.app.mock_balance.thread.join(2)
        view = self.http(path="/mock54")
        self.assertEqual([view[k] for k in ("deposit","available","balance_at")], [None]*3)
        self.assertFalse(view["orders"] or view["balance_busy"])
        self.wire.send.assert_not_called()
