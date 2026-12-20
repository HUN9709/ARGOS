"""Disposable research DBs and an in-process chart fixture, no broker or credentials."""
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import MagicMock, patch

from app import argos_history_kiwoom as api, argos_history_store as storage
from app.argos_history_bulk import Bulk
from app.argos_scope import open_scope
from app.argos_studio import Studio


DAY, PRIOR = "2026-12-18", "2026-12-17"
CODE, OTHER = "005930", "000660"
NOW = datetime.fromisoformat(DAY+"T16:00:00+09:00")
CURSOR = "private-server-header"


def bar(time="0900", day=DAY, **kwargs):
    return dict(dict(cntr_tm=day.replace("-", "")+time+"00", open_pric="10", high_pric="10",
                     low_pric="10", cur_prc="10", trde_qty="42"), **kwargs)


def session(day, step=1):
    return [bar(f"{9+t//60:02d}{t%60:02d}", day) for t in reversed(range(0,390,step))]


class BulkTest(unittest.TestCase):
    def setUp(self):
        self.open(open_scope(":memory:"))
        self.clock = self.enterContext(patch.object(api.kiwoom, "_now", return_value=NOW))
        self.enterContext(patch.object(storage, "_now", return_value=NOW))
        self.enterContext(patch.object(api.kiwoom, "HTTPSConnection", side_effect=AssertionError))
        self.page = self.enterContext(patch.object(api, "_page"))
        self.client = api.kiwoom.KiwoomMock("fixture-key", "fixture-secret")
        self.progress, self.stop = MagicMock(), Event()
        self.request = dict(confirmed=True, symbols=[CODE], start=DAY, end=DAY, interval="1m", max_pages=3)

    def open(self, scope):
        self.owner = Studio(scope, "a"*32)
        self.addCleanup(self.owner.close)
        self.store = storage.Store(self.owner)
        self.bulk = Bulk(self.store)

    def collect(self, **changes):
        return self.bulk.run(self.client, cancel=self.stop, progress=self.progress, **dict(self.request, **changes))

    def resume(self, job, **changes):
        opts = dict(dict(job_id=job["id"], confirmed=True, max_pages=3), **changes)
        return self.bulk.run(self.client, cancel=self.stop, progress=self.progress, **opts)

    def pause(self, **changes):
        self.page.side_effect = [([bar("0902")], CURSOR)]
        state = self.collect(max_pages=1, **changes)
        self.assertIsNone(state["summary"])
        self.assertEqual(state["job"]["status"], "paused")
        self.assertEqual(self.bulk.list()[0], state["job"])
        return state["job"]

    def test_permissions_budget_and_request_shape_before_provider_access(self):
        for change in (dict(confirmed=False), dict(confirmed=1), dict(symbols=[CODE]*2),
                       dict(symbols=[str(i).zfill(6) for i in range(21)]), dict(interval="15m"),
                       dict(max_pages=0), dict(max_pages=1001), dict(max_pages=True), dict(order=True),
                       dict(parent="f"*32), dict(job_id="a"*32), dict(start="2026-12-19")):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.collect(**change)
        with self.assertRaises(ValueError):
            self.bulk.run(object(), cancel=self.stop, progress=self.progress, **self.request)
        self.assertEqual(self.bulk.list(), [])
        self.page.assert_not_called()

    def test_two_symbols_32_days_split_at_31_day_boundaries(self):
        first = "2026-11-17"
        days = [(NOW-timedelta(days=i)).date() for i in range(32)]
        days = [d.isoformat() for d in days if d.weekday() < 5]
        recent = [row for d in days[:-1] for row in session(d, 5)]
        older = session(first, 5)
        self.page.side_effect = [([*recent, older[0]], CURSOR), (older, "")]*2
        result = self.collect(symbols=[CODE, OTHER], start=first, interval="5m", max_pages=4)
        self.assertEqual([(c.args[1], c.args[2], c.args[3], c.args[4]) for c in self.page.call_args_list],
                         [(code, day, 5, "") for code in (CODE, OTHER) for day in (DAY, first)])
        job, info = result["job"], result["summary"]
        self.assertEqual((job["pages"], job["rows"], job["skipped"], job["missing"]), (4, 3744, 2, 0))
        self.assertEqual((job["status"], job["dataset_id"], job["through"]), ("complete", info["id"], None))
        self.assertTrue(info["coverage"]["complete"])
        self.assertEqual((info["days"], info["count"], info["gaps"]), (24, 3744, 0))
        self.assertEqual(self.owner.memory.execute("SELECT count(*) FROM history_bulk_rows").fetchone(), (0,))

    def test_disk_restart_partial_day_replays_with_fresh_headers_and_explicit_consent(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        scope = open_scope(folder/"검증.sqlite3")
        self.open(scope)
        self.page.side_effect = [([bar(), bar("1450", PRIOR)], CURSOR)]
        job = self.collect(start=PRIOR, max_pages=1)["job"]
        self.assertEqual((job["since"], job["through"]), (PRIOR, PRIOR))
        self.assertFalse(self.store.list())
        self.owner.close()
        self.open(scope)
        self.assertEqual(self.bulk.list(), [job])
        for edit in (dict(confirmed=False), dict(confirmed=1), dict(max_pages=1001),
                     dict(start=DAY), dict(parent=None), dict(job_id="f"*32), dict(cursor=CURSOR)):
            with self.subTest(edit=edit), self.assertRaises(ValueError):
                self.resume(job, **edit)
        self.page.assert_called_once()
        self.page.side_effect = [([bar("1450", PRIOR), bar("0900", PRIOR)], "")]
        result = self.resume(job)
        self.assertEqual(self.page.call_args.args[1:5], (CODE, PRIOR, 1, ""))
        self.assertEqual(result["summary"]["count"], 3)
        self.assertEqual(result["job"]["duplicates"], 1)
        self.assertFalse(result["summary"]["coverage"]["complete"])
        with self.assertRaises(ValueError):
            self.resume(job)
        for private in ("fixture-key", "fixture-secret", CURSOR, "confirmed"):
            self.assertNotIn(private.encode(), self.owner.path.read_bytes())
            self.assertNotIn(private, str(self.bulk.list())+str(self.progress.call_args_list))
        self.assertEqual(self.page.call_count, 2)

    def test_complete_day_boundary_resumes_on_previous_date(self):
        self.page.side_effect = [([bar()], CURSOR)]
        job = self.collect(start=PRIOR, max_pages=1)["job"]
        self.assertEqual(job["through"], PRIOR)
        self.page.side_effect = [([bar(day=PRIOR)], "")]
        self.assertEqual(self.resume(job)["summary"]["count"], 2)
        self.assertEqual(self.page.call_args.args[1:5], (CODE, PRIOR, 1, ""))

    def test_closing_mark_is_bulk_only_and_requires_a_final_one_minute_print(self):
        bars = [bar("1530"), bar("1525"), bar()]
        self.page.return_value = bars, ""
        self.clock.return_value = NOW.replace(hour=15, minute=30, second=59)
        early = self.collect()["job"]
        self.assertEqual((early["rows"], early["closing_marks"], early["missing"]), (2, 0, 388))
        self.clock.return_value = NOW.replace(hour=15, minute=31)
        accepted = self.collect()["job"]
        self.assertEqual((accepted["rows"], accepted["closing_marks"], accepted["missing"]), (3, 1, 388))
        five = self.collect(interval="5m")["job"]
        self.assertEqual((five["rows"], five["closing_marks"], five["missing"]), (2, 0, 76))
        legacy = api.collect(self.client, cancel=self.stop, progress=self.progress,
                             **{k:v for k,v in self.request.items() if k != "confirmed"})
        self.assertEqual([r["time"] for r in legacy["rows"]], ["09:00", "15:25"])
        self.assertEqual(legacy["outside_session"], 1)
        self.page.return_value = [bar("1530", high_pric="11"),bar()], ""
        invalid = self.collect()["job"]
        self.assertEqual((invalid["closing_marks"], invalid["skipped"], invalid["missing"]), (0, 1, 389))

    def test_391_row_chunk_survives_checkpoint_and_export_with_no_negative_gap(self):
        bars = [bar("1530"), *session(DAY)]
        self.page.side_effect = [(bars, CURSOR), (bars, "")]
        job = self.collect(max_pages=1, symbols=[CODE,OTHER])["job"]
        self.assertEqual((job["status"], job["symbol"], job["rows"], job["closing_marks"], job["missing"]),
                         ("paused", OTHER, 391, 1, 390))
        result = self.resume(job)
        info = result["summary"]
        self.assertEqual((result["job"]["closing_marks"], info["count"], info["gaps"]), (2, 782, 0))
        self.assertTrue(info["coverage"]["complete"])
        self.assertEqual(info["coverage"]["missing"], 0)
        rows = self.store.read(info["id"])["rows"]
        self.assertEqual([(r["symbol"], r["time"]) for r in rows[-2:]],
                         [(OTHER, "15:30"), (CODE, "15:30")])
        self.assertEqual(storage.parse_csv(self.store.export(info["id"])), rows)
        self.assertEqual(storage.snapshot_digest(rows, "raw"), info["digest"])

    def test_closing_overlap_is_unique_and_does_not_fill_a_missing_minute(self):
        self.page.side_effect = [([bar("1530")], CURSOR)]
        job = self.collect(max_pages=1)["job"]
        self.assertEqual((job["rows"], job["closing_marks"], job["missing"]), (1, 1, 390))
        self.page.side_effect = [([bar("1530", trde_qty="99"),bar()], "")]
        with self.assertRaisesRegex(ValueError, "거래량"):
            self.resume(job)
        self.assertEqual(self.bulk.list(), [job])
        self.page.side_effect = [([bar("1530"), *session(DAY)[10:]], "")]
        result = self.resume(job)
        job = result["job"]
        self.assertEqual((job["rows"],job["closing_marks"],job["missing"],job["duplicates"]), (381,1,10,1))
        self.assertEqual(result["summary"]["coverage"]["missing"], 10)
        self.assertFalse(result["summary"]["coverage"]["complete"])

    def test_older_paused_job_remains_visible_beyond_recent_hundred(self):
        job = self.pause()
        self.page.side_effect = [([], "")]*101
        for _ in range(101):
            self.collect()
        listed = self.bulk.list()
        self.assertEqual(len(listed),101)
        self.assertEqual(listed[-1],job)
        self.assertTrue(all(j["status"] == "complete" for j in listed[:-1]))
        self.page.side_effect = [([bar("0902"), bar()], "")]
        self.assertEqual(self.resume(job)["summary"]["count"], 2)
        self.assertEqual(len(self.bulk.list()),100)

    def test_cancel_after_commit_preserves_only_validated_page_and_symbol(self):
        self.progress.side_effect = lambda *_:self.stop.set()
        self.page.side_effect = [([bar()], "")]
        job = self.collect(symbols=[CODE, OTHER])["job"]
        self.assertEqual((job["pages"], job["rows"], job["symbol"]), (1, 1, OTHER))
        self.assertFalse(self.store.list())
        self.page.assert_called_once()
        self.stop.clear()
        self.progress.side_effect = None
        self.page.side_effect = [([bar()], "")]
        self.assertEqual(self.resume(job)["summary"]["symbols"], sorted([CODE, OTHER]))
        self.assertEqual(self.page.call_args.args[1], OTHER)

    def test_cancel_during_request_does_not_publish_even_if_last_page(self):
        def cancel(*_):
            self.stop.set()
            return [bar()], ""
        self.page.side_effect = cancel
        state = self.collect()
        self.assertEqual((state["job"]["rows"], state["job"]["pages"]), (0, 0))
        self.assertFalse(self.store.list())
        self.assertIsNone(state["summary"])

    def test_freeze_cutoff_across_resume_and_no_fabricated_rows(self):
        self.clock.return_value = NOW.replace(hour=9, minute=3)
        job = self.pause()
        self.clock.return_value = NOW
        self.page.side_effect = [([bar("0903"),bar("0902"),bar("0901"),bar(),bar("0859")], "")]
        result = self.resume(job)
        self.assertEqual((result["job"]["skipped"], result["job"]["duplicates"]), (2,1))
        self.assertEqual(result["summary"]["count"], 3)
        self.assertEqual(result["summary"]["coverage"]["missing"], 387)
        self.page.side_effect = [([], "")]
        empty = self.collect()
        self.assertIsNone(empty["summary"])
        self.assertEqual(empty["job"]["status"], "complete")
        self.assertTrue(empty["job"]["reason"])
        self.assertEqual(len(self.store.list()), 1)

    def test_conflicting_overlap_rolls_back_entire_page(self):
        job = self.pause()
        self.page.side_effect = [([bar("0903"),bar("0902", trde_qty="43"),bar()], "")]
        with self.assertRaisesRegex(ValueError, "거래량"):
            self.resume(job)
        self.assertFalse(self.store.list())
        self.assertEqual(self.bulk.list(), [job])
        self.page.side_effect = [([bar("0902"),bar()], "")]
        self.assertEqual(self.resume(job)["summary"]["count"], 2)

    def test_incremental_parent_deduplication_and_conflict_immutability(self):
        self.page.side_effect = [([bar()], "")]
        base = self.collect()["summary"]
        args = dict(parent=base["id"])
        with self.assertRaises(ValueError):
            self.collect(interval="5m", **args)
        self.page.side_effect = [([bar("0901"),bar()], "")]*2
        child = self.collect(**args)["summary"]
        self.assertEqual((child["added"], child["duplicates"], child["parent"]), (1,1,base["id"]))
        retry = self.collect(**args)["summary"]
        self.assertTrue(retry["unchanged"])
        self.assertEqual((retry["id"], retry["duplicates"]), (child["id"], 2))
        self.page.side_effect = [([bar(trde_qty="1")], "")]
        with self.assertRaises(ValueError):
            self.collect(**args)
        self.assertEqual(self.store.list(), [child, base])
        self.assertEqual(self.store.read(base["id"])["rows"][0]["volume"], 42)

    def test_rate_limit_or_bad_continuation_does_not_retry_or_advance_checkpoint(self):
        for failure in (api.KiwoomError("rate"), ([bar("0901")], CURSOR), ([bar("0903")], "")):
            self.page.side_effect = [([bar("0902")], CURSOR), failure]
            with self.subTest(failure=failure), self.assertRaises(api.KiwoomError):
                self.collect()
            self.assertEqual(self.page.call_count, 2)
            self.assertEqual(self.bulk.list()[0]["rows"], 1)
            self.assertFalse(self.store.list())
            self.page.reset_mock()

    def test_tampered_stage_or_wrong_profile_rejected_before_network(self):
        job = self.pause()
        with patch.object(self.owner, "binding", "other"), self.assertRaises(ValueError):
            self.resume(job)
        with self.owner.memory as db:
            db.execute("UPDATE history_bulk_rows SET value=zeroblob(52)")
        with self.assertRaises(ValueError):
            self.resume(job)
        with self.owner.memory as db:
            db.execute("DELETE FROM history_bulk_rows")
        with self.assertRaises(ValueError):
            self.resume(job)
        with self.owner.memory as db:
            db.execute("UPDATE history_bulk_jobs SET body='{}'")
        with self.assertRaises(ValueError):
            self.bulk.list()
        self.page.assert_called_once()

    def test_final_checkpoint_write_failure_rolls_back_publication(self):
        job = self.pause()
        self.page.side_effect = [([bar()], "")]
        with patch.object(self.bulk, "_write", side_effect=RuntimeError), self.assertRaises(RuntimeError):
            self.resume(job)
        self.assertEqual(self.bulk.list(), [job])
        self.assertFalse(self.store.list())
        self.page.side_effect = [([bar()], "")]
        self.assertEqual(self.resume(job)["summary"]["count"], 2)

    def test_count_limit_including_parent_rolls_back_without_truncation(self):
        with patch.object(storage, "MAX_ROWS", 1):
            self.page.side_effect = [([bar("0901"),bar()], ""), ([bar()], ""), ([bar("0901")], "")]
            with self.assertRaises(ValueError):
                self.collect()
            self.assertFalse(self.store.list())
            base = self.collect()["summary"]
            with self.assertRaises(ValueError):
                self.collect(parent=base["id"])
            self.assertEqual(self.store.list(), [base])

    def test_1000_page_budget_per_approval_and_cumulative_coverage(self):
        first = "2026-12-16"
        rows = session(DAY)+session(PRIOR)+session(first)
        self.page.side_effect = [([row], f"p{i}") for i,row in enumerate(rows[:1000])]
        job = self.collect(start=first, max_pages=1000)["job"]
        self.assertEqual(self.page.call_count, 1000)
        self.assertEqual((job["pages"], job["rows"], job["through"]), (1000,1000,first))
        self.assertFalse(self.store.list())
        self.page.side_effect = [(session(first), "")]
        result = self.resume(job, max_pages=1)
        self.assertEqual(self.page.call_count, 1001)
        self.assertEqual(result["summary"]["coverage"]["pages"], 1001)
        self.assertTrue(result["summary"]["coverage"]["complete"])
        self.assertEqual(result["summary"]["count"], 1170)


if __name__ == "__main__":
    unittest.main()
