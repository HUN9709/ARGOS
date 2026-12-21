"""Independent walk-forward export replay, including re-fitting before final evaluation."""
from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from app import argos_forward as forward
from argos_replay import _digest, _serialize
from tools import verify_forward as verifier


class ExportReplayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        config = dict(forward.DEFAULT, days=24, train_days=6, validation_days=2, test_days=5,
                      gap_days=1, holdout_days=4, window="rolling")
        record = dict(kind="register", label="검증용", id="a"*32, registered_at="2026-12-20T12:30:45+09:00",
                      config=config, plan=forward.plan(config))
        cls.walk = forward.experiment(dict(phase="walk", run_id="b"*32, registration=record), lambda *_: None)
        cls.final = forward.experiment(dict(phase="final", run_id="c"*32, registration=record,
                                            selection=cls.walk["selection"],
                                            selection_id=cls.walk["report"]["selection_id"]),
                                       lambda *_: None)

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.root / "순차 검증.json"

    def store(self, archive):
        self.path.write_text(_serialize(archive), encoding="utf-8")
        return self.path

    def test_walk_recomputed_and_export_unmodified(self):
        self.store(self.walk)
        original = self.path.read_bytes()
        report = verifier.verify(self.path)
        self.assertEqual(report, self.walk["report"])
        self.assertEqual(report["days"], 10)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(list(self.root.iterdir()), [self.path])

    def test_final_retrains_all_seeds_before_comparison(self):
        with patch.object(forward.learning, "train", wraps=forward.learning.train) as train:
            report = verifier.verify(self.store(self.final))
        self.assertEqual(report, self.final["report"])
        self.assertEqual(train.call_count, 3)
        self.assertEqual([call.args[1] for call in train.call_args_list], list(forward.SEEDS))
        self.assertEqual(report["days"], 4)

    def test_even_a_rehashed_selection_is_rejected_before_final_evaluation(self):
        data = deepcopy(self.final)
        version = data["selection"]["frozen"]["versions"]["7"]
        model = version["bundle"]["model"]
        key = next(iter(model["q"]))
        model["q"][key]["keep"] += 1
        model["digest"] = forward.learning._digest(model)
        version["model_id"] = _digest(version["bundle"])
        data["report"]["selection_id"] = _digest(data["selection"])
        with patch.object(forward, "experiment", side_effect=AssertionError), self.assertRaises(ValueError):
            verifier.verify(self.store(data))

    def test_modified_decisions_balances_and_metrics_fail_replay(self):
        for change in ("trace", "balance", "statistics"):
            data = deepcopy(self.final)
            if change == "trace":
                data["report"]["trace"].clear()
            elif change == "balance":
                data["evidence"][0]["accounts"][0]["days"][0]["profit"] += 1
            else:
                data["statistics"]["days"] += 1
            with self.subTest(change=change), self.assertRaises(ValueError):
                verifier.verify(self.store(data))

    def test_invalid_registration_settings_and_partial_runs_refused_before_training(self):
        for change in ("extra", "config", "plan", "time", "seed", "phase", "order"):
            data = deepcopy(self.final)
            record = data["registration"]
            if change == "extra":
                record["dataset"] = "not-a-file"
            elif change == "config":
                record["config"]["callback"] = "untrusted"
            elif change == "plan":
                record["plan"]["schedule"]["final"]["test"][0] -= 1
            elif change == "time":
                record["registered_at"] = "2026-12-20"
            elif change == "seed":
                del data["report"]["rows"][0]
            elif change == "phase":
                data["report"]["phase"] = "unknown"
            else:
                data["order_enabled"] = True
            with self.subTest(change=change), patch.object(forward, "_fit", side_effect=AssertionError):
                with self.assertRaises(ValueError):
                    verifier.verify(self.store(data))

    def test_input_limit_and_invalid_json(self):
        self.assertEqual(verifier.MAX_BYTES, 96*1024*1024)
        self.store(self.final)
        with patch.object(verifier, "MAX_BYTES", self.path.stat().st_size-1), self.assertRaises(ValueError):
            verifier.verify(self.path)
        for path in (self.root / "absent", self.root):
            with self.assertRaises(ValueError):
                verifier.verify(path)
        for text in ('{"a":1,"a":2}', "NaN", "Infinity", "1e9999", "[[[", "null", "[]" ):
            self.path.write_text(text, encoding="utf-8")
            with self.subTest(text=text), self.assertRaises(ValueError):
                verifier.verify(self.path)
        self.path.write_bytes(b"\xff")
        with self.assertRaises(ValueError):
            verifier.verify(self.path)

    def test_cli_from_outside_checkout_with_no_payload_echo(self):
        command = [sys.executable, "-B", str(Path(verifier.__file__).resolve()), str(self.path)]
        self.store(self.final)
        good = subprocess.run(command, cwd=self.root, capture_output=True, timeout=60)
        self.assertEqual(good.returncode, 0, good.stderr)
        self.assertNotIn(self.final["report"]["selection_id"].encode(), good.stdout)
        self.path.write_text(json.dumps({"ignored": "do-not-echo-this"}), encoding="utf-8")
        bad = subprocess.run(command, cwd=self.root, capture_output=True, timeout=60)
        self.assertEqual(bad.returncode, 2)
        self.assertNotIn(b"do-not-echo-this", bad.stdout+bad.stderr)

    def test_benchmark_cli_emits_verified_summary_only(self):
        command = [sys.executable, "-B", str(Path(verifier.__file__).resolve()), str(self.path), "--benchmark"]
        self.store(self.final)
        good = subprocess.run(command, cwd=self.root, capture_output=True, timeout=60)
        self.assertEqual(good.returncode, 0, good.stderr)
        table = json.loads(good.stdout)
        self.assertEqual((table["phase"], table["source"], table["days"]), ("final", "synthetic", 4))
        self.assertEqual(table["config"], self.final["registration"]["config"])
        self.assertEqual(len(table["rows"]), 6)
        self.assertNotIn("selection", table)
        changed = deepcopy(self.final)
        changed["report"]["rows"][0]["return_pct"] += 1
        self.store(changed)
        failed = subprocess.run(command, cwd=self.root, capture_output=True, timeout=60)
        self.assertEqual((failed.returncode, failed.stdout), (2,b""))

    def test_compare_uses_paired_seed_differences_and_does_not_rank(self):
        from app.argos_benchmark import compare
        report = deepcopy(self.final["report"])
        rows = {(r["strategy"], r["seed"]): r for r in report["rows"]}
        for seed, held, rule in zip(forward.SEEDS, [0, 5, 12], [6, 4, 10]):
            rows["hold", seed]["return_pct"] = held
            rows["rule", seed]["return_pct"] = rule
        report["rows"].reverse()
        before = deepcopy(report)
        data = compare(report, self.final["registration"])
        self.assertEqual(before, report)
        self.assertEqual([r["strategy"] for r in data["rows"]], ["cash", *forward.STRATEGIES])
        cash, hold, rule = data["rows"][:3]
        self.assertEqual(cash["excess_hold_pp"], -5)
        self.assertEqual(hold["excess_hold_pp"], 0)
        self.assertEqual(rule["return_pct"], 6)
        self.assertEqual(rule["excess_hold_pp"], -1)
        self.assertEqual((rule["low_pct"],rule["high_pct"]), (4,10))

    def test_reject_changed_conditions_before_exposing_table(self):
        for field in ("costs", "date", "latency_ms", "initial", "policy", "equity", "duplicate", "dataset"):
            data = deepcopy(self.final)
            account = data["evidence"][0]["accounts"][0]
            if field == "costs":
                account["costs"]["fee_bps"] += 1
            elif field == "date":
                account["days"][0]["day"] = "2001-01-01"
            elif field == "equity":
                account["days"][0]["equity"] += 1
            elif field == "duplicate":
                data["report"]["rows"][1] = data["report"]["rows"][0]
            elif field == "dataset":
                data["report"]["dataset"] = "kiwoom_mock"
            elif field == "policy":
                account["policy"] = "liquidate"
            else:
                account[field] += 1
            with self.subTest(field=field), patch.object(forward,"_fit",side_effect=AssertionError):
                with self.assertRaises(ValueError):
                    verifier.verify(self.store(data), benchmark=True)
