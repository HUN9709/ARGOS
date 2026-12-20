"""Synthetic paired accounts for the phase 4.6.6 statistical gate."""
from copy import deepcopy
from datetime import date, timedelta
import json
import unittest

from app import argos_stats46 as stats


def config(**changes):
    return dict(dict(policy="carry", latency_ms=0, impact_bps=0, min_days=20, min_trades=1,
                     min_edge_bps=0), **changes)


def fixture(edges, risk=None):
    rows = []
    start = date(2026, 11, 2)
    for name, values in (("rule", [0]*len(edges)), ("trade_q", edges),
                         ("risk_q", edges if risk is None else risk)):
        for index, seed in enumerate((7,19,43)):
            days = []
            for i, value in enumerate(values):
                day = start+timedelta(days=i+2*(i//5))
                gain = value[index] if isinstance(value, tuple) else value
                days.append(dict(day=day.isoformat(), return_pct=gain/100, fills=1))
            rows.append(dict(strategy=name, seed=seed, days=days, fills=len(days), period="test",
                             reconciled=True, liquidation_failures=0))
    return dict(rows=rows, summary=dict(policy="carry", latency_ms=0, impact_bps=0,
                                       reconciled=True, external_requests=0))


def clear_fills(ledger, strategy, seed):
    target, = [r for r in ledger["rows"] if r["strategy"] == strategy and r["seed"] == seed]
    target["fills"] = 0
    for d in target["days"]:
        d["fills"] = 0


class StatisticsTests(unittest.TestCase):
    def test_paired_seed_contrasts_before_medians_and_no_validation_pooling(self):
        data = fixture([(0,100,101), (100,-500,10)])
        for row, value in zip(data["rows"][:3], [0, 1.01, -5]):
            row["days"][0]["return_pct"] = value
        data["rows"].extend([dict(r, period="validation") for r in data["rows"]])
        out = stats.analyze(data, config())
        daily = out["comparisons"][0]["daily"]
        self.assertEqual(daily[0]["seed_edges_bps"], [0, -1, 601])
        self.assertEqual([r["edge_bps"] for r in daily], [0, 10])
        self.assertEqual(out["median_edge_bps"], 5)
        self.assertEqual(out["days"], 2)
        self.assertEqual(out["status"], "insufficient")
        self.assertIn("20일", out["reason"])
        self.assertIsNone(out["ci95_bps"])
        self.assertIsNone(out["p_holm"])

    def test_registration_cannot_reduce_block_floor(self):
        out = stats.analyze(fixture([10]*11), config(min_days=1))
        self.assertEqual(out["method"]["required_days"], 12)
        self.assertIn("3일 블록 4개", out["reason"])
        self.assertIsNone(out["p_one_sided"])
        out = stats.analyze(fixture([10]*12), config(min_days=1))
        self.assertEqual(out["status"], "supported")
        self.assertEqual(out["ci95_bps"], [10,10])

    def test_all_seeds_required_and_nontrading_days_retained(self):
        data = fixture([1]*20)
        for s in (19,43):
            clear_fills(data, "trade_q", s)
        result = stats.analyze(data, config())
        self.assertEqual(result["days"], 20)
        self.assertEqual(result["zero_trade_seeds"], [19,43])
        self.assertIn("19(0건)", result["reason"])
        self.assertIsNone(result["ci95_bps"])
        risk = result["comparisons"][1]
        self.assertAlmostEqual(risk["p_holm"], 2*risk["p_one_sided"])

    def test_rule_activity_and_individual_minimum_trades(self):
        data = fixture([3]*20)
        clear_fills(data, "rule", 43)
        result = stats.analyze(data, config())
        self.assertEqual(result["zero_trade_seeds"], [])
        self.assertIn("고정 규칙", result["reason"])
        self.assertEqual(result["status"], "insufficient")
        self.assertIsNone(stats.analyze(fixture([2]*20), config(min_trades=21))["p_holm"])

    def test_positive_and_negative_evidence_do_not_promote(self):
        out = stats.analyze(fixture([3,4,5,6]*5, [-2,-3,-5,-6]*5), config(min_edge_bps=2))
        primary, secondary = out["comparisons"]
        self.assertEqual(primary["status"], "supported")
        self.assertGreater(primary["ci95_bps"][0], 2)
        self.assertLess(primary["p_holm"], .05)
        self.assertEqual(secondary["status"], "below_threshold")
        self.assertEqual(secondary["p_holm"], 1)
        self.assertEqual(out["external_requests"], 0)
        self.assertFalse(out["promoted"])

    def test_boundary_and_crossing_interval_are_inconclusive(self):
        out = stats.analyze(fixture([2]*20, [-2]*10+[5]*10), config(min_edge_bps=2))
        self.assertEqual(out["status"], "inconclusive")
        self.assertEqual(out["p_one_sided"], 1)
        self.assertEqual(out["p_holm"], 1)
        other = out["comparisons"][1]
        self.assertEqual(other["status"], "inconclusive")
        self.assertEqual(other["ci95_bps"], [-2,5])

    def test_shared_resamples_deterministic_non_mutating_and_conservative(self):
        data = fixture(list(range(-8,13)))
        untouched = deepcopy(data)
        result = stats.analyze(data, config())
        self.assertEqual(untouched, data)
        data["rows"].reverse()
        self.assertEqual(result, json.loads(json.dumps(stats.analyze(data, config()), allow_nan=False)))
        primary, secondary = result["comparisons"]
        self.assertEqual(primary["blocks"], secondary["blocks"])
        short, long = primary["blocks"]
        self.assertEqual([short["length"],long["length"]], [2,3])
        self.assertEqual(short["ci95_bps"], [-3,7])
        self.assertEqual(long["ci95_bps"], [-4,8])
        self.assertAlmostEqual(primary["p_holm"], 2*639/2001)
        self.assertEqual(primary["p_one_sided"], max(b["p_one_sided"] for b in (short,long)))
        self.assertEqual(primary["ci95_bps"], [min(b["ci95_bps"][0] for b in (short,long)),
                                              max(b["ci95_bps"][1] for b in (short,long))])
        self.assertGreater(primary["p_one_sided"], 0)
        self.assertLess(primary["p_one_sided"], 1)

    def test_holm_unsorted_ties_monotonicity_and_missing_family_members(self):
        self.assertEqual(stats._holm([.03, .01, .02]), [.04, .03, .04])
        self.assertEqual(stats._holm([.1,.1]), [.2,.2])
        self.assertEqual(stats._holm([.03,None]), [.06,None])
        self.assertEqual(stats._holm([.9,.8]), [1,1])

    def test_duplicate_missing_out_of_order_or_inconsistent_evidence_rejected(self):
        for kind in ("seed", "duplicate", "dates", "reverse", "nan", "fill_count", "account", "summary"):
            data = fixture([1,2,3])
            row = data["rows"][-1]
            if kind == "seed":
                data["rows"].pop()
            elif kind == "duplicate":
                data["rows"].append(row)
            elif kind == "dates":
                row["days"][-1]["day"] = "2026-11-20"
            elif kind == "reverse":
                row["days"].reverse()
            elif kind == "nan":
                row["days"][0]["return_pct"] = float("nan")
            elif kind == "fill_count":
                row["fills"] += 1
            elif kind == "account":
                row["reconciled"] = False
            else:
                data["summary"]["reconciled"] = False
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                stats.analyze(data, config())

    def test_no_renaming_costs_or_policy_and_strict_threshold_types(self):
        for changes in (dict(min_days=True), dict(min_trades=0), dict(min_edge_bps=-1),
                        dict(impact_bps=1), dict(latency_ms=2), dict(policy="liquidate")):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                stats.analyze(fixture([0,0]), config(**changes))

    def test_empty_observations_and_liquidation_failure(self):
        out = stats.analyze(fixture([]), config())
        self.assertEqual(out["days"], 0)
        self.assertIsNone(out["median_edge_bps"])
        self.assertEqual(out["status"], "insufficient")
        data = fixture([10]*20)
        data["summary"]["policy"] = "liquidate"
        data["rows"][1]["liquidation_failures"] = 1
        out = stats.analyze(data, config(policy="liquidate"))
        self.assertIn("청산 미완료", out["reason"])
        self.assertIsNone(out["p_holm"])

    def test_default_studio_test_period_ledger_is_insufficient(self):
        from app import argos_ledger46 as ledger, argos_studio as studio

        groups = studio._synthetic()
        settings = dict(source="synthetic", run_ids=[], epochs=12, fee_bps=10, tax_bps=20, slippage_bps=5)
        model = studio._experiment(settings, groups, lambda *_:None)
        for policy, expected in (("carry", -17.29812481515), ("liquidate", -44.35897276855)):
            result = stats.analyze(ledger.analyze(groups, model, policy), config(policy=policy))
            self.assertEqual(result["days"], 2)
            self.assertAlmostEqual(result["median_edge_bps"], expected)
            self.assertEqual(result["zero_trade_seeds"], [19,43])
            self.assertEqual(result["status"], "insufficient")
            self.assertIsNone(result["ci95_bps"])
            self.assertIsNone(result["p_holm"])
            self.assertFalse(result["promoted"])


if __name__ == "__main__":
    unittest.main()
