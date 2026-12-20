"""Local, disposable history-store fixtures. No keys, provider, existing profile or network."""
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from app import argos_history_store as history
from app.argos_scope import open_scope
from app.argos_studio import Studio
from app.argos_timing import KST


def bar(**changes):
    return dict(dict(symbol="005930", date="2026-12-18", time="09:00", interval="1m",
                     open=100, high=105, low=99, close=104, volume=20), **changes)


HEADER = "symbol,date,time,interval,open,high,low,close,volume"
CSV = HEADER+"\r\n005930,2026-12-18,09:00,1m,100,105,99,104,20\r\n"


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.owner = Studio(open_scope(":memory:"), "a"*32)
        self.addCleanup(self.owner.close)
        self.store = history.Store(self.owner)
        self.clock = self.enterContext(patch.object(history, "_now"))
        self.clock.return_value = datetime(2026,12,21,9,30,tzinfo=KST)

    def save(self, *rows, **kwargs):
        return self.store.save(rows, source="csv", **kwargs)

    def test_csv_bom_line_endings_and_leading_zero_roundtrip(self):
        data = history.parse_csv("\ufeff"+CSV)
        self.assertEqual(data, [bar()])
        self.assertEqual(history.parse_csv(CSV.replace("\r\n","\n")), data)
        self.assertEqual(history.parse_csv(CSV.replace("005930", '"005930"')), data)
        summary = self.save(*data)
        self.assertEqual(self.store.export(summary["id"]), CSV)
        self.assertEqual(self.store.read(summary["id"]), dict(summary=summary, rows=data))
        self.assertRegex(summary["id"], "^[0-9a-f]{32}$")
        self.assertRegex(summary["digest"], "^[0-9a-f]{64}$")
        self.assertEqual(summary["symbols"], ["005930"])
        self.assertEqual((summary["count"],summary["days"],summary["gaps"]), (1,1,0))
        self.assertIsNone(summary["parent"])
        self.assertNotIn(self.owner.binding, str(summary))

    def test_reject_csv_shape_symbols_formula_control_text_and_numbers(self):
        wrong = [None, b"csv", "", HEADER, CSV+"\n", CSV.replace("open,", "close,"),
                 CSV.replace(",20", ",20,extra", 1), CSV.replace("005930", "005930\t"),
                 CSV.replace("005930", "００５９３０"), CSV.replace("005930", "5930"),
                 CSV.replace("005930", "=1+234"), CSV.replace("005930", '"005\r\n930"'),
                 CSV.replace("005930", "005\x00930"), CSV.replace("005930", "005\x7f930"),
                 CSV.replace("005930", '"005930'), CSV.replace("\r\n", "\r"),
                 CSV.replace("100,", "100.0,"), CSV.replace("105,", "+105,"),
                 CSV.replace("100,", "01,"), CSV.replace("100,", "1e2,"),
                 CSV.replace("100,", " 100,"), CSV.replace("104,20", "104,-1"),
                 CSV.replace("104,20", "104,9007199254740992"),
                 CSV+CSV.splitlines(True)[1].replace("1m","5m")]
        for i,text in enumerate(wrong):
            with self.subTest(index=i), self.assertRaises(ValueError):
                history.parse_csv(text)

    def test_no_plaintext_in_errors_or_failed_records(self):
        private = "SENSITIVE-EXAMPLE"
        for call in (lambda:history.parse_csv(CSV.replace("005930",private)),
                     lambda:self.save(bar(token=private)), lambda:self.store.read(private),
                     lambda:self.store.save([bar()],source=private)):
            with self.assertRaises(ValueError) as error:
                call()
            self.assertNotIn(private,str(error.exception))
            self.assertRegex(str(error.exception), "[가-힣]")
        self.assertEqual(self.store.list(), [])

    def test_input_shape_prices_volume_and_integer_bounds(self):
        cases = [dict(low=0), dict(high=99), dict(open=106), dict(close=98), dict(low=104),
                 dict(high=2**53), dict(volume=-1), dict(volume=2**53), dict(volume=False),
                 dict(open=True), dict(high=105.0), dict(close="104"), dict(extra="field"),
                 dict(symbol="abc123"), dict(symbol="1234567"), dict(symbol=" 05930"),
                 dict(interval="15m"), dict(interval=1), dict(date=None)]
        for bad in cases:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.save(bar(**bad))
        incomplete = bar()
        incomplete.pop("time")
        with self.assertRaises(ValueError):
            self.save(incomplete)
        out = self.save(bar(volume=0),bar(time="09:01", high=2**53-1, volume=2**53-1))
        self.assertEqual(out["count"],2)

    def test_reject_bad_calendar_times_and_mixed_frequency(self):
        for value in ("2026-12-19","2026-12-20","2026-02-29","20261218","2026-2-08","2026-12-22"):
            with self.subTest(date=value), self.assertRaises(ValueError):
                self.save(bar(date=value))
        for value in ("08:59","9:00","08:60","15:31","09:00:00","09:0x","15:30"):
            with self.subTest(time=value), self.assertRaises(ValueError):
                self.save(bar(time=value))
        for data in ([bar(interval="1d")], [bar(interval="5m",time="09:03")],
                     [bar(),bar(interval="5m")]):
            with self.assertRaises(ValueError):
                self.save(*data)
        self.assertFalse(self.store.list())

    def test_completion_cutoffs_intraday_and_single_closing_price(self):
        date = "2026-12-21"
        self.save(bar(date=date,time="09:29"))
        self.save(bar(date=date,time="09:25",interval="5m"))
        close = bar(date=date,time="15:30",low=100,high=100,close=100)
        daily = bar(date=date,time="00:00",interval="1d")
        for item in (bar(date=date,time="09:30"),bar(date=date,time="09:30",interval="5m"),close,daily):
            with self.assertRaises(ValueError):
                self.save(item)
        self.clock.return_value = datetime(2026,12,21,15,30,tzinfo=KST)
        self.assertEqual(self.save(bar(date=date,time="15:29"),close)["gaps"],0)
        self.assertEqual(self.save(daily)["interval"],"1d")
        self.assertEqual(self.save(bar(date=date,time="15:25",interval="5m"),dict(close,interval="5m"))["gaps"],0)

    def test_sorted_across_multiple_days_no_interpolation_or_session_assumption(self):
        original = [bar(time="09:20",interval="5m"),bar(time="09:05",interval="5m"),
                    bar(symbol="000660",time="09:05",interval="5m"),
                    bar(date="2026-12-17",time="15:20",interval="5m")]
        same = deepcopy(original)
        saved = self.store.save(iter(original), source="kiwoom_mock")
        self.assertEqual(original,same)
        self.assertEqual((saved["count"],saved["days"],saved["gaps"],saved["missing_symbol_days"]),(4,2,2,1))
        self.assertEqual((saved["start"],saved["end"]), ("2026-12-17","2026-12-18"))
        result = self.store.read(saved["id"])
        self.assertEqual(result["rows"], sorted(original,key=lambda r:(r["date"],r["time"],r["symbol"])))
        self.assertEqual(history.parse_csv(self.store.export(saved["id"])),result["rows"])

    def test_parent_increment_and_correction_are_immutable(self):
        base = self.save(bar(),bar(),bar(time="09:02"))
        self.assertEqual((base["added"],base["duplicates"],base["gaps"]),(2,1,1))
        parent = self.store.read(base["id"])
        child = self.save(bar(time="09:01"),bar(),parent=base["id"])
        self.assertEqual((child["added"],child["changed"],child["duplicates"],child["gaps"]),(1,0,1,0))
        self.assertEqual(child["parent"],base["id"])
        correction = self.save(bar(volume=23),parent=child["id"],replace=True)
        self.assertEqual((correction["added"],correction["changed"],correction["count"]),(0,1,3))
        self.assertNotEqual(correction["digest"],child["digest"])
        last = self.store.read(correction["id"])
        self.assertEqual(last["rows"],[bar(volume=23),bar(time="09:01"),bar(time="09:02")])
        self.assertEqual(self.store.read(base["id"]),parent)
        self.assertEqual(self.store.read(child["id"])["rows"][0],bar())
        self.assertEqual(self.store.list(),[correction,child,base])
        self.assertEqual(self.save(*last["rows"])["digest"],correction["digest"])

    def test_branch_and_multi_generation_overwrite(self):
        root = self.save(bar())
        latest = root
        for i in range(15):
            latest = self.save(bar(volume=i),parent=latest["id"],replace=True)
        fork = self.save(bar(time="09:01"),parent=root["id"])
        self.assertEqual(self.store.read(latest["id"])["rows"],[bar(volume=14)])
        self.assertEqual(self.store.read(fork["id"])["rows"],[bar(),bar(time="09:01")])

    def test_duplicate_import_never_creates_a_new_version(self):
        root = self.save(bar(),bar(time="09:01"))
        same = self.save(bar(time="09:01"),bar())
        self.assertTrue(same["unchanged"])
        self.assertEqual(same["id"],root["id"])
        self.assertEqual((same["duplicates"],same["added"],same["changed"]),(2,0,0))
        same = self.save(bar(),bar(),parent=root["id"])
        self.assertEqual((same["duplicates"],same["added"],same["changed"]),(2,0,0))
        self.assertEqual(self.store.list(),[root])

    def test_retry_same_addition_and_correction_reuses_original_child(self):
        root = self.save(bar())
        changes = [bar(time="09:01"),bar(volume=99)]
        added = self.save(*changes,parent=root["id"],replace=True)
        retry = self.save(*reversed(changes),parent=root["id"],replace=True)
        self.assertEqual(retry["id"],added["id"])
        self.assertEqual((retry["duplicates"],retry["added"],retry["changed"]),(2,0,0))
        self.assertEqual(self.store.list(),[added,root])

    def test_export_snapshot_digest_order_independent_strict_duplicates_no_write(self):
        root = self.save(bar())
        child = self.save(bar(time="09:01"),bar(volume=99),parent=root["id"],replace=True)
        rows = history.parse_csv(self.store.export(child["id"]))
        self.assertEqual(history.snapshot_digest(reversed(rows)),child["digest"])
        self.assertNotEqual(history.snapshot_digest(rows,"adjusted"),child["digest"])
        self.assertNotEqual(history.snapshot_digest(rows[:-1]),child["digest"])
        with self.assertRaises(ValueError):
            history.snapshot_digest(rows+rows)
        with self.assertRaises(ValueError):
            history.snapshot_digest(rows+[bar()])
        self.assertEqual(self.store.list(),[child,root])

    def test_ambiguous_duplicates_and_unapproved_replacement_roll_back(self):
        root = self.save(bar())
        with self.assertRaises(ValueError):
            self.save(bar(close=101),bar(),parent=root["id"],replace=True)
        with self.assertRaises(ValueError):
            self.save(bar(close=101),bar(date="2026-12-17"),parent=root["id"])
        with self.assertRaises(ValueError):
            self.save(bar(close=101),replace=True)
        self.assertEqual(self.store.list(),[root])
        self.assertEqual(self.store.read(root["id"])["rows"],[bar()])

    def test_reject_foreign_sources_adjustment_modes_and_intervals(self):
        root = self.save(bar())
        for source,basis,interval in (("demo","raw","1m"),("csv","adjusted","1m"),("csv","raw","5m")):
            with self.assertRaises(ValueError):
                self.store.save([bar(interval=interval)], parent=root["id"],source=source,basis=basis)
        for opts in (dict(basis="other"),dict(parent="f"*32),dict(parent=""),dict(replace=1)):
            with self.assertRaises(ValueError):
                self.save(bar(),**opts)
        adjusted = self.save(bar(),basis="adjusted")
        self.assertNotEqual(root["digest"],adjusted["digest"])
        demo = self.store.save([bar()],source="demo")
        self.assertNotEqual(root["id"],demo["id"])
        self.assertEqual(root["digest"],demo["digest"])

    def test_chunking_and_stream_merge_only_write_deltas(self):
        data = [bar(symbol=f"{n:06d}") for n in range(2*history._BATCH+1)]
        root = self.store.save(reversed(data),source="csv")
        changed = dict(data[-1], volume=123)
        delta = self.save(changed,parent=root["id"],replace=True)
        counts = dict(self.owner.memory.execute("SELECT dataset_id, count(*) FROM history_chunks GROUP BY dataset_id"))
        self.assertEqual(counts,{root["id"]:3, delta["id"]:1})
        self.assertEqual(self.store.read(root["id"])["rows"],data)
        self.assertEqual(self.store.read(delta["id"])["rows"],data[:-1]+[changed])

    def test_root_and_combined_count_bounds(self):
        with patch.object(history, "MAX_ROWS", 2):
            with self.assertRaises(ValueError):
                self.save()
            with self.assertRaises(ValueError):
                self.save(bar(),bar(),bar())
            root = self.save(bar(),bar(time="09:01"))
            with self.assertRaises(ValueError):
                self.save(bar(time="09:02"),parent=root["id"])
            self.assertEqual(self.store.list(),[root])

    def test_storage_failure_is_atomic_and_sanitized(self):
        root = self.save(bar())
        with patch.object(history.zlib, "compress",side_effect=RuntimeError("DO NOT EXPOSE")):
            with self.assertRaises(ValueError) as exc:
                self.save(bar(time="09:01"),parent=root["id"])
        self.assertNotIn("DO NOT EXPOSE",str(exc.exception))
        self.assertEqual(self.store.list(),[root])

    def test_corrupt_parent_even_if_superseded_or_chunk_missing(self):
        root = self.save(bar())
        child = self.save(bar(volume=21),parent=root["id"],replace=True)
        with self.owner.memory as db:
            db.execute("UPDATE history_chunks SET body=? WHERE dataset_id=?",
                       (history.zlib.compress(b"\x00"*52),root["id"]))
        for op in (self.store.read,self.store.export):
            with self.assertRaises(ValueError):
                op(child["id"])
        with self.assertRaises(ValueError):
            self.save(bar(time="09:01"),parent=child["id"])
        with self.owner.memory as db:
            db.execute("DELETE FROM history_chunks WHERE dataset_id=?",(root["id"],))
        with self.assertRaises(ValueError):
            self.store.list()

    def test_summary_tamper_and_binding_rejected(self):
        root = self.save(bar())
        with patch.object(self.owner,"binding","foreign"):
            with self.assertRaises(ValueError):
                self.store.list()
            with self.assertRaises(ValueError):
                self.store.read(root["id"])
        with self.owner.memory as db:
            db.execute("UPDATE history_datasets SET summary='{}'")
        with self.assertRaises(ValueError):
            self.store.list()

    def test_disk_reopen_and_legacy_database_isolation(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        scope = open_scope(folder/"연구.sqlite3")
        one = Studio(scope,"1"*32)
        self.addCleanup(one.close)
        store = history.Store(one)
        self.assertFalse(store.list())
        self.assertFalse(one.path.exists())
        root = store.save([bar()],source="demo")
        one.close()
        reopened = Studio(scope,"1"*32)
        self.addCleanup(reopened.close)
        self.assertEqual(history.Store(reopened).read(root["id"])["rows"],[bar()])
        self.assertEqual(reopened.state()["history"],[])
        other = Studio(scope,"2"*32)
        self.addCleanup(other.close)
        with self.assertRaises(ValueError):
            history.Store(other).list()


if __name__ == "__main__":
    unittest.main()
