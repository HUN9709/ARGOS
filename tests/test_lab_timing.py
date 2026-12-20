"""Offline acceptance checks for the 4.5.1 market observation clocks."""
from datetime import datetime, timedelta
import unittest

from app.argos_experiment import data, evaluate, experiment, learning, prepare
from app.argos_timing import moment


def delay(rows):
    for row in rows:
        row["collected"] = row["available"] = (
            datetime.fromisoformat(row["occurred"]) + timedelta(seconds=1)
        ).isoformat()


def counts(groups):
    return {period:sum(v["ready"] for day in days for frame in day[:-1]
                       for v in frame["views"].values()) for period, days in groups.items()}


class LabTiming(unittest.TestCase):
    def test_wait_is_applied_to_each_frequency_without_moving_candle(self):
        for streams in (("bars1",), ("bars5",), ("bars1","bars5")):
            with self.subTest(streams=streams):
                tape = data.generate()
                for session in tape["sessions"]:
                    for name in streams:
                        for bars in session[name].values():
                            delay(bars)
                instant, _ = prepare(tape)
                self.assertEqual(sum(counts(instant).values()), 0)
                later, gaps = prepare(tape, timing={"wait_ms":2000})
                self.assertEqual(counts(later), dict(train=432, validation=144, test=288))
                self.assertEqual(gaps, 0)
                first = later["train"][0][0]
                self.assertEqual(first["at"][11:19], "10:00:00")
                self.assertEqual(first["input_cutoff"][11:19], "10:00:02")
                self.assertEqual(first["views"]["005930"]["bars"][-1]["occurred"], first["at"])
                self.assertEqual(learning.train(later["train"], 7, epochs=1)["stats"]["transitions"],432)

    def test_one_optional_late_feed_preserves_other_five(self):
        tape = data.generate()
        for session in tape["sessions"]:
            delay(session["bars5"]["005930"])
        groups, _ = prepare(tape)
        self.assertEqual(counts(groups), dict(train=360, validation=120, test=240))
        models = learning.train(groups["train"], 7, epochs=1)
        self.assertEqual(models["stats"]["transitions"],360)
        self.assertEqual(models["stats"]["risk_transitions"],360)
        _, logs = evaluate(groups["test"], "H", 7, "test", models)
        self.assertTrue(all(not s["blocked"] and s["reward"] is not None for s in logs))
        self.assertTrue(any(r["qty"] for r in logs[0]["rows"]))
        for step in logs:
            self.assertEqual(step["missing"], ["005930"])
            row = next(r for r in step["rows"] if r["symbol"] == "005930")
            self.assertEqual(row["qty"], 0)

    def test_tied_cutoff_accepts_sequenced_bars_but_not_unsequenced_signals(self):
        tape = data.generate()
        for day in tape["sessions"]:
            for name in ("bars1", "bars5"):
                for bars in day[name].values():
                    for bar in bars:
                        bar["ingest_seq"] = 7
        groups, _ = prepare(tape, timing={"cutoff_seq":7})
        self.assertEqual(sum(counts(groups).values()),864)
        for period in ("validation","test"):
            for day in groups[period]:
                for frame in day[:-1]:
                    self.assertFalse(frame["signals"])
                    self.assertFalse(frame["llm"])
        groups, _ = prepare(tape, timing={"cutoff_seq":6})
        self.assertEqual(sum(counts(groups).values()),0)
        groups, _ = prepare(tape, timing={"cutoff_seq":6,"wait_ms":1})
        self.assertTrue(groups["test"][0][0]["signals"])

    def test_held_position_missing_stops_the_entire_account(self):
        tape = data.generate()
        day = tape["sessions"][-1]
        delay([b for b in day["bars5"]["005930"] if b["occurred"] == day["times"][1]])
        groups, _ = prepare(tape)
        _, logs = evaluate([groups["test"][-1]], "H", 7, "test", {})
        self.assertGreater(logs[0]["after"]["positions"]["005930"], 0)
        self.assertTrue(logs[1]["blocked"])
        self.assertEqual(logs[1]["missing_required"], ["005930"])
        self.assertFalse(any(r["qty"] for r in logs[1]["rows"]))
        for step in logs[:2]:
            self.assertIsNone(step["reward"])
            self.assertIsNone(step["next_id"])
        self.assertFalse(logs[2]["blocked"])

    def test_delay_scenario_has_reproducible_inputs_and_independent_ids(self):
        first = experiment("delay")
        summary = first["summary"]
        repeated = experiment("delay")["summary"]
        self.assertEqual(summary["input_fingerprint"], repeated["input_fingerprint"])
        self.assertNotEqual(summary["execution_id"], repeated["execution_id"])
        self.assertEqual(sum(x["ready"] for x in summary["observations"].values()),864)
        self.assertTrue(all(r["metrics"]["failures"] == 0 for r in summary["runs"]))
        step = first["logs"]["test-7-H"][0]
        self.assertEqual([step[k][11:19] for k in ("at","input_cutoff","decision_at","order_at")],
                         ["10:00:00","10:00:02","10:00:03","10:00:04"])
        self.assertEqual(sum(bool(r["qty"]) for r in step["rows"]),2)
        for steps in first["logs"].values():
            for step in steps:
                for row in step["rows"]:
                    if row["qty"]:
                        self.assertGreater(moment(row["filled_at"]), moment(step["order_at"]))
                        self.assertLess(moment(row["observed_at"]), moment(step["next_at"]))

    def test_reject_untracked_required_symbol(self):
        tape = data.generate()
        tape["sessions"][0]["required"] = ["999999"]
        with self.assertRaises(ValueError):
            prepare(tape)
