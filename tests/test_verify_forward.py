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
