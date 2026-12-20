"""Independent verification of a saved research result and its full historical CSV."""
from copy import deepcopy
import csv
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from app import argos_forward as forward, argos_history as history
from app import argos_history_store as store, argos_history_tape as tape
from argos_replay import _digest, _serialize
from tools import verify_forward as verifier


class HistoryReplayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        rows = tape.demo_rows(25)
        del rows[165]  # A partial session is present in the snapshot but excluded from learning.
        rows[0]["volume"] = 0
        rows.append(dict(rows[-1], time="11:00"))
        cls.rows = rows
        data = tape.prepare(rows, symbols=list(tape.DEMO_SYMBOLS),
                            start=rows[0]["date"], end=rows[-1]["date"])
        market = dict(id="d"*32, source="csv", basis="raw", interval="1m",
                      symbols=data["symbols"], start=data["start"], end=data["end"],
                      version=tape.VERSION, dates=data["dates"], day_digests=data["day_digests"],
                      snapshot=store.snapshot_digest(rows), execution=data["execution"],
                      skipped_days=1, zero_minutes=1)
        cfg = dict(forward.DEFAULT, days=24, train_days=6, validation_days=2, test_days=5,
                   gap_days=1, holdout_days=4, window="rolling")
        record = dict(kind="register", id="a"*32, registered_at="2026-12-20T12:30:45+09:00",
                      label="저장 분봉 검증", config=cfg, plan=forward.plan(cfg, market=market))
        cls.walk = forward.experiment(dict(phase="walk", run_id="b"*32, registration=record,
                                           rows=history.subset(rows, market, 20)), lambda *_: None)
        cls.final = forward.experiment(dict(phase="final", run_id="c"*32, registration=record,
                                            rows=history.subset(rows, market, 24),
                                            selection=cls.walk["selection"],
                                            selection_id=cls.walk["report"]["selection_id"]),
                                       lambda *_: None)

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.report = self.root / "저장 검증.json"
        self.csv = self.root / "원본 시세.csv"
        self.save(self.final)
        self.write_csv(self.rows)

    def save(self, result):
        self.report.write_text(_serialize(result), encoding="utf-8")

    def write_csv(self, rows):
        with self.csv.open("w", newline="", encoding="utf-8-sig") as output:
            writer = csv.DictWriter(output, store.FIELDS)
            writer.writeheader()
            writer.writerows(rows)

    def test_walk_replays_with_prefix_only_and_preserves_files(self):
        self.save(self.walk)
        self.write_csv(reversed(self.rows))
        original = [p.read_bytes() for p in (self.report, self.csv)]
        with patch.object(forward, "experiment", wraps=forward.experiment) as replay:
            report = verifier.verify(self.report, csv_path=self.csv)
        self.assertEqual(report, self.walk["report"])
        rows = replay.call_args.args[0]["rows"]
        self.assertEqual(len(rows), 20*55*3)
        market = self.walk["registration"]["plan"]["market"]
        self.assertEqual(sorted({r["date"] for r in rows}), market["dates"][:20])
        self.assertEqual(original, [p.read_bytes() for p in (self.report, self.csv)])

    def test_final_refits_from_prefix_then_admits_full_history(self):
        with patch.object(history, "book_for", wraps=history.book_for) as build:
            report = verifier.verify(self.report, self.csv)
        self.assertEqual(report, self.final["report"])
        self.assertEqual([len(call.args[2]) for call in build.call_args_list], [20*55*3, 24*55*3])

    def test_missing_wrong_duplicate_or_oversized_csv_blocked_before_fit(self):
        with patch.object(forward, "_fit", side_effect=AssertionError):
            with self.assertRaises(ValueError):
                verifier.verify(self.report)
            with patch.object(verifier, "MAX_CSV_BYTES", 100), self.assertRaises(ValueError):
                verifier.verify(self.report, self.csv)
            for rows in (self.rows[:-1], self.rows + [self.rows[0]],
                         [dict(self.rows[0], volume=999)] + self.rows[1:]):
                self.write_csv(rows)
                with self.assertRaises(ValueError):
                    verifier.verify(self.report, self.csv)

    def test_tampered_frozen_scale_even_if_self_consistent(self):
        forged = deepcopy(self.final)
        versions = forged["selection"]["frozen"]["versions"]
        control = versions["7"]["calibration"]
        control["scale_bps"] = 10000 if control["scale_bps"] == 0 else 0
        forged["evidence"][0]["versions"] = deepcopy(versions)
        forged["report"]["selection_id"] = _digest(forged["selection"])
        self.save(forged)
        with patch.object(forward, "experiment", side_effect=AssertionError), self.assertRaises(ValueError):
            verifier.verify(self.report, self.csv)

    def test_cli_csv_success_and_failure_without_csv(self):
        cmd = [sys.executable, "-B", str(Path(verifier.__file__).resolve()), str(self.report)]
        good = subprocess.run([*cmd, "--csv", str(self.csv)], cwd=self.root, capture_output=True, timeout=60)
        self.assertEqual(good.returncode, 0, good.stderr)
        bad = subprocess.run(cmd, cwd=self.root, capture_output=True, timeout=60)
        self.assertEqual(bad.returncode, 2)
        self.assertNotIn(b"Traceback", bad.stderr)
