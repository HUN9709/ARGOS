"""Independent monitor faults on fresh synthetic ledgers only."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import time

from app import argos_watchdog as watch
from argos_app import LocalApp
from app.argos_scope import open_scope
from app import argos_backup as backup


def _runtime(config, channel, restart):
    root = Path(config["dir"])
    if not root.name.startswith("argos-supervisor-"):
        raise ValueError
    with channel, LocalApp(0, root / "paper.sqlite3", channel=channel, restart=restart, auto_backup=True) as app:
        session = app.app
        mode = config["case"]
        if mode == "startup":
            raise SystemExit(20)
        if not app.guard.pulse():
            raise RuntimeError
        guard = app.guard.state()
        (root / str(restart)).write_text(json.dumps(dict(restart=restart, healthy=guard["healthy"],
            paper=session.state()["paper_enabled"], orders=app.gateway.enabled, idle=not app.feed.connected,
            reserved=session.account["reserved"], pending=bool(session.pending))), encoding="ascii")
        if not restart and mode != "normal":
            session.command("paper", session.revision)
            session.command("buy", session.revision, symbol="005930", qty=1, staged=True)
            if mode == "stall":
                app.guard.ack -= watch.LEASE
                app.run(False)
                return
        if mode == "twice" or (not restart and mode == "crash"):
            # Exercise abrupt child death, without targeting any other process.
            os._exit(21)
        app.enqueue("exit")
        app.run(False)


class WatchdogTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(prefix="argos-supervisor-")))
        self.scope = open_scope(self.root / "paper.sqlite3")

    def launch(self, case):
        return watch.supervise(_runtime, dict(dir=str(self.root), tray=False, case=case))

    def codes(self):
        log = watch.Events(watch._logpath(self.scope.db, self.scope.scope_id))
        return [row["code"] for row in reversed(log.state())]

    def test_crash_only_one_restart_no_replay_no_trading_and_backup(self):
        self.assertEqual(self.launch("crash"), 0)
        first = json.loads((self.root / "0").read_text())
        again = json.loads((self.root / "1").read_text())
        self.assertTrue(first["healthy"] and again["healthy"])
        self.assertTrue(again["idle"] and not again["orders"] and not again["paper"] and not again["pending"])
        self.assertEqual(again["reserved"], 90000)
        self.assertEqual(self.codes(), ["start", "crash", "restart", "exit"])
        self.assertEqual(backup.status(self.scope)["count"], 1)

    def test_lost_acknowledgement_causes_safe_restart(self):
        self.assertEqual(self.launch("stall"), 0)
        self.assertEqual(self.codes(), ["start", "lost", "restart", "exit"])
        self.assertFalse(json.loads((self.root / "1").read_text())["paper"])

    def test_second_crash_stops_and_no_partial_snapshot(self):
        self.assertEqual(self.launch("twice"), 21)
        self.assertEqual(self.codes(), ["start", "crash", "restart", "crash", "limit"])
        self.assertFalse(backup.status(self.scope)["count"])

    def test_normal_exit_and_startup_failure_never_trigger_restart(self):
        self.assertEqual(self.launch("startup"), 20)
        self.assertFalse((self.root / "0").exists())
        self.assertEqual(self.launch("normal"), 0)
        self.assertEqual(self.codes(), ["start", "exit"])
        self.assertFalse((self.root / "1").exists())

    def test_alert_edges_deduplicated_and_history_bounded(self):
        events = watch.Events(None)
        alerts = watch.Alerts(events)
        high = dict(free=0, rss=watch.HIGH_RSS, cpu=95)
        for second in range(15):
            alerts.update(high, "offline", second)
        self.assertCountEqual([row["code"] for row in events.state()], ["disk","memory","cpu","offline"])
        alerts.update({}, None, 15)
        self.assertEqual(events.state()[0]["code"], "normal")
        for _ in range(40):
            events.record("start")
        self.assertEqual(len(events.state()), 32)

    def test_lease_expiry_cannot_be_cleared(self):
        guard = watch.Guard(object(), ":memory:", 0)
        guard.set()
        guard.clear()
        self.assertFalse(guard.is_set())
        with patch.object(watch.time, "monotonic", return_value=guard.ack + watch.LEASE):
            self.assertTrue(guard.is_set())
        guard.clear()
        self.assertTrue(guard.is_set())
        self.assertFalse(guard.pulse())

    def test_default_windows_resource_probe_or_optional_platform(self):
        stats = watch.Resources(self.root)
        stats.previous = (time.monotonic()-1, 0)
        data = stats.sample()
        self.assertGreater(data["free"], 0)
        self.assertGreaterEqual(data["cpu"], 0)
        if os.name == "nt":
            self.assertGreater(data["rss"], 0)
