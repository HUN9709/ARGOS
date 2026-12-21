"""Offline checks for the explicit opt-in quote and read-only UI probes."""
from contextlib import redirect_stdout
from io import StringIO
import json
from unittest import TestCase
from unittest.mock import Mock, patch

from tools import verify_phase532_live as probe
from tools.verify_phase532_ui import allowed, ORIGIN


class GuardTests(TestCase):
    def test_market_closed_never_launches(self):
        with patch.object(probe, "_window", return_value=False), patch.object(probe, "app") as app:
            with self.assertRaises(AssertionError):
                probe.run()
            app.assert_not_called()

    def test_profile_must_be_idle_mock_and_single_symbol(self):
        feed = dict(environment="kiwoom-mock", registered=True, busy=False, connected=False,
                    required=[], live=dict(order_enabled=False))
        obs = dict(busy=False, order_enabled=False)
        probe.preflight(feed, obs)
        probe.preflight(dict(feed, required=["005930"]), obs)
        for override in (dict(registered=False), dict(environment="live"), dict(busy=True),
                         dict(connected=True), dict(required=["005930", "000660"]),
                         dict(live=dict(order_enabled=True))):
            with self.assertRaises(AssertionError):
                probe.preflight({**feed, **override}, obs)
        for name in ("busy", "order_enabled"):
            with self.assertRaises(AssertionError):
                probe.preflight(feed, {**obs, name: True})

    def test_no_order_or_unscoped_subscription_or_training(self):
        api = Mock()
        state = dict(revision=3)
        options = dict(symbols=["005930"], risk=[], capacity=1, wait_ms=2000)
        for path, action, fields in [
            ("/command", "paper", {}), ("/gateway", "submit", {}), ("/feed", "delete", {}),
            ("/feed", "stream", dict(options, symbols=["000660"])),
            ("/feed", "stream", dict(options, risk=["000660"])),
            ("/studio", "train", dict(source="archive", run_ids=[])),
        ]:
            with self.assertRaises(AssertionError):
                probe.post(api, path, state, action, **fields)
        api.fetch.assert_not_called()
        probe.post(api, "/feed", state, "stream", **options)
        self.assertEqual(json.loads(api.fetch.call_args.args[1]), dict(options, revision=3, action="stream"))

    def test_read_only_ui(self):
        for path in ("/", "/feed", "/observation", "/operations.js", "/study46/main.css"):
            self.assertTrue(allowed("GET", ORIGIN + path))
            self.assertFalse(allowed("POST", ORIGIN + path))
        for url in (ORIGIN + "/command", ORIGIN + "/gateway", ORIGIN + "/feed?extra=1",
                    ORIGIN + "@example.invalid/feed", "http://127.0.0.1:9999/feed",
                    "https://example.invalid/feed", "ws://127.0.0.1:47831/feed"):
            self.assertFalse(allowed("GET", url))

    def test_normal_stop_is_distinct_from_lost_input(self):
        report = dict(phase53_passed=True, phase523_passed=True, restart_verified=True, no_send=True,
                      gaps=[], stats=dict(missing=0), decision_differences=0, interruptions=1)
        self.assertTrue(probe.confirmed(report))
        for override in (dict(gaps=[{}]), dict(stats=dict(missing=1)), dict(restart_verified=False),
                         dict(no_send=False), dict(decision_differences=1), dict(phase53_passed=False)):
            self.assertFalse(probe.confirmed({**report, **override}))

    def test_error_does_not_disclose_inputs(self):
        output = StringIO()
        with redirect_stdout(output):
            try:
                raise ValueError("private-test-message")
            except ValueError as error:
                probe.failure(error)
        self.assertIn("ValueError", output.getvalue())
        self.assertNotIn("private-test-message", output.getvalue())
