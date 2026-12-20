"""4.5.1 — causal replay, durable per-execution identity and read-only v1 compatibility."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import argos_compare as comparison
import argos_replay as replay


ROOT = Path(__file__).resolve().parents[1]
DELAY = dict(wait_ms=2000, compute_ms=1000, submit_ms=1000)


def samsung(report):
    return next(row for row in report["frames"][0]["rows"] if row["symbol"] == "005930")


def cli(script, *args):
    return subprocess.run([sys.executable, "-B", ROOT/script, *args], capture_output=True, timeout=15)


class ReplayClock(unittest.TestCase):
    def test_delayed_close_cannot_fill_during_computation_or_at_order_boundary(self):
        market = replay.sample()
        events = {e["id"]:e for e in market["events"]}
        def at(second):
            return f'2026-12-17T10:00:0{second}+09:00'
        events["005930-bar-1"].update(collected=at(1), available=at(1))
        self.assertFalse(samsung(replay.simulate(market))["ready"])
        for tick in (at(3), at(4)):
            events["005930-tick-3"].update(occurred=tick, collected=tick, available=tick)
            report = replay.simulate(market, timing=DELAY)
            frame = report["frames"][0]
            self.assertEqual([frame[k] for k in ("at", "input_cutoff", "decision_at", "order_at")],
                             [at(0), at(2), at(3), at(4)])
            row = samsung(report)
            self.assertTrue(row["ready"])
            self.assertNotIn("005930-tick-3", row["ticks"])
            self.assertEqual((row["tick_id"], row["qty"]), ("005930-tick-4", 8))
            replay.verify_replay(report)

    def test_same_second_ingestion_order_controls_inclusion(self):
        market = replay.sample()
        bar = next(e for e in market["events"] if e["id"] == "005930-bar-1")
        for seq, ready in ((None, False), (11, True), (12, True), (13, False)):
            if seq is not None:
                bar.update(ingest_seq=seq)
            report = replay.simulate(market, timing=dict(cutoff_seq=12))
            self.assertEqual(samsung(report)["ready"], ready)

    def test_derived_signal_and_trade_clocks_survive_recalculation(self):
        cfg = dict(wait_ms=960, compute_ms=100, submit_ms=100)
        report = comparison.compare(comparison.DEFAULT, 1, timing=cfg)
        row, frame = samsung(report), report["frames"][0]
        self.assertEqual(row["trade"]["as_of"], frame["input_cutoff"])
        self.assertEqual(row["trade"]["available_at"], frame["decision_at"])
        self.assertEqual(row["tick_id"], "005930-tick-4")
        comparison.verify_report(report)
        self.assertNotEqual(report["input_fingerprint"],
                            comparison.compare(comparison.DEFAULT, 1)["input_fingerprint"])

    def test_cli_with_partial_timing_uses_persisted_policy_only(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/"result.json"
            self.assertEqual(cli("argos_replay.py", "--wait-ms", "1200", "--output", path).returncode, 0)
            self.assertEqual(json.loads(path.read_bytes())["timing"]["wait_ms"], 1200)
            self.assertEqual(cli("argos_replay.py", "--verify", path).returncode, 0)
            self.assertNotEqual(cli("argos_replay.py", "--verify", path, "--wait-ms", "0").returncode, 0)


class RunHistory(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Path(folder.name)/"fixture"
        self.replays = self.db.with_suffix(".replay.sqlite3")
        self.models = self.db.with_suffix(".models.sqlite3")
        no_calls = patch.object(comparison.providers, "fetch_once", side_effect=AssertionError)
        no_calls.start()
        self.addCleanup(no_calls.stop)

    def test_old_replay_is_readable_before_and_after_adding_repeated_runs(self):
        old = replay.simulate(replay.sample(), scenario="normal", interests=replay.INTERESTS, legacy=True)
        with closing(sqlite3.connect(self.replays)) as conn, conn:
            conn.execute("CREATE TABLE runs (id TEXT PRIMARY KEY, report TEXT NOT NULL)")
            conn.execute("INSERT INTO runs VALUES (?,?)", (old["run_id"], json.dumps(old)))
        before = self.replays.read_bytes()
        self.assertEqual(replay.read_execution(self.replays, old["run_id"]), old)
        self.assertEqual(before, self.replays.read_bytes())
        first, second = replay.replay(db=self.db), replay.replay(db=self.db)
        self.assertNotEqual(first["execution_id"], second["execution_id"])
        self.assertEqual(first["input_fingerprint"], second["input_fingerprint"])
        self.assertEqual(replay.read_execution(self.replays, old["run_id"]), old)
        for report in (first, second):
            self.assertEqual(replay.read_execution(self.replays, report["execution_id"]), report)
        part = cli("argos_replay.py", "--archive", self.replays, "--execution-id", second["execution_id"],
                   "--decision-id", "p2-1000-005930")
        self.assertEqual(json.loads(part.stdout)["row"], samsung(second))
        with closing(sqlite3.connect(self.replays)) as conn, conn:
            conn.execute("UPDATE executions SET checksum='' WHERE execution_id=?", (first["execution_id"],))
        with self.assertRaises(ValueError):
            replay.read_execution(self.replays, first["execution_id"])
        self.assertEqual(replay.read_execution(self.replays, second["execution_id"]), second)
        self.assertFalse(self.db.exists())

    def test_preview_decision_lookup_distinguishes_weights_and_identical_repeats(self):
        with closing(comparison.Comparisons(self.db)) as store:
            original = store.request()
            previews = [store.request(dict(comparison.DEFAULT, mode="weighted", weight=w, version=1,
                                          action="preview", scenario="normal"))["report"]
                        for w in (20, 30, 20)]
            self.assertEqual(original, store.request())
        self.assertEqual(len({p["execution_id"] for p in previews}), 3)
        self.assertEqual(previews[0]["input_fingerprint"], previews[2]["input_fingerprint"])
        self.assertNotEqual(previews[0]["input_fingerprint"], previews[1]["input_fingerprint"])
        before = self.models.read_bytes()
        for p, qty in zip(previews, (10, 0, 10)):
            found, status = comparison.read_execution(self.models, p["execution_id"])
            self.assertTrue(status["recalculable"])
            self.assertEqual(p, found)
            result = cli("argos_compare.py", "--archive", self.models, "--execution-id", p["execution_id"],
                         "--decision-id", "p3-1000-005930")
            picked = json.loads(result.stdout)
            self.assertEqual(picked["execution_id"], p["execution_id"])
            self.assertEqual(picked["row"]["qty"], qty)
        self.assertEqual(before, self.models.read_bytes())
        with closing(sqlite3.connect(self.models)) as conn, conn:
            conn.execute("UPDATE previews SET checksum=''")
        with self.assertRaises(ValueError):
            comparison.read_execution(self.models, previews[0]["execution_id"])

    def test_old_recipe_keeps_exact_report_and_blocks_restore_after_provider_drift(self):
        old = comparison.compare(comparison.DEFAULT, 1, legacy=True)
        with closing(comparison.Comparisons(self.db)) as store:
            with store._open() as conn:
                store._append(conn, comparison.DEFAULT, "initial", [], old)
            before = self.models.read_bytes()
            initial = store.request()
            self.assertEqual(initial["report"], old)
            self.assertTrue(initial["history_status"]["recalculable"])
            with patch.object(comparison.providers, "PROMPT_ID", "different.p2"):
                stale = store.request()
                self.assertFalse(stale["history_status"]["recalculable"])
                self.assertIn("재계산 불가", stale["history_status"]["reason"])
                self.assertEqual(stale["report"], old)
                self.assertEqual(before, self.models.read_bytes())
                with self.assertRaises(replay.UnsupportedHistory):
                    comparison.verify_report(old)
                updated = store.request(dict(comparison.DEFAULT, action="apply", version=1, scenario="normal"))
                self.assertFalse(updated["can_rollback"])
                self.assertEqual(updated["report"]["version"], comparison.VERSION)
                with self.assertRaises(replay.UnsupportedHistory):
                    store.request(dict(comparison.DEFAULT, action="rollback", version=2, scenario="normal"))
                self.assertEqual(comparison.read_execution(self.models, old["run_id"])[0], old)
                old["final"]["cash"] += 1
                with store.db:
                    store.db.execute("UPDATE revisions SET report=? WHERE version=1", (json.dumps(old),))
                with self.assertRaises(sqlite3.DatabaseError):
                    comparison.read_execution(self.models, old["run_id"])
                self.assertEqual(store.request(), updated)

    def test_unknown_formats_and_missing_ids_cannot_be_verified(self):
        for report, verify in ((replay.replay(), replay.verify_replay),
                               (comparison.compare(comparison.DEFAULT, 1), comparison.verify_report)):
            with self.assertRaises(replay.UnsupportedHistory):
                verify(dict(report, version="future.v9"))
            report.pop("execution_id")
            with self.assertRaises(ValueError):
                verify(report)
