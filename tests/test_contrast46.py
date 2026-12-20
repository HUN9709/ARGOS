"""Offline 4.6 factorial diagnostic. All models and observations are synthetic."""
from copy import deepcopy
import json
from statistics import fmean
import unittest
from unittest.mock import patch

from app import argos_cohort46 as sampling
from app import argos_contrast46 as contrast
from app import argos_ledger46 as ledger
from app import argos_studio as studio


class ContrastTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.groups = studio._synthetic()
        cls.config = dict(source="synthetic", run_ids=[], epochs=12, fee_bps=10, tax_bps=20,
                          slippage_bps=5)
        cls.original = studio._experiment(cls.config, cls.groups, lambda *_: None)
        cls.cohort = sampling.analyze(cls.groups)
        cls.input_id = studio._digest([cls.groups, cls.original, cls.cohort])
        cls.carry = contrast.analyze(cls.groups, cls.original, cls.cohort, "carry")
        cls.liquidate = contrast.analyze(cls.groups, cls.original, cls.cohort, "liquidate")

    def unavailable(self, groups, baseline, cohort):
        result = contrast.analyze(groups, baseline, cohort, "carry")
        self.assertIsNone(result["interaction_bps"])
        self.assertTrue(result["reason"])
        return result

    def test_same_count_without_overlap_or_filling_quiet_frames(self):
        result = self.carry
        self.assertEqual(len(result["pairs"]), 72)
        frames = {f["at"]: f for p in ("validation", "test") for day in self.groups[p] for f in day[:-1]}
        self.assertTrue(any(not p["candidates"] for p in result["pairs"]))
        self.assertTrue(any(0 < len(p["controls"]) < len(p["pool"]) for p in result["pairs"]))
        for pair in result["pairs"]:
            self.assertEqual(pair["candidates"], frames[pair["at"]]["candidates"])
            self.assertEqual(len(pair["candidates"]), len(set(pair["controls"])))
            self.assertFalse(set(pair["controls"]).intersection(pair["candidates"]))
            self.assertTrue(set(pair["controls"]) <= set(pair["pool"]))
            self.assertTrue(all(0 < pair["probabilities"][s] <= 1 for s in pair["controls"]))
        self.assertFalse(any(r["order_enabled"] for r in self.cohort["rows"]))
        self.assertFalse(result["external_requests"] or result["order_enabled"])

    def test_paired_returns_keep_no_trade_seeds(self):
        for result in (self.carry, self.liquidate):
            self.assertEqual(result["reason"], "")
            self.assertEqual(len(result["rows"]), 24)
            self.assertEqual(len(result["daily"]), 9)
            self.assertEqual(len(result["totals"]), 6)
            interactions = []
            for seed in studio.SEEDS:
                rows = {r["cell"]: r for r in result["rows"]
                        if r["period"] == "test" and r["seed"] == seed}
                self.assertEqual(set(rows), set("ABCD"))
                a, b, c, d = [rows[cell]["profit"] for cell in "ABCD"]
                interactions.append((d - b - c + a) * 10000 / studio.INITIAL)
                for i, day in enumerate(rows["A"]["days"]):
                    actual = next(r for r in result["daily"] if r["seed"] == seed and r["day"] == day["day"])
                    values = [rows[cell]["days"][i]["return_pct"] for cell in "ABCD"]
                    a, b, c, d = values
                    self.assertAlmostEqual(actual["interaction_bps"], (d - b - c + a) * 100)
            self.assertAlmostEqual(result["interaction_bps"], fmean(interactions))
            self.assertTrue(any(not r["fills"] for r in result["rows"] if r["period"] == "test"))

    def test_original_cells_match_independent_ledger(self):
        for strategy, cell in (("rule", "A"), ("trade_q", "C")):
            log = self.original["logs"][f"test-7-{strategy}"]
            expected = ledger.simulate(self.groups["test"], log, "carry", initial=studio.INITIAL)
            row = next(r for r in self.carry["rows"] if r["period"] == "test"
                       and r["cell"] == cell and r["seed"] == 7)
            for key in ("profit", "fee", "tax", "slippage", "fills", "avg_invested_pct", "gap_krw"):
                self.assertEqual(row[key], expected[key])

    def test_ledger_policy_changes_exposure_only_after_intents_are_frozen(self):
        self.assertEqual(self.carry["pairs"], self.liquidate["pairs"])
        self.assertNotEqual(self.carry["interaction_bps"], self.liquidate["interaction_bps"])
        self.assertTrue(any(r["gap_krw"] for r in self.carry["rows"]))
        self.assertTrue(all(not r["gap_krw"] for r in self.liquidate["rows"]))
        self.assertEqual([r["intents_id"] for r in self.carry["rows"]],
                         [r["intents_id"] for r in self.liquidate["rows"]])

    def test_repeatable_without_retraining_or_mutating_inputs(self):
        with patch.object(studio.learning, "train", side_effect=AssertionError):
            again = contrast.analyze(self.groups, self.original, self.cohort, "carry")
        self.assertEqual(again, json.loads(json.dumps(self.carry, allow_nan=False)))
        self.assertEqual(self.input_id, studio._digest([self.groups, self.original, self.cohort]))

    def test_known_latency_does_not_resample_after_the_fact(self):
        result = contrast.analyze(self.groups, self.original, self.cohort, "carry",
                                  latency_ms=10_000, impact_bps=12)
        self.assertEqual(result["pairs"], self.carry["pairs"])
        self.assertEqual(result["interaction_bps"], 0)
        self.assertFalse(any(r["fills"] for r in result["rows"]))
        self.assertTrue(any(r["rejected"].get("unfilled") for r in result["rows"]))

    def test_no_claim_for_unknown_source_or_inadequate_capacity(self):
        archive = dict(self.cohort, summary=dict(self.cohort["summary"], source="archive"))
        insufficient = sampling.analyze(self.groups, capacity=3)
        for sample in (archive, insufficient):
            result = self.unavailable(self.groups, self.original, sample)
            self.assertFalse(result["rows"])

    def test_missing_selected_tick_and_restart_are_not_replaced(self):
        pair = next(p for p in self.carry["pairs"] if p["period"] == "test" and len(p["controls"]) == 1)
        code = pair["controls"][0]
        for restart in (False, True):
            groups = deepcopy(self.groups)
            frame = next(f for day in groups["test"] for f in day if f["at"] == pair["at"])
            if restart:
                frame["restarted"] = [code]
            else:
                frame["ticks"] = [t for t in frame["ticks"] if t["symbol"] != code]
            sample = sampling.analyze(groups)
            result = self.unavailable(groups, self.original, sample)
            self.assertEqual(result["reason"], sample["summary"]["reason"])
            self.assertFalse(result["rows"])

    def test_candidate_control_shortage_and_empty_split(self):
        frame = next(f for f in self.groups["test"][0][:-1] if len(f["candidates"]) == 2)
        rows = deepcopy([r for r in self.cohort["rows"] if r["at"] == frame["at"]])
        next(r for r in rows if r["role"] == "control")["role"] = "rejected"
        with self.assertRaises(ValueError):
            contrast._match(frame, rows, 7)
        groups = deepcopy(self.groups)
        for day in groups["test"]:
            for f in day:
                f["candidates"] = []
        with self.assertRaises(ValueError):
            contrast._panels(groups, sampling.analyze(groups))

    def test_missing_seed_modified_model_and_replaced_controls_are_refused(self):
        incomplete = deepcopy(self.original)
        del incomplete["logs"]["test-19-trade_q"]
        modified = deepcopy(self.original)
        modified["models"]["7"]["model"]["seed"] = 42
        altered = deepcopy(self.cohort)
        next(r for r in altered["rows"] if r["role"] == "control")["received"] = False
        for baseline, cohort in ((incomplete, self.cohort), (modified, self.cohort),
                                 (self.original, altered)):
            self.unavailable(self.groups, baseline, cohort)

    def test_later_partial_liquidation_blocks_aggregate_without_changing_previous_period(self):
        changed = deepcopy(self.groups)
        for tick in changed["test"][-1][-2]["ticks"]:
            tick["volume"] = 1
        replay = dict(input_id=studio._digest([studio.VERSION, "synthetic", changed]),
                      model_id=self.original["report"]["model_id"], models=self.original["models"])
        baseline = studio._experiment(self.config, changed, lambda *_: None, replay)
        result = contrast.analyze(changed, baseline, sampling.analyze(changed), "liquidate")
        self.assertIsNone(result["interaction_bps"])
        self.assertIn("청산", result["reason"])
        self.assertTrue(any(r["liquidation_failures"] for r in result["rows"]))
        self.assertEqual(result["pairs"], self.liquidate["pairs"])
        self.assertEqual([r for r in result["rows"] if r["period"] == "validation"],
                         [r for r in self.liquidate["rows"] if r["period"] == "validation"])

    def test_unselected_increase_and_failed_inference_cannot_enter_ledger(self):
        for change in (dict(approved_bps=1000, intent="target"), dict(error=True)):
            events = deepcopy(self.original["logs"]["test-7-rule"])
            unselected = next(c for c in events[0]["choices"] if not c["candidate"])
            unselected.update(change)
            with self.assertRaises(ValueError):
                contrast._check_intents(self.groups["test"], events)

    def test_invalid_policy_and_scenario_bounds(self):
        for policy, changes in [("unknown", {}), ("carry", dict(latency_ms=True)),
                                ("liquidate", dict(impact_bps=-1))]:
            with self.assertRaises(ValueError):
                contrast.analyze(self.groups, self.original, self.cohort, policy, **changes)
