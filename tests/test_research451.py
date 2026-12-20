"""Recorded signals and lab results must be usable without provider calls or history mutation."""
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import argos_research as research
from argos_compare import DEFAULT, sample_records
from argos_lab import Lab, LEGACY, _check, verify
from argos_replay import _digest, _serialize, UnsupportedHistory
from app.argos_samples import sample
from app.argos_timing import moment, schedule


def response(at, seq=None):
    values = iter(["09:59:58", at])
    raw = json.dumps(dict(eligible=True, score=.65, reason="합성 응답"))
    with patch.object(research.providers, "fetch_once", return_value=(raw, None)):
        return research.capture(sample_records(), "plant", "openai", send=True, ingest_seq=seq,
                                clock=lambda: "2026-12-17T" + next(values) + "+09:00")


def first(report):
    return next(row for row in report["frames"][0]["rows"] if row["symbol"] == "005930")


class SignalBoundaries(unittest.TestCase):
    def setUp(self):
        offline = patch.object(research.providers, "fetch_once", side_effect=AssertionError)
        offline.start()
        self.addCleanup(offline.stop)

    def test_before_and_after_the_close_and_fractional_clock(self):
        for at, qty in (("09:59:59", 10), ("10:00:00.020", 0), ("10:00:00.960", 0), ("10:00:01", 0)):
            item = response(at)
            self.assertEqual(item["observed_at"], "2026-12-17T" + at + "+09:00")
            for mode in ("sequential", "weighted"):
                report = research.historical(sample(), [item], dict(DEFAULT, mode=mode))
                self.assertEqual(first(report)["qty"], qty if mode == "sequential" else 0)
                self.assertEqual(first(report)["primary"] is None, qty == 0)
                self.assertEqual(research.verify_research(report), report["run_id"])
        with self.assertRaises(ValueError):
            response("09:59:57.999999")
        self.assertRegex(research.now(), r"\.\d{6}\+09:00$")

    def test_later_cutoff_moves_order_and_does_not_backdate_fill(self):
        times = dict(wait_ms=2000, compute_ms=1000, submit_ms=1000)
        report = research.historical(sample(), [response("10:00:00.960")], DEFAULT, timing=times)
        row = first(report)
        self.assertEqual((row["qty"], row["tick_id"]), (8, "005930-tick-4"))
        self.assertGreater(moment(row["filled_at"]), moment(report["frames"][0]["order_at"]))
        research.verify_research(report)

    def test_post_cutoff_summary_cannot_leak_back_into_prior_decisions(self):
        # Model a derived news summary with an early event and late publication.
        # The future chat store is not required to test the market input boundary.
        original = next(e for e in sample_records() if e["event_id"] == "plant")
        source = dict(original, id="post-close", kind="news", title="사후 요약 표본",
                      available="2026-12-17T10:00:00.020+09:00")
        clocks = iter([source["available"], "2026-12-17T10:00:00.960+09:00"])
        raw = json.dumps(dict(eligible=True, score=.65, reason="합성 응답"))
        with patch.object(research.providers, "fetch_once", return_value=(raw, None)):
            item = research.capture([source], "plant", "openai", send=True, clock=lambda:next(clocks))
        report = research.historical(sample(), [item], DEFAULT)
        self.assertNotIn(source["title"], _serialize(report["frames"][0]))
        self.assertNotIn("post-close", _serialize(report["frames"][0]))
        self.assertIsNone(first(report)["primary"])
        self.assertIn(source["title"], _serialize(report["frames"][1]))
        self.assertEqual(first(report)["qty"], 0)

    def test_tied_sequence_is_local_to_the_cutoff(self):
        for seq, qty in ((None, 0), (10, 10), (11, 10), (12, 0)):
            item = response("10:00:00.960", seq)
            report = research.historical(sample(), [item], DEFAULT, timing=dict(wait_ms=960, cutoff_seq=11))
            self.assertEqual(first(report)["qty"], qty)

    def test_v1_is_not_admitted_in_the_ambiguous_second(self):
        old = response("10:00:00")
        old.pop("checksum")
        old.pop("ingest_seq")
        old["source"] = "capture.v1"
        before = deepcopy(old)
        self.assertFalse(research.inspect_record(old)["checksum"])
        for wait in (0, 960, 999):
            report = research.historical(sample(), [old], DEFAULT, timing=dict(wait_ms=wait))
            self.assertIsNone(first(report)["primary"])
            self.assertTrue(report["frames"][0]["time_exclusions"])
        later = research.historical(sample(), [old], DEFAULT, timing=dict(wait_ms=1000))
        self.assertIsNotNone(first(later)["primary"])
        self.assertEqual(old, before)

    def test_pinned_recipe_can_be_read_without_a_current_provider(self):
        item = response("09:59:59")
        report = research.historical(sample(), [item], DEFAULT)
        before = deepcopy(report)
        for field in ("model", "prompt_id", "calibration_id"):
            recipe = dict(item["recipe"], **{field:"replacement"})
            with patch.object(research.providers, "recipe", return_value=recipe):
                self.assertEqual(research.inspect_record(report)["recipe"], item["recipe"])
                with self.assertRaises(UnsupportedHistory):
                    research.verify_research(report)
        self.assertEqual(report, before)
        item["signal"]["score"] = .81
        for archive in (item, report):
            with self.assertRaises(ValueError):
                research.inspect_record(archive)

    def test_clock_validation(self):
        at = "2026-12-17T10:00:00+09:00"
        for bad in ({"compute_ms":1.5}, {"wait_ms":-1}, {"submit_ms":True}, {"cutoff_seq":-1},
                    {"wait_ms":299999, "compute_ms":1}, {"cutoff_seq":2**53}, {"typo":0}):
            with self.assertRaises(ValueError):
                schedule(at, bad)
        for bad in ("10:00:00.0000001", "10:00:00.960", "10:01:00"):
            with self.assertRaises(ValueError):
                schedule(at.replace("10:00:00", bad))


class StoredLab(unittest.TestCase):
    def test_read_only_v1_history_and_corrupt_export(self):
        with TemporaryDirectory() as folder:
            db = Path(folder)/"paper"
            worker = Lab(db)
            summary = dict(version=LEGACY, run_id="d"*32, data_digest=_digest({}),
                           model_digest=_digest({}), seeds=[7,19,43])
            payload = dict(summary=summary, dataset={}, checkpoints={})
            payload["checksum"] = _digest(payload)
            _check(payload)
            data = _serialize(payload).encode()
            worker._write("normal", summary, data)
            before = worker.path.read_bytes()
            with patch("argos_lab.experiment", side_effect=AssertionError):
                self.assertEqual(worker.recent(), [summary["run_id"]])
                self.assertEqual(worker.read_summary(summary["run_id"]), summary)
                self.assertEqual(worker.export(summary["run_id"]), data)
                with self.assertRaises(UnsupportedHistory):
                    verify(payload)
            self.assertEqual(before, worker.path.read_bytes())
            with self.assertRaises(ValueError):
                _check(dict(payload, dataset={"damaged":True}))
            self.assertFalse(db.exists())
