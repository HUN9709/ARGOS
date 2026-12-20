"""Synthetic G audit and independent exposure controls. No database, credentials or calls."""
from copy import deepcopy
import unittest
from unittest.mock import patch

from app import argos_diagnostics46 as diag
from app import argos_feedback as feedback
from app import argos_studio as studio


class StudioAuditTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.audit = diag.diagnose()
        cls.rows = cls.audit["rows"]

    def test_complete_seed_and_candidate_counts(self):
        self.assertEqual(self.audit["external_requests"], 0)
        self.assertFalse(self.audit["risk_gate"])
        self.assertEqual([(r["seed"],r["fills"],r["profit"]) for r in self.rows],
                         [(7,2,1071), (19,0,0), (43,0,0)])
        for row in self.rows:
            counts = row["diagnostics"]
            self.assertEqual((counts["decisions"],counts["candidates"],counts["no_candidate"]), (288,58,230))
            self.assertEqual(sum(s["decisions"] for s in row["states"]), 288)
            self.assertEqual(sum(s["reward_krw"] for s in row["states"]), row["profit"])
            self.assertEqual(sum(s["fills"] for s in row["states"]), row["fills"])
            for key in ("unseen","missing","veto","unfilled","ties"):
                self.assertEqual(counts[key], 0)
        self.assertEqual([r["diagnostics"]["known_keep"] for r in self.rows], [56,58,58])
        self.assertEqual([(r["side"],r["qty"]) for r in self.rows[0]["receipts"]], [("buy",4),("sell",4)])

    def test_same_candidate_different_learned_preferences(self):
        for row in self.rows:
            candidates = [s for s in row["states"] if s["candidate"]]
            for state in candidates:
                values = state["q_micro_bps"]
                self.assertEqual(state["action"], max(state["allowed"], key=values.get))
                if row["seed"] != 7:
                    self.assertEqual(state["action"], "keep")
                    self.assertGreater(values["keep"], values["enter"])
                    self.assertIn("유지 Q값", row["reason"])
            contrasting, = [s for s in candidates if s["key"] == "011001000"]
            self.assertEqual(contrasting["decisions"], 1)
            self.assertEqual(contrasting["action"], "enter" if row["seed"] == 7 else "keep")
            self.assertEqual(contrasting["example"]["at"], "2026-12-14T10:05:00+09:00")
            self.assertEqual(contrasting["example"]["symbol"], "000660")
            rewards = contrasting["entry_minus_keep"]
            self.assertGreater(rewards[0]["total_krw"], rewards[1]["total_krw"])
            self.assertGreater(rewards[1]["total_krw"], rewards[2]["total_krw"])

    def test_repricing_and_retraining_are_separate(self):
        self.assertEqual([p["profit"] for p in self.rows[0]["fixed"]], [5244,1071,-3101])
        attempts = {}
        for row in self.rows:
            self.assertTrue(all(p["fills"] == row["fills"] for p in row["fixed"]))
            for trial in row["retrained"]:
                key = trial["epochs"], trial["cost_multiplier"]
                attempts.setdefault(key, []).append(trial["fills"])
                self.assertEqual(trial["training"]["transitions"], 432*trial["epochs"])
        self.assertEqual(attempts, {(12,0):[71,2,2], (12,1):[2,0,0], (12,2):[0,0,0],
                                    (1,1):[2,0,2], (24,1):[0,0,0]})

    def test_feedback_reason_identifies_stage(self):
        self.assertIn("비후보", diag.explain(dict(no_candidate=3), 0))
        for counter, message in (("missing","누락"), ("unseen","미학습"), ("limit","한도"),
                                 ("known_keep","유지"), ("timeout","시간 초과")):
            self.assertIn(message, diag.explain({"candidates":1, counter:1}, 0))
        self.assertIn("위험 심사 보류", diag.explain(dict(candidates=1, buy_proposals=1, veto=1), 0))
        self.assertIn("미체결", diag.explain(dict(candidates=1, buy_proposals=1, approved_buys=1, unfilled=1), 0))


def accounts(groups, seed):
    bundle = studio.learning.train(groups["train"], seed, epochs=12, slippage_bps=5)
    calibration = diag.calibrate(groups["validation"], seed, bundle)
    scale = calibration["scale_bps"]
    proposals = []
    days = groups["test"]
    rule = feedback.evaluate(days, "rule", seed, bundle, proposal_sink=proposals.append,
                             proposal_scale_bps=scale)
    rule["proposals"] = proposals
    scaled = feedback.evaluate(days, "scaled", seed, bundle, scale_bps=scale)
    scaled["validation_days"] = calibration["validation_days"]
    risk = feedback.evaluate(days, "risk_q", seed, bundle)
    return calibration, (rule, scaled, risk)


class ExposureControlTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.groups = studio._synthetic()
        cls.calibration, cls.accounts = accounts(cls.groups, 7)

    def test_validation_only_and_profit_independent_tie(self):
        self.assertEqual(self.calibration["scale_bps"], 8000)
        self.assertEqual(self.calibration["validation_days"], ["2026-12-10"])
        validation = self.groups["validation"]

        def fake(days, strategy, seed, bundle, **options):
            self.assertIs(days, validation)
            # The smallest equally close multiplier wins, even when less profitable.
            return dict(avg_invested_pct=1, profit=options.get("scale_bps", 0))

        with patch.object(feedback, "evaluate", side_effect=fake) as evaluate:
            self.assertEqual(diag.calibrate(validation, 7, {})["scale_bps"], 0)
            self.assertEqual(evaluate.call_count, 7)

    def test_same_proposals_and_independent_outcomes(self):
        result = diag.compare(*self.accounts, tolerance_bps=50)
        self.assertEqual(result["quantities"], dict(qty=39, scaled_qty=32, risk_qty=35))
        self.assertEqual(result["proposal_count"], 6)
        self.assertEqual(result["proposal_digest"], self.accounts[0]["proposal_digest"])
        self.assertFalse(result["matched"] or result["comparable"])
        self.assertAlmostEqual(result["exposure_gap_bps"], 1046.9947708333)
        self.assertTrue(diag.compare(*self.accounts, tolerance_bps=1047)["comparable"])
        self.assertEqual(result["forgone_profit_krw"], {"rule":6466, "scaled":0})
        risk = result["outcomes"]["risk_q"]
        self.assertEqual((risk["profit"],risk["tail_days"],risk["tail_loss_pct"]), (16937,1,.92617))
        self.assertAlmostEqual(risk["max_drawdown_pct"], 3.5790410241)

    def test_zero_exposure_match_does_not_establish_effect(self):
        calibration, data = accounts(self.groups, 19)
        self.assertEqual(calibration["scale_bps"], 0)
        result = diag.compare(*data, tolerance_bps=0)
        self.assertTrue(result["matched"])
        self.assertFalse(result["comparable"])
        self.assertIn("무거래", result["reason"])

    def test_incomplete_and_modified_proposal_sets_are_rejected(self):
        for change in (lambda rows: rows.pop(),
                       lambda rows: rows.__setitem__(1, rows[0]),
                       lambda rows: rows[0].update(qty=11),
                       lambda rows: rows[0].update(reference=1)):
            rule, scaled, risk = deepcopy(self.accounts)
            change(rule["proposals"])
            with self.assertRaises(ValueError):
                diag.compare(rule, scaled, risk, 50)

    def test_mixed_accounts_or_leaking_validation_are_rejected(self):
        for field, value in (("seed",19), ("strategy","rule"), ("scale_bps",0),
                             ("validation_days",["2026-12-14"]), ("latency_ms",1),
                             ("reconciled",False), ("avg_invested_pct",float("nan"))):
            rule, scaled, risk = deepcopy(self.accounts)
            scaled[field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                diag.compare(rule, scaled, risk, 50)
        for value in (-1, True, 1.5):
            with self.assertRaises(ValueError):
                diag.compare(*self.accounts, tolerance_bps=value)
