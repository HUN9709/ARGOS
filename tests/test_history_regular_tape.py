"""J. Full common sessions, rolling observations and chronological holdout."""
from copy import deepcopy
from datetime import datetime, timedelta
import json
import unittest

from app import argos_calendar as cal
from app import argos_feedback as feedback
from app import argos_forward as forward
from app import argos_history_tape as short
from app import argos_liquidity as liquidity
from app import argos_regular_tape as regular
from app import argos_studio as studio
from app import argos_walk as walk

SYMBOLS = list(regular.DEMO_SYMBOLS)
DAY = "2022-01-03"


def prepare(rows, interval=5, end=DAY, **kwargs):
    return regular.prepare(rows, symbols=SYMBOLS, start=DAY, end=end, interval_minutes=interval, **kwargs)


def calendar(*records):
    return cal.parse_csv("\n".join([cal.HEADER, *records]))


class RegularPanels(unittest.TestCase):
    def test_full_weekday_example_preserves_short_mode(self):
        rows = regular.demo_rows()
        self.assertEqual(len(rows), 24*3*390)
        self.assertEqual(rows[:3*390], regular.demo_rows(1))
        self.assertNotEqual(rows[:3*390], regular.demo_rows(1, 47))
        tape = prepare(rows, end=rows[-1]["date"], compact=True)
        self.assertEqual(tape["diagnostics"]["decisions"], 24*75)
        self.assertEqual(tape["dates"], tape["diagnostics"]["unknown_dates"])
        self.assertEqual(len(set(tape["day_digests"])), 24)
        self.assertFalse(tape["order_enabled"] or tape["external_requests"])
        legacy = short.prepare(rows, symbols=SYMBOLS, start=DAY, end=DAY)
        self.assertEqual(legacy["execution"], "minute_open_proxy")
        self.assertEqual(len(legacy["sessions"][0]), 9)
        self.assertTrue(short.verify_sessions(legacy["sessions"], legacy["digest"]))
        with self.assertRaises(ValueError):
            regular.verify_sessions(legacy["sessions"])

    def test_partial_last_minute_cannot_be_replaced_by_close_stamp(self):
        rows = regular.demo_rows(1)
        row = rows.pop()
        rows.append(dict(row, time="15:30"))
        tape = prepare(rows, end="2022-01-04")
        self.assertFalse(tape["dates"])
        self.assertEqual(regular.fingerprint([]), tape["digest"])
        diag = tape["diagnostics"]
        self.assertEqual(diag["missing"], [dict(date=DAY, symbol=SYMBOLS[-1], minutes=["15:29"])])
        self.assertEqual(diag["missing_minutes"], 1)
        self.assertEqual(diag["absent_minutes"], 390*3)
        self.assertEqual(diag["incomplete_dates"], [DAY])
        self.assertEqual(diag["missing_dates"], ["2022-01-04"])
        self.assertEqual(prepare(rows+[row])["digest"], prepare(rows[:-1]+[row])["digest"])

    def test_excluded_dates_and_special_close(self):
        rows = regular.demo_rows(5)
        caldata = calendar(
            "2022-01-03,*,special,10:00,14:55,2021-12-31T12:00,SYN",
            "2022-01-04,*,closed,,,2021-12-31T12:00,SYN",
            "2022-01-05,980001,halt,10:30,10:45,2022-01-05T08:59,SYN",
            "2022-01-06,*,special,10:00,16:30,2022-01-05T14:00,SYN")
        tape = prepare(rows, 30, end="2022-01-07", calendar=caldata)
        self.assertEqual(tape["dates"], [DAY,"2022-01-07"])
        self.assertEqual(tape["diagnostics"]["closed_dates"], ["2022-01-04"])
        self.assertEqual(tape["diagnostics"]["halt_dates"], ["2022-01-05"])
        self.assertEqual(tape["diagnostics"]["unsupported_dates"], ["2022-01-06"])
        self.assertEqual(tape["diagnostics"]["missing_dates"], [])
        frames = tape["sessions"][0]
        self.assertEqual(frames[0]["at"][11:16], "10:25")
        self.assertEqual(frames[-1]["at"][11:16], "14:55")
        self.assertEqual(frames[0]["views"][SYMBOLS[0]]["minutes"][0]["occurred"][11:16], "10:01")
        self.assertTrue(regular.verify_sessions(tape["sessions"], tape["digest"]))
        missing = [r for r in rows if r["time"] != "14:54"]
        self.assertFalse(prepare(missing, calendar=caldata)["dates"])

    def test_no_retroactive_calendar_or_raw_price_jump(self):
        for row in ("2022-01-03,*,special,10:00,15:30,2022-01-03T09:01,SYN",
                    "2022-01-03,980001,split,,,2021-12-24T10:00,SYN"):
            with self.subTest(event=row), self.assertRaises(ValueError):
                prepare(regular.demo_rows(1), calendar=calendar(row))

    def test_bad_configuration_duplicate_and_out_of_order_input(self):
        rows = regular.demo_rows(1)
        for interval in (True, 5.0, "1", None, 0, -1, 2, 60):
            with self.subTest(interval=interval), self.assertRaises(ValueError):
                prepare(rows, interval)
        with self.assertRaises(ValueError):
            prepare(rows+[rows[-1]])
        with self.assertRaises(ValueError):
            prepare(rows, execution={"max_slice": 0})
        self.assertEqual(prepare(rows), prepare(reversed(rows)))

    def test_compact_and_expanded_reject_same_aggregate_overflow(self):
        rows = regular.demo_rows(1)
        rows[0]["volume"] = 2**53-1
        for compact in (True, False):
            with self.subTest(compact=compact), self.assertRaises(ValueError):
                prepare(rows, compact=compact)


class RegularFrames(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rows = regular.demo_rows(1)

    def test_four_cadences_close_anchored_and_accepted_by_learning(self):
        for interval, decisions, start in ((1,375,"09:15"), (5,75,"09:15"), (15,25,"09:15"), (30,12,"09:30")):
            with self.subTest(interval=interval):
                tape = prepare(self.rows, interval)
                frames = tape["sessions"][0]
                self.assertEqual(len(frames), decisions+1)
                self.assertEqual(frames[0]["at"][11:16], start)
                self.assertEqual(frames[-1]["at"][11:16], "15:30")
                self.assertFalse(frames[-1]["ticks"])
                for frame, nxt in zip(frames, frames[1:]):
                    self.assertEqual(datetime.fromisoformat(nxt["at"])-datetime.fromisoformat(frame["at"]),
                                     timedelta(minutes=interval))
                    self.assertIsNotNone(studio.learning._frame(frame))
                    self.assertEqual(frame["candidates"], studio.baseline.rank(frame["views"], 2))
                    for view in frame["views"].values():
                        self.assertEqual(len(view["bars"]), 3)
                        self.assertGreaterEqual(len(view["minutes"]), 3)
                        for b in view["bars"] + view["minutes"]:
                            self.assertLessEqual(b["available"], frame["input_cutoff"])
                            self.assertLessEqual(b["ingest_seq"], frame["cutoff_seq"])
                    for tick in frame["ticks"]:
                        self.assertLess(frame["order_at"], tick["occurred"])
                        self.assertLessEqual(tick["available"], nxt["at"])
                        self.assertLess(frame["cutoff_seq"], tick["ingest_seq"])
                        self.assertLess(tick["ingest_seq"], nxt["cutoff_seq"])
                self.assertEqual(regular.fingerprint([frames]), tape["digest"])
                self.assertTrue(regular.verify_sessions([frames], tape["digest"]))

    def test_rolling_five_minute_bar_closes_at_non_multiple(self):
        rows = deepcopy(self.rows)
        code = SYMBOLS[0]
        for r in rows:
            if r["symbol"] == code:
                rising = "09:11" <= r["time"] < "09:16"
                r.update(open=100000, low=100000, high=120000, close=120000 if rising else 100000,
                         volume=5000 if rising else 10)
        view = prepare(rows, 1)["sessions"][0][1]
        self.assertEqual(view["at"][11:16], "09:16")
        self.assertEqual(view["candidates"][0], code)
        bars = view["views"][code]["bars"]
        self.assertEqual([b["occurred"][11:16] for b in bars], ["09:06","09:11","09:16"])
        self.assertEqual([b["volume"] for b in bars], [50,50,25000])
        self.assertEqual(studio.learning._frame(view)[1][code][0], 120000)

    def test_training_and_feedback_walk_every_decision(self):
        for interval in regular.INTERVALS:
            with self.subTest(interval=interval):
                days = prepare(self.rows, interval)["sessions"]
                cfg = forward.DEFAULT
                model = studio.learning.train(days, 7, epochs=1, settle=liquidity.training_step(days, cfg),
                                              **{k:cfg[k] for k in ("fee_bps","tax_bps","slippage_bps")})
                self.assertEqual(model["stats"]["skipped"], 0)
                self.assertEqual(model["stats"]["usable_pairs"], len(days[0])-1)
                result = feedback.evaluate(days, "trade_q", 7, model, trace=True)
                self.assertEqual(len(result["trace"]), len(days[0])-1)
                self.assertEqual(result["trace"][-1]["next_at"][11:16], "15:30")
                self.assertTrue(result["reconciled"])

    def test_future_revisions_change_only_settlement_and_next_observation(self):
        rows = deepcopy(self.rows)
        before = prepare(rows, 1)
        row = next(r for r in rows if r["time"] == "09:15" and r["symbol"] == SYMBOLS[0])
        row.update(close=row["high"]+1, high=row["high"]+1, volume=5000)
        after = prepare(rows, 1)
        first, modified = before["sessions"][0][0], after["sessions"][0][0]
        self.assertEqual(first["views"], modified["views"])
        self.assertEqual(studio.learning._frame(first), studio.learning._frame(modified))
        self.assertNotEqual(first["ticks"], modified["ticks"])
        self.assertNotEqual(before["sessions"][0][1]["views"], after["sessions"][0][1]["views"])
        self.assertNotEqual(before["digest"], after["digest"])

    def test_policy_and_calendar_are_bound_to_each_session(self):
        known = calendar("2022-01-03,*,open,,,2021-12-31T12:00,SYN")
        settings = dict(liquidity.DEFAULT, participation_bps=450)
        tapes = [prepare(self.rows), prepare(self.rows, 30), prepare(self.rows, calendar=known),
                 prepare(self.rows, execution=settings)]
        self.assertEqual(len({t["digest"] for t in tapes}), 4)
        for tape in tapes[1:]:
            with self.assertRaises(ValueError):
                regular.verify_sessions(tape["sessions"], tapes[0]["digest"])

    def test_detect_rewritten_views_and_derived_execution(self):
        tape = prepare(self.rows, 15)
        for field in ("candidate", "source", "price", "tick", "schedule", "interval", "timestamp"):
            frames = deepcopy(tape["sessions"][0])
            first = frames[0]
            if field == "candidate":
                first["candidates"].append("000000")
            elif field == "source":
                first["views"][SYMBOLS[0]]["minutes"][0]["confirmed"] = 1
            elif field == "price":
                first["views"][SYMBOLS[0]]["bars"][0]["close"] += 1000
            elif field == "tick":
                first["ticks"][0]["volume"] += 1
            elif field == "schedule":
                first["window"]["known"] = True
            elif field == "interval":
                first["interval_minutes"] = True
            else:
                first["at"] = frames[-1]["at"]
            with self.subTest(change=field), self.assertRaises(ValueError):
                regular.verify_sessions([frames])


def auction_rows(days=1, price=25000):
    result = []
    for row in regular.demo_rows(days):
        if row["time"] < "15:20":
            result.append(row)
        elif row["time"] == "15:29":
            result.append(dict(row, time="15:30", open=price, high=price, low=price, close=price, volume=100000))
    return result


class ClosingAuction(unittest.TestCase):
    def test_missing_mixed_and_inconsistent_prints_are_not_inferred(self):
        rows = auction_rows()
        extra = [r for r in regular.demo_rows(1) if r["time"] >= "15:20" and r["symbol"] == SYMBOLS[0]]
        for invalid in (rows[1:], rows[:-1], rows+extra, rows+extra[:1],
                        rows[:-1]+[dict(rows[-1], high=30000)]):
            result = prepare(invalid)
            self.assertFalse(result["dates"])
            self.assertEqual(result["diagnostics"]["incomplete_dates"], [DAY])
            self.assertFalse(result["diagnostics"]["auction_dates"])
        complete = regular.demo_rows(1)
        combined = prepare(complete+[r for r in rows if r["time"] == "15:30"])
        self.assertEqual(combined["digest"], prepare(complete)["digest"])
        self.assertEqual(combined["diagnostics"]["auction_dates"], [])

    def test_auction_close_price_hidden_until_final_valuation(self):
        earlier = prepare(auction_rows(),1)
        later = prepare(auction_rows(price=75000),1)
        frames = earlier["sessions"][0]
        self.assertEqual(frames[:-1],later["sessions"][0][:-1])
        self.assertNotEqual(earlier["digest"],later["digest"])
        self.assertNotIn("auction",frames[-12])
        self.assertNotIn("auction",frames[-12]["views"][SYMBOLS[0]])
        for frame in frames[-11:]:
            self.assertTrue(frame["auction"])
            self.assertFalse(frame["candidates"])
            self.assertFalse(frame["ticks"])
            self.assertTrue(all(v["auction"] for v in frame["views"].values()))
        for code in SYMBOLS:
            prior = frames[-11]["views"][code]["minutes"][-1]["close"]
            for frame in frames[-10:-1]:
                bar = frame["views"][code]["minutes"][-1]
                self.assertEqual((bar["observed"],bar["price_basis"],bar["close"],bar["volume"]),
                                 (False,"carry",prior,0))
            last = frames[-1]["views"][code]["minutes"][-1]
            self.assertEqual((last["observed"],last["price_basis"],last["close"],last["available"][11:16]),
                             (True,"closing_auction",25000,"15:30"))
        frames[-2]["views"][SYMBOLS[0]]["minutes"][-1]["observed"] = True
        with self.assertRaises(ValueError):
            regular.verify_sessions([frames])

    def test_cadence_training_and_execution_do_not_trade_in_auction(self):
        for interval, expected, valuations in ((1,365,10),(5,73,2),(15,25,0),(30,12,0)):
            with self.subTest(interval=interval):
                tape = prepare(auction_rows(), interval)
                days = tape["sessions"]
                info = tape["diagnostics"]
                self.assertEqual(info["auction_dates"],[DAY])
                self.assertEqual((info["decisions"],info["valuation_only_steps"]),(expected,valuations))
                self.assertEqual(info["missing_minutes"],0)
                self.assertTrue(all(t["available"][11:16] <= "15:20" for f in days[0] for t in f["ticks"]))
                self.assertTrue(regular.verify_sessions(days,tape["digest"]))
                self.assertEqual(regular.fingerprint(days),tape["digest"])
                model = studio.learning.train(days,7,epochs=1,settle=liquidity.training_step(days,forward.DEFAULT))
                self.assertEqual(model["stats"]["usable_pairs"],expected)
                result = feedback.evaluate(days,"trade_q",7,model,trace=True)
                self.assertEqual(result["diagnostics"].get("valuation_only",0),valuations)
                self.assertEqual(result["trace"][-1]["next_marks"],dict.fromkeys(SYMBOLS,25000))
                for record in result["trace"][-valuations:] if valuations else ():
                    self.assertFalse(record["choices"] or record["orders"] or record["fills"])

    def test_compact_only_keeps_original_prints_and_reconstructs_full_marks(self):
        rows = auction_rows(4)
        tape = prepare(rows,5,end="2022-01-06",compact=True)
        self.assertTrue(all(len(bars)==381 for panel in tape["sessions"] for bars in panel.values()))
        plan = walk.folds(days=4,train_days=1,validation_days=1,test_days=1,gap_days=0,
                          holdout_days=1,window="rolling")
        worker = regular.Sealed(plan,json.loads(json.dumps(tape)))
        worker.replay_prefix()
        final = worker.open_final("a"*64)
        self.assertTrue(regular.verify_sessions(final,worker.fingerprint([3,4])))
        self.assertEqual(prepare(rows,5,end="2022-01-06")["sessions"][-1:],final)


class RegularHoldout(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rows = regular.demo_rows(4)
        cls.plan = walk.folds(days=4, train_days=1, validation_days=1, test_days=1, gap_days=0,
                              holdout_days=1, window="rolling")

    def test_prefix_has_no_final_observations(self):
        partial = prepare(self.rows[:3*390*3], 1, end="2022-01-05", compact=True)
        full = prepare(self.rows, 1, end="2022-01-06", compact=True)
        self.assertEqual(partial["day_digests"], full["day_digests"][:3])
        worker = regular.Sealed(self.plan, partial)
        worker.replay_prefix()
        for call in (worker.read, worker.fingerprint):
            with self.assertRaises(ValueError):
                call([2,4])
        with self.assertRaises(ValueError):
            worker.open_final("a"*64)

    def test_final_price_revision_never_rewrites_earlier_days(self):
        rows = deepcopy(self.rows)
        original = prepare(rows, 5, end="2022-01-06", compact=True)
        rows[-1]["volume"] += 1
        revised = prepare(rows, 5, end="2022-01-06", compact=True)
        self.assertNotEqual(original["digest"], revised["digest"])
        self.assertEqual(original["day_digests"][:3], revised["day_digests"][:3])
        self.assertEqual(regular.Sealed(self.plan, original).read([0,3]),
                         regular.Sealed(self.plan, revised).read([0,3]))

    def test_single_use_final_and_compact_replay_after_serialization(self):
        tape = prepare(self.rows, 30, end="2022-01-06", compact=True)
        worker = regular.Sealed(self.plan, json.loads(json.dumps(tape)))
        with self.assertRaises(ValueError):
            worker.open_final("a"*64)
        early = worker.read([0,1])
        early[0][0]["ticks"].clear()
        self.assertTrue(worker.read([0,1])[0][0]["ticks"])
        worker.replay_prefix()
        final = worker.open_final("a"*64)
        self.assertTrue(regular.verify_sessions(final, worker.fingerprint([3,4])))
        self.assertEqual(final, prepare(self.rows, 30, end="2022-01-06")["sessions"][-1:])
        with self.assertRaises(ValueError):
            worker.open_final("a"*64)
        with self.assertRaises(ValueError):
            worker.read([0,1])

    def test_mutating_compact_or_expanded_payload_cannot_change_registered_replay(self):
        for compact in (True, False):
            tape = prepare(self.rows, end="2022-01-06", compact=compact)
            worker = regular.Sealed(self.plan, tape)
            self.assertTrue(regular.verify_sessions(worker.read([0,1]), worker.fingerprint([0,1])))
            if compact:
                tape["sessions"][0][SYMBOLS[0]].pop()
            else:
                tape["sessions"][0][0]["ticks"].clear()
            with self.subTest(compact=compact), self.assertRaises(ValueError):
                worker.read([0,1])
            tape["order_enabled"] = True
            with self.assertRaises(ValueError):
                regular.Sealed(self.plan, tape)
