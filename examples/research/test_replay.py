import unittest
from dataclasses import replace

from replay import Label, QUOTES, ROWS, Quote, replay, training_rows


class ReplayTest(unittest.TestCase):
    def test_same_population_independent_ranking_and_missing_data(self):
        run = replay(ROWS, QUOTES)
        self.assertEqual(run["pool"], list("ABCDEF"))
        self.assertEqual(run["picks"], {"price": list("ABC"), "llm": list("ADE")})
        self.assertEqual(run["watch"], list("ABCDE"))
        self.assertEqual(run["snapshot"]["D"]["price_reason"], "below_cut")
        self.assertEqual(run["snapshot"]["G"]["llm_reason"], "outside_pool")
        self.assertEqual(run["snapshot"]["F"]["llm_reason"], "not_ready")
        self.assertEqual(run["snapshot"]["F"]["llm_ready_at"], 101)
        self.assertIsNone(run["snapshot"]["F"]["llm"])
        self.assertIsNone(run["quotes"]["E"])

    def test_future_scores_never_change_decisions(self):
        changed = ROWS[:-2] + (replace(ROWS[-2], llm_rank_score=-999),
                                replace(ROWS[-1], price_rank_score=-999, llm_rank_score=0))
        self.assertEqual(replay(ROWS, QUOTES), replay(changed, QUOTES))
        late = [replace(row, llm_ready_at=101) for row in ROWS]
        self.assertEqual(replay(late, QUOTES)["picks"]["llm"], [])

    def test_separate_cash_positions_fees_and_failed_orders(self):
        accounts = replay(ROWS, QUOTES)["accounts"]
        a, b = accounts["price"], accounts["llm"]
        self.assertEqual((a["cash"], a["positions"]), (79990, {"A": 1}))
        self.assertEqual((b["cash"], b["positions"]), (64980, {"A": 1, "D": 1}))
        self.assertEqual([t["reason"] for t in a["trades"]], ["filled", "halted", "no_ask"])
        self.assertEqual(b["trades"][-1]["reason"], "missing_quote")
        self.assertEqual(sum(t["fee"] for t in a["trades"]), 10)
        a["positions"]["A"] = 0
        self.assertEqual(b["positions"]["A"], 1)

    def test_no_same_tick_late_or_unaffordable_fills(self):
        for at, ready in ((100, 100), (101, 102), (102, 102)):
            run = replay(ROWS, [Quote("A", at, ready, 1)])
            for account in run["accounts"].values():
                self.assertEqual(account["cash"], 100000)
                self.assertEqual(account["trades"][0]["reason"], "wrong_tick")
        run = replay(ROWS, QUOTES, initial_cash=20000)
        self.assertEqual(run["accounts"]["price"]["trades"][0]["reason"], "insufficient_cash")

    def test_repeatable_despite_input_order_and_ties(self):
        tied = [replace(row, llm_rank_score=10) for row in ROWS]
        original = replay(tied, QUOTES)
        self.assertEqual(original["picks"]["llm"], list("ABC"))
        self.assertEqual(original, replay(tied, QUOTES))
        self.assertEqual(original, replay(tied[::-1], QUOTES[::-1]))

    def test_reject_ambiguous_inputs(self):
        with self.assertRaises(ValueError):
            replay(ROWS, QUOTES, k=6)
        with self.assertRaises(ValueError):
            replay(ROWS + ROWS[:1], QUOTES)
        with self.assertRaises(ValueError):
            replay(ROWS, QUOTES + QUOTES[:1])

    def test_training_cannot_use_a_validation_price_or_delayed_label(self):
        clean = Label(50, 98, 99)
        labels = [clean, Label(90, 100, 100), Label(90, 101, 102),
                  Label(80, 99, 101), Label(101, 102, 103)]
        self.assertEqual(training_rows(labels, validation_start=100), (clean,))
