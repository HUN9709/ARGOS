"""Synthetic day generation, no-leak splits and final holdout checks."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
import unittest
from unittest.mock import patch

from app import argos_ledger46 as ledger, argos_studio as studio, argos_walk as walk


def schedule(**changes):
    kwargs = dict(days=84, train_days=24, validation_days=8, test_days=15,
                  holdout_days=20, gap_days=1, window="rolling")
    return walk.folds(**dict(kwargs, **changes))


class ScheduleTests(unittest.TestCase):
    def test_rolling_with_two_purges_and_disjoint_holdout(self):
        plan = schedule()
        self.assertTrue(walk.verify(json.loads(json.dumps(plan))))
        self.assertEqual(plan["folds"], [
            dict(train=[0, 24], validation=[25, 33], test=[34, 49]),
            dict(train=[15, 39], validation=[40, 48], test=[49, 64])])
        self.assertEqual(plan["final"], dict(train=[30, 54], validation=[55, 63], test=[64, 84]))
        self.assertEqual(plan["oos_days"], 30)

    def test_expanding_multiyear_keeps_short_last_test(self):
        plan = schedule(days=756, train_days=252, validation_days=42, test_days=63,
                        gap_days=3, holdout_days=126, window="expanding")
        splits = plan["folds"] + [plan["final"]]
        observed = []
        for split in splits:
            self.assertEqual(split["train"][0], 0)
            self.assertEqual(split["train"][1]+3, split["validation"][0])
            self.assertEqual(split["validation"][1]+3, split["test"][0])
            observed.extend(range(*split["test"]))
        self.assertEqual(observed, list(range(300, 756)))
        self.assertEqual(plan["folds"][-1]["test"], [615, 630])

    def test_zero_gap_still_excludes_target_session_from_training(self):
        plan = schedule(days=4, train_days=1, validation_days=1, gap_days=0, test_days=1,
                        holdout_days=1)
        self.assertEqual(plan["folds"], [dict(train=[0, 1], validation=[1, 2], test=[2, 3])])
        self.assertEqual(plan["final"]["test"], [3, 4])

    def test_invalid_settings_and_tampered_boundaries(self):
        for options in (dict(days=1261), dict(days=68), dict(train_days=True), dict(holdout_days=0),
                        dict(test_days=0), dict(window="random"), dict(gap_days=-1)):
            with self.subTest(changes=options), self.assertRaises(ValueError):
                schedule(**options)
        for name, span in (("train", [0, 43]), ("test", [34, 61]), ("validation", [44, 52])):
            plan = schedule()
            plan["folds"][1][name] = span
            with self.assertRaises(ValueError):
                walk.Sealed(plan, 7)


class SyntheticTapeTests(unittest.TestCase):
    def test_756_sessions_and_monthly_prefix(self):
        days = walk.dataset(756, 46)
        self.assertEqual((days[0][0]["at"][:10], days[-1][-1]["at"][:10]),
                         ("2022-01-03", "2024-11-25"))
        self.assertEqual(sum(len(day)-1 for day in days), 6048)
        self.assertEqual(days[:21], walk.dataset(21, 46))
        self.assertTrue(walk.verify_sessions(days[:21]))
        self.assertTrue(walk.verify_sessions(days[-21:]))
        self.assertNotEqual(walk.fingerprint(days[:21]), walk.fingerprint(walk.dataset(21, 47)))
        self.assertEqual(len({d[0]["at"][:10] for d in days}), 756)

    def test_clock_and_prices_in_each_view(self):
        sessions = walk.dataset(6, 19)
        for day in sessions:
            for current, following in zip(day, day[1:]):
                self.assertEqual(len(current["views"]), 3)
                self.assertEqual(current["candidates"], studio.baseline.rank(current["views"], 2))
                self.assertIsNotNone(studio.learning._frame(current))
                self.assertEqual(len(current["ticks"]), 3)
                for print_ in current["ticks"]:
                    bar = following["views"][print_["symbol"]]["bars"][-1]
                    self.assertEqual(bar["open"], print_["price"])
                    self.assertGreater(print_["ingest_seq"], current["cutoff_seq"])
                    self.assertGreater(print_["occurred"], current["order_at"])
            self.assertFalse(day[-1]["ticks"])

    def test_studio_training_and_both_ledger_policies(self):
        sessions = walk.dataset(10, 46)
        costs = dict(fee_bps=10, tax_bps=20, slippage_bps=5)
        bundle = studio.learning.train(sessions[:6], 7, epochs=2, **costs)
        self.assertEqual(bundle["stats"]["usable_pairs"], 48)
        self.assertEqual(bundle["stats"]["skipped"], 0)
        for strategy in ("rule", "trade_q", "risk_q"):
            report, events = studio._evaluate(sessions[6:], "test", strategy, 7, bundle, costs)
            self.assertEqual(report["failures"], 0)
            for policy in ("carry", "liquidate"):
                result = ledger.simulate(sessions[6:], events, policy, **costs)
                self.assertTrue(result["reconciled"])
                self.assertEqual(result["liquidation_failures"], 0)
                self.assertEqual(result["profit"], sum(d["profit"] for d in result["days"]))

    def test_modifying_future_observations_leaves_past_models_unchanged(self):
        sessions = walk.dataset(10, 46)
        past = walk.fingerprint(sessions[:6])
        later = walk.fingerprint(sessions[6:])
        fitted = studio.learning.train(sessions[:6], 19, epochs=1)
        sessions[-1][0]["ticks"][0]["price"] += 5000
        self.assertEqual(past, walk.fingerprint(sessions[:6]))
        self.assertNotEqual(later, walk.fingerprint(sessions[6:]))
        self.assertEqual(fitted, studio.learning.train(sessions[:6], 19, epochs=1))
        with self.assertRaises(ValueError):
            walk.verify_sessions(sessions[6:], later)

    def test_validation_rejects_gaps_late_bars_same_time_ticks_and_label_leaks(self):
        days = walk.dataset(3, 7)
        for change in ("gap", "bar", "tick", "label", "rank", "sequence"):
            altered = deepcopy(days)
            frame = altered[0][0]
            view = next(iter(frame["views"].values()))
            if change == "gap":
                del altered[1]
            elif change == "bar":
                view["minutes"][-1]["available"] = frame["order_at"]
            elif change == "tick":
                frame["ticks"][0]["occurred"] = frame["order_at"]
            elif change == "label":
                view["future"] = 123
            elif change == "sequence":
                view["bars"][0]["ingest_seq"] = frame["cutoff_seq"]+1
            else:
                frame["candidates"] = ["unknown"]
            with self.subTest(change=change), self.assertRaises(ValueError):
                walk.verify_sessions(altered)

    def test_invalid_seed_or_horizon(self):
        for days, seed in ((0, 7), (1, True), (2, -1), (1, walk.MAX_SEED+1), (walk.MAX_DAYS+1, 0)):
            with self.assertRaises(ValueError):
                walk.dataset(days, seed)


class SealedTests(unittest.TestCase):
    def setUp(self):
        self.plan = schedule(days=24, train_days=6, validation_days=2, test_days=5, holdout_days=4)
        self.book = walk.Sealed(self.plan, 46)

    def test_holdout_not_generated_until_open(self):
        with patch.object(walk, "_session", wraps=walk._session) as generate:
            for part in self.plan["folds"]:
                for span in part.values():
                    values = self.book.read(span)
                    self.assertEqual(self.book.fingerprint(span), walk.fingerprint(values))
            final = self.plan["final"]
            self.book.read(final["train"])
            self.book.read(final["validation"])
            self.assertEqual(generate.call_count, 20)
            for action in (self.book.read, self.book.fingerprint):
                with self.assertRaises(ValueError):
                    action(final["test"])
            self.assertEqual(generate.call_count, 20)
            days = self.book.open_final("1"*64)
            self.assertEqual(generate.call_count, 24)
            self.assertEqual(self.book.selection_id, "1"*64)
            self.assertEqual(self.book.fingerprint(final["test"]), walk.fingerprint(days))
            with self.assertRaises(ValueError):
                self.book.read(final["train"])
            with self.assertRaises(ValueError):
                self.book.open_final("2"*64)

    def test_replay_prefix_and_detached_views(self):
        earlier = self.book.read([0, 10])
        original = walk.fingerprint(earlier)
        earlier[-1][-1]["views"].clear()
        self.assertEqual(original, walk.fingerprint(self.book.read([0, 10])))
        self.book.replay_prefix()
        self.assertEqual(self.book.fingerprint([0, 10]), original)
        self.assertEqual(self.book.open_final("a"*64), walk.dataset(24, 46)[20:])

    def test_block_early_open_invalid_spans_and_invalid_selections(self):
        for span in ([-1, 2], [0, 0], [1, 21], [20, 24], [False, 1], [0, 2, 1]):
            with self.assertRaises(ValueError):
                self.book.read(span)
        self.book.fingerprint([0, 20])
        with self.assertRaises(ValueError):
            self.book.open_final("1"*64)
        self.book.read([0, 20])
        for selection in (None, "", "a"*63, "x"*64, True):
            with self.assertRaises(ValueError):
                self.book.open_final(selection)

    def test_concurrent_open_only_one_selection(self):
        self.book.replay_prefix()

        def attempt(key):
            try:
                return len(self.book.open_final(key))
            except ValueError:
                return 0

        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sorted(pool.map(attempt, ["a"*64, "b"*64])), [0, 4])
