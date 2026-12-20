"""Phase 4.6.1 offline cohort, inclusion and receipt evidence."""
from copy import deepcopy
from dataclasses import asdict
import json
import unittest

from app import argos_cohort46 as cohort
from app import argos_studio as studio


EARLY = "2026-12-07T09:59:00+09:00"
NOW = "2026-12-07T10:00:00+09:00"
LATE = "2026-12-07T10:00:01+09:00"
CODES = [f"{i:06}" for i in range(1, 41)]


def member(code, **fields):
    return dict(dict(symbol=code, kind="member", source_version="test.v1", status="listed",
                     sector="A", liquidity="M", occurred=EARLY, collected=EARLY, available=EARLY,
                     ingest_seq=1), **fields)


def draw(records=None, **options):
    if records is None:
        records = [member(c) for c in CODES[:7]]
    return cohort.sample(records, at=NOW, input_cutoff=NOW, cutoff_seq=10, **options)


def complete(plan, **updates):
    names = plan["allocated"]
    return cohort.observe(plan, **dict(dict(requested=names, approved=names, received=names), **updates))


class CohortEvidence(unittest.TestCase):
    def test_late_correction_summary_and_sequence_tie(self):
        original = dict(kind="news", id="n", symbol=CODES[0], title="before", version=1,
                        occurred=EARLY, collected=NOW, available=NOW, ingest_seq=10, label=99)
        revised = dict(original, version=2, title="after", corrected=LATE, available=LATE,
                       collected=LATE, ingest_seq=11)
        delayed = dict(original, id="s", kind="summary", text="later", available=LATE)
        ambiguous = dict(original, id="a")
        del ambiguous["ingest_seq"]
        events = [revised, delayed, original, ambiguous, dict(original, id="b", ingest_seq=11)]
        before = cohort.freeze(events, NOW, 10)
        self.assertEqual([r["title"] for r in before], ["before"])
        self.assertNotIn("label", before[0])
        self.assertEqual(before, cohort.freeze([original], NOW, 10))
        self.assertEqual(cohort.freeze([original, revised], LATE, 11)[0]["title"], "after")

    def test_conflicting_versions_expired_signal_and_unconfirmed_bar(self):
        signal = dict(member(CODES[0]), kind="signal", id="s", score=2, expires=LATE)
        newer = dict(signal, version=2, expires=NOW)
        bar = dict(signal, kind="bar", confirmed=False)
        self.assertEqual(cohort.freeze([newer, bar, signal], NOW, 10), [])
        with self.assertRaises(ValueError):
            cohort.freeze([signal, dict(signal, score=3)], NOW, 10)

    def test_mandatory_candidate_then_one_of_four_replays(self):
        params = dict(held=CODES[:1], candidates=CODES[1:3])
        plan = draw(**params)
        self.assertEqual(plan, draw([member(c) for c in reversed(CODES[:7])], **params))
        self.assertEqual(len(plan["controls"]), 1)
        self.assertEqual(plan["allocated"], CODES[:3] + plan["controls"])
        for row in plan["rows"][3:]:
            self.assertEqual(row["pool"], CODES[3:7])
            self.assertEqual(row["probability"], .25)
            self.assertFalse(row["order_enabled"])
        self.assertEqual(plan, json.loads(json.dumps(plan)))

    def test_census_40_draw_four(self):
        plan = draw([member(c) for c in CODES])
        self.assertEqual(len(set(plan["controls"])), 4)
        self.assertTrue(all(r["probability"] == .1 for r in plan["rows"]))

    def test_control_replaced_and_later_approved_candidate(self):
        params = dict(held=CODES[:1], candidates=CODES[1:3])
        first = draw(**params)
        code = first["controls"][0]
        extra = next(c for c in CODES[3:7] if c != code)
        saturated = draw(**params, unconfirmed=[extra])
        self.assertEqual(saturated["controls"], [])
        self.assertEqual(saturated["zero_probability_strata"], 1)
        self.assertIsNone(cohort.control_mean(complete(saturated), {}))
        self.assertEqual(next(r for r in saturated["rows"] if r["symbol"] == code)
                         ["sampling_reason"], "capacity")
        changed = draw(candidates=[code])
        for plan, role in [(first, "control"), (changed, "candidate")]:
            self.assertEqual(next(r["role"] for r in plan["rows"] if r["symbol"] == code), role)

    def test_priority_overlap_and_shortage_are_explicit(self):
        plan = draw(held=CODES[:1], open_orders=CODES[:2], unconfirmed=CODES[2:3],
                    risk=CODES[3:4], candidates=CODES[4:6], designated=CODES[6:7], capacity=3)
        self.assertEqual(plan["mandatory"], CODES[:4])
        self.assertEqual(plan["rows"][0]["reasons"], ["held", "open_orders"])
        self.assertEqual(plan["allocated"], CODES[:3])
        self.assertEqual(plan["shortage"], 1)
        self.assertEqual(plan["rows"][3]["missing_reason"], "capacity")
        self.assertFalse(plan["controls"])

    def test_status_correction_unpublished_member_and_deferred(self):
        a, b, c, d, e = CODES[:5]
        rows = [member(a), member(a, version=2, available=LATE, status="delisted"),
                member(b, status="halted"), member(c, available=LATE),
                member(d), member(e, adjustment="v3", action="split")]
        plan = draw(rows, held=[b], candidates=[b, c], deferred=[d])
        self.assertEqual(plan["controls"], [a, e])
        self.assertIn(b, plan["allocated"])
        self.assertEqual([r["selection"] for r in plan["rows"]],
                         ["rejected", "excluded", "excluded", "deferred", "rejected"])
        self.assertEqual(plan["rows"][1]["exclusion"], "halted")
        self.assertEqual(plan["rows"][2]["exclusion"], "unknown_population")
        self.assertEqual(plan["rows"][-1]["member"]["adjustment"], "v3")

    def test_unequal_strata_and_missing_receipt(self):
        members = [member(c, sector="B" if i else "A") for i, c in enumerate(CODES[:5])]
        plan = draw(members, capacity=2)
        outcomes = dict(zip(plan["controls"], (10, 20)))
        self.assertEqual(cohort.control_mean(complete(plan), outcomes), 18)
        self.assertIsNone(cohort.control_mean(complete(plan, received=[]), outcomes))
        gap = complete(plan, restarted=plan["controls"])
        self.assertIsNone(cohort.control_mean(gap, outcomes))
        self.assertEqual(gap["rows"][0]["missing_reason"], "restart")
        self.assertIsNone(plan["rows"][0]["missing_reason"])

    def test_approval_is_distinct_from_request_and_receipt(self):
        plan = draw(capacity=3)
        a, b, c = plan["controls"]
        obs = cohort.observe(plan, requested=[a, b], approved=[a], received=[])
        self.assertEqual([r["missing_reason"] for r in obs["rows"] if r["allocated"]],
                         ["no_receipt", "rejected", "not_requested"])
        with self.assertRaises(ValueError):
            cohort.observe(plan, requested=[a], approved=[a], received=[c])

    def test_invalid_seed_capacity_time_or_roster_rejected(self):
        for args in (dict(seed=True), dict(capacity=-1), dict(held=["abc"]),
                     dict(candidates=[CODES[0]] * 2)):
            with self.subTest(args=args), self.assertRaises(ValueError):
                draw(**args)
        for change in (dict(occurred="10:00"), dict(ingest_seq=True), dict(status="maybe")):
            with self.subTest(change=change), self.assertRaises(ValueError):
                draw([member(CODES[0], **change)])


class StudioCohort(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.groups = studio._synthetic()

    def small(self):
        return {phase: [deepcopy(days[0][:2])] for phase, days in self.groups.items()}

    def test_synthetic_replay_and_no_future_effect(self):
        result = cohort.analyze(self.groups)
        self.assertEqual(cohort.analyze(json.loads(json.dumps(self.groups)), source="synthetic"), result)
        summary = result["summary"]
        self.assertTrue(summary["comparable"])
        self.assertEqual((summary["frames"], summary["eligible"], summary["received"]), (144, 864, 576))
        self.assertEqual(summary["controls"] + summary["candidates"], 576)
        self.assertEqual(summary["missing"], 0)
        self.assertFalse(summary["order_enabled"] or summary["external_requests"])
        changed = deepcopy(self.groups)
        changed["test"][0][0]["views"]["005930"]["bars"][-1]["close"] += 10
        fresh = cohort.analyze(changed)
        self.assertNotEqual(summary["digest"], fresh["summary"]["digest"])
        self.assertEqual([r for r in result["rows"] if r["period"] == "train"],
                         [r for r in fresh["rows"] if r["period"] == "train"])

    def test_unavailable_bars_gap_and_replay(self):
        groups = self.small()
        frame = groups["train"][0][0]
        frame["views"]["005930"]["bars"][-1]["available"] = LATE
        plan = cohort.analyze(groups)
        first = next(r for r in plan["rows"] if r["role"] == "control")
        self.assertEqual(plan["summary"]["deferred"], 1)
        frame["ticks"] = []
        frame["restarted"] = [first["symbol"]]
        result = cohort.analyze(groups)
        self.assertEqual(result, cohort.analyze(deepcopy(groups)))
        self.assertEqual([r["symbol"] for r in result["rows"] if r["allocated"]],
                         [r["symbol"] for r in plan["rows"] if r["allocated"]])
        self.assertFalse(result["summary"]["comparable"])
        self.assertEqual(result["summary"]["missing"], 4)
        self.assertEqual(sum(r["missing_reason"] == "restart" for r in result["rows"]), 1)

    def test_mandatory_overflow_blocks_comparison(self):
        groups = self.small()
        frame = groups["train"][0][0]
        frame["held"] = list(frame["views"])[:5]
        result = cohort.analyze(groups)
        self.assertFalse(result["summary"]["comparable"])
        self.assertEqual(result["summary"]["mandatory_shortage"], 1)
        self.assertEqual(result["summary"]["by_role"]["held"]["missing_pct"], 20)
        self.assertFalse(any(r["role"] == "control" for r in result["rows"] if r["period"] == "train"))

    def test_studio_history_from_disposable_archive(self):
        if __package__:
            from . import test_studio
        else:
            import test_studio
        fixture = test_studio.StudyTest()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.seed()
        payload = dict(config=test_studio.config(source="archive", run_ids=fixture.ids),
                       scope=asdict(fixture.scope), ledger_id=fixture.ledger_id)
        groups = studio._history(payload, lambda *_: None)
        result = cohort.analyze(groups, source="archive")
        self.assertEqual(result["summary"]["received"], 9)
        self.assertIsNone(result["summary"]["eligible"])
        self.assertFalse(result["summary"]["comparable"])

    def test_archive_shape_never_infers_population_or_approvals(self):
        groups = self.small()
        for days in groups.values():
            for f in days[0]:
                f["cutoff_seq"] = 10
                for view in f["views"].values():
                    view["cutoff_seq"] = 10
                    for bar in view["bars"] + view["minutes"]:
                        bar.pop("id")
                        bar["ingest_seq"] = 10
                for tick in f["ticks"]:
                    tick["ingest_seq"] = 11
        result = cohort.analyze(groups)
        summary = result["summary"]
        self.assertFalse(summary["population_known"] or summary["comparable"] or summary["controls"])
        self.assertIsNone(summary["approved"])
        self.assertEqual(summary["received"], 18)
        self.assertTrue(all(r["sector"] is r["probability"] is r["eligible"] is None for r in result["rows"]))
