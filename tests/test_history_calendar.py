"""KST session planning and point-in-time boundaries, with no network or account."""
from copy import deepcopy
import json
import unittest

from app import argos_calendar as cal


DAY = "2024-07-01"
OPEN = f"{DAY},*,open,,,2024-06-28T16:00,시장-1"
LATE_OPEN = f"{DAY},*,special,10:00,15:30,2024-06-28T16:00,시장-2"
SUSPEND = f"{DAY},005930,halt,,,2024-07-01T08:59,공시-1"
PART = f"{DAY},005930,halt,10:03,10:40,2024-07-01T08:59,공시-2"


def calendar(*rows):
    return cal.parse_csv("\n".join((cal.HEADER, *rows)))


def plan(data, symbols=("005930",), start=DAY, end=DAY):
    return cal.plan(data, symbols=symbols, start=start, end=end)


class CalendarInput(unittest.TestCase):
    def test_bom_crlf_order_and_json_round_trip(self):
        regular = calendar(OPEN, PART)
        reordered = cal.parse_csv("\ufeff" + "\r\n".join((cal.HEADER, PART, OPEN, "")))
        self.assertEqual(regular, reordered)
        cal.check(json.loads(json.dumps(regular)))
        self.assertNotEqual(regular["digest"], calendar(OPEN, PART.replace("공시-2", "공시-3"))["digest"])
        self.assertNotEqual(regular["digest"], calendar(OPEN, PART.replace("08:59", "08:58"))["digest"])

    def test_malformed_csv_does_not_echo_user_data(self):
        for value in (None, 1, " ", cal.HEADER, "bad\n" + OPEN,
                      cal.HEADER + "\n" + OPEN + ",extra",
                      cal.HEADER + '\n"hidden',
                      cal.HEADER + "\n" + OPEN.replace("시장-1", '"hidden\r\nline"'),
                      cal.HEADER + "\n" + OPEN + "\x00hidden",
                      cal.HEADER + "\n" + OPEN.replace("시장-1", "https://hidden/"),
                      cal.HEADER + "\n" + OPEN.replace("시장-1", "=hidden"),
                      cal.HEADER + "\n" + OPEN.replace("시장-1", ""),
                      cal.HEADER + "\n" + OPEN.replace("시장-1", "a" * 65),
                      cal.HEADER + "\n" + (OPEN + "\n") * (cal.MAX_EVENTS + 1)):
            with self.subTest(n=len(str(value))):
                with self.assertRaises(ValueError) as error:
                    cal.parse_csv(value)
                self.assertNotIn("hidden", str(error.exception))

    def test_invalid_times_dates_and_event_scope(self):
        for row in (OPEN.replace(DAY, "2024-02-31"), OPEN.replace(DAY, "2024-06-30"),
                    OPEN.replace(DAY, "20240701"), OPEN.replace("06-28", "06-31"),
                    OPEN.replace("16:00", "16:00Z"), OPEN.replace("16:00", "16:0"),
                    OPEN.replace("T16:00", " 16:00"), OPEN.replace("16:00", "24:00"),
                    OPEN.replace("*", "005930"), OPEN.replace("open", "special"),
                    OPEN.replace("open", "holiday"), LATE_OPEN.replace("special", "closed"),
                    PART.replace("005930", "*"), PART.replace("005930", "5930"),
                    PART.replace("halt", "rights"), PART.replace("10:03", ""),
                    PART.replace("10:03", "10:40"), PART.replace("10:40", "10:60"),
                    PART.replace("10:40", "10:02"), SUSPEND.replace("005930", "００５９３０")):
            with self.subTest(row=row), self.assertRaises(ValueError):
                calendar(row)

    def test_conflicting_market_sessions_and_halts(self):
        closed = OPEN.replace("open", "closed")
        action = SUSPEND.replace("halt", "split")
        for rows in ((OPEN, OPEN), (OPEN, closed), (closed, SUSPEND), (PART, PART),
                     (PART, SUSPEND), (action, action), (PART.replace("10:03", "08:50"),),
                     (PART.replace("10:03", "09:50"), LATE_OPEN),
                     (PART.replace("10:40", "15:31"),),
                     (PART, PART.replace("10:03,10:40", "10:39,11:30"))):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                calendar(*rows)

    def test_frozen_calendar_is_rechecked_on_use(self):
        value = calendar(OPEN, PART)
        for changes in (dict(version="other"), dict(extra=True), dict(digest="0" * 64),
                        dict(events=list(reversed(value["events"]))), dict(events=[{}]),
                        dict(events=[None]), dict(events=[dict(value["events"][0], source="new")])):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                plan(dict(value, **changes))
        intact = deepcopy(value)
        plan(value)["details"][0]["event"] = "closed"
        self.assertEqual(value, intact)

    def test_invalid_range_and_symbols(self):
        for args in (dict(start="invalid"), dict(end="2024-06-30"), dict(end="9999-12-31"),
                     dict(symbols=[]), dict(symbols=[None]), dict(symbols="005930"),
                     dict(symbols=["005930", "005930"]), dict(symbols=["005930.KS"])):
            with self.subTest(args=args), self.assertRaises(ValueError):
                plan(None, **args)


class CalendarSessions(unittest.TestCase):
    def test_krx_example_has_closure_and_delayed_open_only_when_supplied(self):
        selection = dict(start="2024-12-30", end="2025-01-02")
        result = plan(cal.parse_csv(cal.EXAMPLE_CSV), **selection)
        self.assertFalse(result["blocked"])
        self.assertEqual(result["closed_dates"], ["2024-12-31", "2025-01-01"])
        self.assertEqual(result["special_dates"], ["2025-01-02"])
        self.assertEqual(result["unknown_dates"], [])
        self.assertEqual(result["sessions"], [
            dict(date="2024-12-30", start="09:00", end="15:30", known=True),
            dict(date="2025-01-02", start="10:00", end="15:30", known=True)])
        self.assertEqual(len(plan(None, **selection)["unknown_dates"]), 4)

    def test_unspecified_weekdays_never_become_confirmed_or_closed(self):
        selection = dict(start="2024-06-28", end="2024-07-02")
        self.assertEqual(plan(None, **selection), plan(cal.parse_csv(""), **selection))
        result = plan(calendar(OPEN), **selection)
        self.assertEqual(result["weekends"], ["2024-06-29", "2024-06-30"])
        self.assertEqual(result["unknown_dates"], ["2024-06-28", "2024-07-02"])
        self.assertEqual(result["closed_dates"], [])
        self.assertEqual([s["known"] for s in result["sessions"]], [False, True, False])

    def test_unsupported_special_hours_are_not_truncated(self):
        for times in ("08:55,15:30", "10:00,16:30", "10:02,15:30", "10:00,10:50"):
            with self.subTest(times=times):
                result = plan(calendar(LATE_OPEN.replace("10:00,15:30", times)))
                self.assertEqual(result["unsupported_dates"], [DAY])
                self.assertEqual(result["sessions"], [])
                self.assertEqual(result["closed_dates"], [])
        short = plan(calendar(LATE_OPEN.replace("15:30", "10:55")))
        self.assertEqual(short["sessions"][0]["end"], "10:55")

    def test_full_or_partial_halt_excludes_only_affected_common_panel(self):
        for row in (SUSPEND, PART):
            with self.subTest(row=row):
                data = calendar(OPEN, row)
                result = plan(data, symbols=["000660", "005930"])
                self.assertFalse(result["blocked"])
                self.assertEqual(result["halt_dates"], [DAY])
                self.assertEqual(result["sessions"], [])
                self.assertEqual(result["closed_dates"], [])
                self.assertEqual(result["details"][1]["start"], row.split(",")[3])
                self.assertEqual(plan(data, symbols=["000660"]), plan(calendar(OPEN)))
        self.assertEqual(plan(calendar(SUSPEND))["unknown_dates"], [DAY])

    def test_multiple_distinct_halting_periods_have_one_excluded_day(self):
        second = PART.replace("10:03,10:40", "10:40,11:00")
        third = PART.replace("005930", "000660")
        result = plan(calendar(second, third, PART), symbols=["000660", "005930"])
        self.assertEqual(result["halt_dates"], [DAY])
        self.assertEqual(len(result["details"]), 3)

    def test_block_late_or_same_minute_notice_even_for_delayed_session(self):
        for row in (SUSPEND.replace("08:59", "09:00"), PART.replace("08:59", "10:02"),
                    LATE_OPEN.replace("2024-06-28T16:00", DAY + "T09:01"),
                    OPEN.replace("open", "closed").replace("06-28", "07-02")):
            with self.subTest(row=row):
                result = plan(calendar(row))
                self.assertTrue(result["blocked"])
                self.assertIn("개장", result["reason"])
                self.assertEqual(result["late_dates"], [DAY])
                self.assertFalse(result["details"][0]["pre_open"])
                self.assertEqual(result["sessions"], [])

    def test_actions_require_splitting_the_raw_price_window(self):
        for kind in ("split", "reverse_split", "dividend", "rights"):
            with self.subTest(kind=kind):
                data = calendar(SUSPEND.replace("halt", kind))
                result = plan(data, start="2024-06-28", end="2024-07-02")
                self.assertTrue(result["blocked"])
                self.assertIn("권리변동", result["reason"])
                self.assertEqual(result["action_dates"], [DAY])
                self.assertFalse(plan(data, symbols=["000660"])["blocked"])
                self.assertFalse(plan(data, start="2024-06-28", end="2024-06-28")["blocked"])
                self.assertFalse(plan(data, start="2024-07-02", end="2024-07-02")["blocked"])

    def test_actions_covered_even_when_effective_date_not_tradable(self):
        action = SUSPEND.replace("halt", "rights")
        closed = OPEN.replace("open", "closed")
        self.assertTrue(plan(calendar(closed, action))["blocked"])
        weekend = action.replace(DAY, "2024-06-30")
        result = plan(calendar(weekend), start="2024-06-28")
        self.assertTrue(result["blocked"])
        self.assertEqual(result["action_dates"], ["2024-06-30"])
