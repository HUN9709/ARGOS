"""Historical minute-bar conversion, offline execution assumptions and sealed replay."""
from copy import deepcopy
import json
import unittest

from app import argos_feedback as feedback
from app import argos_history_tape as history
from app import argos_studio as studio
from app import argos_walk as walk


SYMBOLS = list(history.DEMO_SYMBOLS)


def prepare(rows, *, symbols=SYMBOLS, start="2022-01-03", end="2022-01-03"):
    return history.prepare(rows, symbols=symbols, start=start, end=end)


def row_at(rows, time, code=SYMBOLS[0]):
    return next(r for r in rows if r["time"] == time and r["symbol"] == code)


class HistoryPanels(unittest.TestCase):
    def test_default_demo_shape_common_dates_and_reproducible_source(self):
        rows = history.demo_rows()
        self.assertEqual(len(rows), 84*55*3)
        self.assertEqual(rows[:165], history.demo_rows(1))
        self.assertNotEqual(rows[:165], history.demo_rows(1, 47))
        result = prepare(rows, end=rows[-1]["date"])
        self.assertEqual(len(result["dates"]), 84)
        self.assertEqual(result["dates"][-1], "2022-04-28")
        self.assertEqual(result["diagnostics"]["usable_days"], 84)
        self.assertEqual(len(set(result["day_digests"])), 84)
        self.assertEqual(result["digest"], history.fingerprint(result["sessions"]))
        self.assertEqual(sum(len(day)-1 for day in result["sessions"]), 672)
        self.assertFalse(result["order_enabled"] or result["external_requests"])
        self.assertEqual(result["execution"], "minute_open_proxy")

    def test_common_date_exclusion_is_not_backfilled(self):
        rows = history.demo_rows(5)
        del rows[165+3]
        rows = [r for r in rows if r["date"] != "2022-01-05"]
        result = prepare(rows, end="2022-01-09")
        self.assertEqual(result["dates"], ["2022-01-03", "2022-01-06", "2022-01-07"])
        details = result["diagnostics"]
        self.assertEqual(details["weekends"], ["2022-01-08", "2022-01-09"])
        self.assertEqual(details["incomplete_dates"], ["2022-01-04"])
        self.assertEqual(details["missing_dates"], ["2022-01-05"])
        self.assertEqual(details["absent_minutes"], 165)
        self.assertEqual(details["missing_minutes"], 1)
        self.assertEqual(details["missing"], [dict(date="2022-01-04", symbol=SYMBOLS[0], minutes=["09:01"])])
        self.assertTrue(history.verify_sessions(result["sessions"], result["digest"]))

    def test_other_intervals_times_and_symbols_never_fill_a_gap(self):
        rows = history.demo_rows(1)
        missing = rows.pop(0)
        rows += [dict(missing, interval="5m"), dict(missing, time="09:55"),
                 dict(missing, time="15:30"), dict(missing, symbol="005930"),
                 dict(missing, interval="1d", time="00:00")]
        result = prepare(rows)
        self.assertFalse(result["dates"] or result["sessions"])
        self.assertTrue(result["diagnostics"]["reason"])
        self.assertEqual(result["diagnostics"]["missing_minutes"], 1)
        self.assertEqual(len(prepare(rows, symbols=SYMBOLS[1:])["dates"]), 1)

    def test_sort_order_and_one_to_six_symbols(self):
        rows = history.demo_rows(1)
        six = SYMBOLS + ["990001", "990002", "990003"]
        rows.extend([dict(r, symbol="99"+r["symbol"][2:]) for r in rows])
        self.assertEqual(prepare(rows, symbols=six), prepare(reversed(rows), symbols=six[::-1]))
        for count in (1, 6):
            result = prepare(rows, symbols=six[:count])
            self.assertEqual(len(result["sessions"][0][0]["views"]), count)
            self.assertTrue(history.verify_sessions(result["sessions"]))
        for symbols in ([], six+["990004"], ["005930", "005930"], ["한국"], [5930]):
            with self.assertRaises(ValueError):
                prepare(rows, symbols=symbols)

    def test_duplicate_bad_times_ohlcv_types_and_injected_fields(self):
        rows = history.demo_rows(1)
        for changes in ({}, dict(time="9:00"), dict(time="09:60"), dict(date="2022-02-29"),
                        dict(open=True), dict(volume=-1), dict(volume=2**53), dict(low=0), dict(high=1),
                        dict(close=2.5), dict(interval="tick"), dict(unknown="value")):
            case = [dict(rows[0], **changes), *rows] if not changes else [dict(rows[0], **changes), *rows[1:]]
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                prepare(case)
        with self.assertRaises(ValueError):
            prepare(rows, start="2022-01-04")


class HistoricalExecution(unittest.TestCase):
    def setUp(self):
        self.rows = history.demo_rows(1)
        self.data = prepare(self.rows)
        self.frames = self.data["sessions"][0]

    def test_only_completed_one_and_five_minute_windows(self):
        self.assertEqual([self.frames[0]["at"][11:16], self.frames[-1]["at"][11:16]], ["09:15","09:55"])
        for frame in self.frames:
            self.assertFalse(frame["live"])
            self.assertIsNotNone(studio.learning._frame(frame))
            self.assertEqual(frame["candidates"], studio.baseline.rank(frame["views"], 2))
            for view in frame["views"].values():
                for b in view["minutes"] + view["bars"]:
                    self.assertLessEqual(b["available"], frame["input_cutoff"])
                    self.assertLessEqual(b["ingest_seq"], frame["cutoff_seq"])
                self.assertEqual(view["minutes"][-1]["close"], view["bars"][-1]["close"])
        view = self.frames[0]["views"][SYMBOLS[0]]
        block = [r for r in self.rows if r["symbol"] == SYMBOLS[0] and "09:10" <= r["time"] <= "09:14"]
        bar = view["bars"][-1]
        self.assertEqual((bar["open"],bar["high"],bar["low"],bar["close"],bar["volume"]),
                         (block[0]["open"],max(r["high"] for r in block),min(r["low"] for r in block),
                          block[-1]["close"],sum(r["volume"] for r in block)))
        self.assertFalse(self.frames[-1]["ticks"])

    def test_open_is_strictly_later_and_full_minute_volume_does_not_leak(self):
        current = self.frames[0]
        proxy = current["ticks"][0]
        source = row_at(self.rows, "09:16")
        self.assertEqual(proxy["price"], source["open"])
        self.assertEqual(proxy["volume"], 1)
        self.assertEqual(proxy["occurred"][11:16], "09:16")
        self.assertEqual(proxy["available"][11:16], "09:17")
        self.assertGreater(proxy["occurred"], current["order_at"])
        self.assertGreater(proxy["ingest_seq"], current["cutoff_seq"])
        self.assertFalse(proxy["observed_tick"])
        self.assertEqual(proxy["execution"], "minute_open_proxy")
        source["volume"] *= 1000
        source["high"] += 500
        source["close"] = source["high"]
        later = prepare(self.rows)
        self.assertEqual(current, later["sessions"][0][0])
        self.assertNotEqual(self.frames[1]["views"], later["sessions"][0][1]["views"])
        self.assertNotEqual(later["digest"], self.data["digest"])

    def test_missing_trade_no_fallback_or_replacement_price(self):
        row_at(self.rows, "09:16")["volume"] = 0
        result = prepare(self.rows)
        current = result["sessions"][0][0]
        self.assertEqual(current["views"], self.frames[0]["views"])
        self.assertEqual(current["candidates"], self.frames[0]["candidates"])
        self.assertEqual(result["diagnostics"]["zero_volume_minutes"], 1)
        self.assertEqual([t["symbol"] for t in current["ticks"]], SYMBOLS[1:])
        self.assertEqual(len(studio.learning._frame(current)[3]), 2)

    def test_training_and_feedback_cap_exactly_one_share(self):
        initial = studio.INITIAL
        account = dict(cash=initial, equity=initial, peak=initial, available=initial,
                       reserved=0, positions={}, open_orders=[])
        costs = dict(fee_bps=10, tax_bps=20, slippage_bps=5)
        state, rewards, receipts = studio.learning.replay_step(self.frames[0], self.frames[1], account,
                                                              dict.fromkeys(SYMBOLS, 1000), **costs)
        evaluated = feedback.evaluate([self.frames], "hold", 7, {}, trace=True, **costs)
        first = evaluated["trace"][0]
        self.assertEqual(len(receipts), 3)
        self.assertEqual(len(first["fills"]), 3)
        for x in (receipts, first["fills"]):
            self.assertEqual({r["symbol"]: r["qty"] for r in x}, dict.fromkeys(SYMBOLS, 1))
        self.assertTrue(all(r["evidence_id"].startswith("minute-open-proxy/") for r in first["fills"]))
        self.assertEqual(first["after"]["positions"], state["positions"])
        self.assertEqual(first["after"]["cash"], state["cash"])
        self.assertEqual(first["after"]["equity"], state["equity"])
        self.assertEqual(first["rewards"], rewards)
        self.assertTrue(evaluated["reconciled"])

    def test_order_ready_at_proxy_start_cannot_fill(self):
        delayed = feedback.evaluate([self.frames], "hold", 7, {}, latency_ms=60_000)
        self.assertEqual(delayed["fills"], 0)
        self.assertEqual(delayed["diagnostics"]["unfilled"], 3)

    def test_independent_rebuild_rejects_modified_features_and_proxy(self):
        self.assertTrue(history.verify_sessions(json.loads(json.dumps([self.frames])), self.data["digest"]))
        for name in ("candidate", "volume", "time", "extra", "source", "reorder"):
            day = deepcopy(self.frames)
            if name == "candidate":
                day[0]["candidates"] = ["000000"]
            elif name == "volume":
                day[0]["ticks"][0]["volume"] += 1
            elif name == "time":
                day[0]["ticks"][0]["occurred"] = day[0]["at"]
            elif name == "extra":
                day[0]["views"][SYMBOLS[0]]["future"] = 23
            elif name == "source":
                day[0]["views"][SYMBOLS[0]]["bars"][0]["available"] = day[1]["at"]
            else:
                day.reverse()
            with self.subTest(name=name), self.assertRaises(ValueError):
                history.verify_sessions([day])


class HistoricalHoldout(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.plan = walk.folds(days=24, train_days=6, validation_days=2, test_days=5, gap_days=1,
                              holdout_days=4, window="rolling")
        cls.rows = history.demo_rows(24, 7)
        cls.tape = prepare(cls.rows, end=cls.rows[-1]["date"])

    def test_prefix_only_worker_has_no_holdout(self):
        rows = self.rows[:20*55*3]
        partial = prepare(rows, end=rows[-1]["date"])
        self.assertEqual(partial["dates"], self.tape["dates"][:20])
        self.assertEqual(partial["day_digests"], self.tape["day_digests"][:20])
        book = history.Sealed(self.plan, partial)
        for split in self.plan["folds"]:
            for span in split.values():
                self.assertTrue(history.verify_sessions(book.read(span), book.fingerprint(span)))
        book.replay_prefix()
        with self.assertRaises(ValueError):
            book.open_final("1"*64)
        for read in (book.read, book.fingerprint):
            with self.assertRaises(ValueError):
                read([19, 21])
        with self.assertRaises(ValueError):
            history.Sealed(self.plan, prepare(rows, end=partial["dates"][-2]))

    def test_final_once_after_prefix_and_selection(self):
        book = history.Sealed(self.plan, self.tape)
        with self.assertRaises(ValueError):
            book.open_final("a"*64)
        book.replay_prefix()
        with self.assertRaises(ValueError):
            book.open_final("invalid")
        final = book.open_final("a"*64)
        self.assertEqual(final, self.tape["sessions"][-4:])
        self.assertEqual(history.fingerprint(final), book.fingerprint([20, 24]))
        with self.assertRaises(ValueError):
            book.open_final("a"*64)
        with self.assertRaises(ValueError):
            book.read([0, 1])

    def test_later_revision_preserves_prior_data_and_models(self):
        newer = deepcopy(self.rows)
        newer[-1]["volume"] += 100
        adjusted = prepare(newer, end=newer[-1]["date"])
        self.assertEqual(adjusted["day_digests"][:-1], self.tape["day_digests"][:-1])
        self.assertNotEqual(adjusted["digest"], self.tape["digest"])
        training = self.plan["final"]["train"]
        models = []
        for tape in (self.tape, adjusted):
            days = history.Sealed(self.plan, tape).read(training)
            models.append(studio.learning.train(days, 7, epochs=1))
        self.assertEqual(models[0], models[1])

    def test_modified_authority_or_snapshot_fails_at_access(self):
        tape = deepcopy(self.tape)
        book = history.Sealed(self.plan, tape)
        copy = book.read([0, 1])
        copy[0][0]["ticks"].clear()
        self.assertNotEqual(copy, book.read([0, 1]))
        tape["sessions"][0][0]["ticks"].clear()
        with self.assertRaises(ValueError):
            book.read([0, 1])
        tape["order_enabled"] = True
        with self.assertRaises(ValueError):
            history.Sealed(self.plan, tape)
