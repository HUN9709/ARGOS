"""Offline-only tests for the manual market-day launcher. No user files or credentials."""
from contextlib import closing, redirect_stdout
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, call, patch

from tools import run_intraday as runner


class SilentMock:
    enabled = True

    def exists(self):
        return True

    def read(self):
        return ()

    def authenticate(self):
        pass

    def stream(self, symbols, stop):
        self.symbols = symbols
        yield dict(kind="subscribed", collected="2026-12-18T09:03:00+09:00")
        self.stopped = stop.wait(5)


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.output = StringIO()
        self.enterContext(redirect_stdout(self.output))
        self.enterContext(patch.object(runner.CredentialStore, "read", side_effect=AssertionError))
        self.enterContext(patch.object(runner.CredentialStore, "exists", return_value=False))
        self.enterContext(patch.object(runner, "default_database", side_effect=AssertionError))

    def test_market_start_window_uses_seoul_time(self):
        monday = datetime(2026, 12, 21, 0, 3, tzinfo=timezone.utc)
        self.assertTrue(runner._window(monday))
        self.assertTrue(runner._window(monday.replace(hour=5, minute=59)))
        self.assertFalse(runner._window(monday.replace(hour=6, minute=0)))
        self.assertFalse(runner._window(monday.replace(day=20)))
        self.assertFalse(runner._window(monday.replace(day=21, hour=23, minute=59)))

    def test_closed_window_refuses_before_any_vault_or_profile_access(self):
        with patch.object(runner, "_now", return_value=datetime(2026, 12, 20, 10, tzinfo=runner.KST)):
            with patch.object(runner, "_requirements") as requirements:
                self.assertEqual(runner.main(["--kiwoom-mock"]), 1)
                requirements.assert_not_called()
                self.assertIn("시작할 수 없습니다", self.output.getvalue())

    def test_active_app_or_other_run_blocks_before_accessing_profile(self):
        with socket.socket() as occupied:
            occupied.bind(("127.0.0.1", 0))
            occupied.listen()
            with patch.object(runner, "DEFAULT_PORT", occupied.getsockname()[1]):
                with patch.object(runner, "_window", return_value=True):
                    self.assertEqual(runner.main(["--kiwoom-mock"]), 1)
                    self.assertIn(runner.BUSY, self.output.getvalue())

    def test_menu_needs_explicit_symbol_and_redacts_errors(self):
        with patch.object(runner, "run_mock", side_effect=RuntimeError("fake-private-value")) as external:
            with patch("builtins.input", return_value="yes"):
                self.assertEqual(runner.main(["--menu"]), 1)
            external.assert_not_called()
            with patch("builtins.input", return_value="005930"):
                self.assertEqual(runner.main(["--menu"]), 1)
            external.assert_called_once()
            self.assertNotIn("fake-private-value", self.output.getvalue())

    def test_default_runs_temporary_demo_and_fresh_process_only(self):
        with patch.object(runner, "run_mock") as external:
            self.assertEqual(runner.main([]), 0)
            external.assert_not_called()
        output = self.output.getvalue()
        self.assertIn("틱 12 · 연속 봉 쌍 2 · 유효 판단 2 · 재생 차이 0 · 외부 주문 0", output)
        self.assertIn("실수신 판정 제외", output)

    def test_only_active_current_live_ready_observation_can_end_watch_early(self):
        good = dict(run_id="r", complete=False, observed_before_stop=True,
                    assessment=dict(live=True, ready=True), evaluation=dict(valid=1),
                    order_enabled=False, external_requests=0)
        self.assertTrue(runner._enough(good, "r"))
        self.assertFalse(runner._enough(None, "r"))
        for change in (dict(run_id="previous"), dict(complete=True), dict(observed_before_stop=False),
                       dict(assessment=dict(live=False, ready=True)), dict(evaluation=dict(valid=0)),
                       dict(assessment=dict(live=True, ready=False)), dict(external_requests=1),
                       dict(order_enabled=True)):
            with self.subTest(change=change):
                self.assertFalse(runner._enough(dict(good, **change), "r"))

    def test_silent_subscription_times_out_stops_and_replays_without_credit(self):
        directory = self.enterContext(TemporaryDirectory())
        db = Path(directory) / "paper.sqlite3"
        with closing(runner.load("trading.portfolio").Portfolio(db)):
            pass
        before = db.read_bytes()
        client = SilentMock()
        feed_class = runner.Feed

        def fake_feed(scope, ledger_id, **kwargs):
            return feed_class(scope, ledger_id, vault=client, client_factory=lambda: client)

        stamp = datetime(2026, 12, 18, 9, 3, 10, tzinfo=runner.KST)
        with (patch.object(runner, "Feed", side_effect=fake_feed),
              patch.object(runner, "_now", return_value=stamp),
              patch("app.argos_feed.now", return_value=stamp.isoformat()),
              patch.object(runner, "LIMIT", .4)):
            result = runner._execute(runner.existing_profile(db), offline=False)
        self.assertTrue(client.stopped)
        self.assertEqual(client.symbols, ["005930"])
        self.assertEqual(db.read_bytes(), before)
        self.assertTrue(result["app_verified"] and result["no_send"])
        self.assertFalse(result["phase523_passed"] or result["phase53_passed"])
        self.assertEqual((result["stats"]["ticks"], result["valid"]), (0, 0))
        self.assertEqual(runner._print_result(result, offline=False), 2)

    def test_user_interrupt_waits_for_both_workers_and_does_not_replay(self):
        feed, observer = Mock(), Mock()
        with patch.object(runner, "_watch", side_effect=KeyboardInterrupt), patch.object(runner, "_join") as join:
            with self.assertRaises(KeyboardInterrupt):
                runner._record(feed, observer, {}, offline=False)
            self.assertEqual(join.call_args_list, [call(feed.thread, 20), call(observer.thread, 35)])

    def test_conclusive_exit_requires_both_stage_flags(self):
        data = dict(stats=dict(ticks=12), pairs=1, valid=1, decision_differences=0,
                    external_requests=0, latency=dict(count=1, p50_ms=123, p95_ms=123),
                    time_note="test", remaining=[])
        for first, second in [(False, False), (True, False), (False, True), (True, True)]:
            result = dict(data, phase523_passed=first, phase53_passed=second)
            self.assertEqual(runner._print_result(result, offline=False), 0 if first and second else 2)
