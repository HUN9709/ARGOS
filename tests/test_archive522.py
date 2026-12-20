"""Synthetic archive fixtures. No ledger, credentials, network or wall-clock waits."""
from contextlib import closing
from datetime import datetime, timedelta
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import zlib

from app.argos_feed_archive import Archive, last_trade, pack, result, tape
from app.argos_modules import load
from app.argos_scope import open_scope


A, B = "005930", "000660"
BASE = datetime.fromisoformat("2026-12-18T09:00:00+09:00")
RID = "a" * 32
PLAN = tape.plan(held=[A], symbols=[A, B])


def at(seconds):
    return (BASE + timedelta(seconds=seconds)).isoformat()


def control(kind, seconds):
    return dict(kind=kind, collected=at(seconds))


def tick(seconds, cumulative, price=100, *, symbol=A, volume=1, receipt=None):
    received = (seconds if receipt is None else receipt) + .1
    return dict(kind="tick", symbol=symbol, occurred=at(seconds), price=price, volume=volume,
                cumulative=cumulative, collected=at(received), available=at(received + .01))


def report(events, complete=False, **options):
    last = next((last_trade(e) for e in reversed(events) if e["kind"] == "tick" and not e["duplicate"]), None)
    meta = dict(run_id=RID, source="stream", started=at(-1), wait_ms=2000,
                format="feed.v2", last_saved_at=events[-1]["available"])
    meta.update(options)
    return result(meta, tape.replay(PLAN, events), last, complete)


class ArchiveTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "archive"
        self.store = Archive(self.path, "synthetic")
        self.addCleanup(self.store.close)

    def save(self, rows, **options):
        events = tape.normalize(PLAN, rows)
        saved = report(events, True, **options)
        self.store.checkpoint(saved, events, b"")
        return saved

    @patch("app.argos_feed_archive.SEGMENT_SIZE", 3)
    def test_continuous_replay_and_restart_across_partial_batches_and_segments(self):
        rows = [control("subscribed", -1), tick(0, 1), tick(30, 2), tick(30, 2),
                tick(30, 2, 120), tick(300, 3), control("clock", 302), control("stop", 310)]
        events = tape.normalize(PLAN, rows)
        previous, start = b"", 0
        for end in (1, 3, 4, 6, 8):
            saved = report(events[:end], end == len(events))
            previous = self.store.checkpoint(saved, events[start:end], previous)
            start = end
        self.assertEqual((saved["segments"], saved["last_seq"]), (3, 8))
        self.assertEqual((saved["stats"]["duplicates"], saved["stats"]["corrections"]), (1, 1))
        self.assertEqual(self.store.conn.execute(
            "SELECT first_seq,last_seq FROM segments ORDER BY segment").fetchall(), [(1, 3), (4, 6), (7, 8)])
        self.store.close()
        with closing(Archive(self.path, "synthetic")) as reopened:
            self.assertEqual(reopened.read(RID, verify=True), dict(saved, verified=True))
            first, pending = reopened.derive(RID, "5m")
            self.assertEqual((first["volume"], first["close"], first["complete"]), (2, 120, True))
            self.assertFalse(pending["complete"])

    @patch("app.argos_feed_archive.SEGMENT_SIZE", 3)
    def test_crossing_a_segment_or_skipping_rows_is_rejected_before_writing(self):
        events = tape.normalize(PLAN, [control("subscribed", -1), tick(0, 1), tick(10, 2), tick(20, 3)])
        for batch in (events, events[1:3], events[:1] + events[2:3]):
            with self.subTest(seq=[e["seq"] for e in batch]), self.assertRaises(sqlite3.DatabaseError):
                self.store.checkpoint(report(events[:batch[-1]["seq"]]), batch, b"")
        self.assertEqual(self.store.recent(), [])

    def test_transport_fields_cannot_enter_normalized_batches(self):
        events = tape.normalize(PLAN, [control("subscribed", -1), tick(0, 1)])
        with self.assertRaises(sqlite3.DatabaseError):
            self.store.checkpoint(report(events), [events[0], dict(events[1], raw="extra")], b"")
        self.assertFalse(Path(self.store.path).exists())

    def test_identity_plan_and_stopped_incomplete_prefix_cannot_be_reused(self):
        events = tape.normalize(PLAN, [control("subscribed", -1), tick(0, 1), control("stop", 30)])
        head = self.store.checkpoint(report(events[:1]), events[:1], b"")
        for change in (dict(started=at(0)), dict(source="history"), dict(wait_ms=3000),
                       dict(plan=tape.plan(symbols=[A])), dict(last_seq=20), dict(verified=True)):
            with self.subTest(change=change), self.assertRaises(sqlite3.DatabaseError):
                self.store.checkpoint(dict(report(events[:2]), **change), events[1:2], head)
        head = self.store.checkpoint(report(events), events[1:], head)
        extra = dict(events[1], seq=4)
        with self.assertRaises(sqlite3.DatabaseError):
            self.store.checkpoint(dict(report(events), last_seq=4, stats={"events": 4}), [extra], head)
        self.assertEqual(self.store.read(RID, verify=True), dict(report(events), verified=True))

    @patch("app.argos_feed_archive.SEGMENT_SIZE", 2)
    def test_all_indexes_and_segments_are_checked_before_returning_derived_data(self):
        events = tape.normalize(PLAN, [control("subscribed", -1), tick(0, 1), tick(300, 2), control("clock", 302)])
        head = self.store.checkpoint(report(events[:2]), events[:2], b"")
        self.store.checkpoint(report(events), events[2:], head)
        db = self.store.conn
        for mutation in ("DELETE FROM segments WHERE segment=1",
                         "UPDATE segments SET first_seq=4 WHERE segment=2",
                         "UPDATE segments SET last_seq=1 WHERE segment=1",
                         "UPDATE segments SET days=x'00' WHERE segment=2",
                         "UPDATE segments SET closed=1 WHERE segment=1",
                         "UPDATE segments SET chain=x'00' WHERE segment=1",
                         "UPDATE batches SET payload=x'00' WHERE seq=1",
                         "UPDATE batches SET seq=4 WHERE seq=3",
                         "INSERT INTO batches SELECT id,8,payload FROM batches WHERE seq=3"):
            with self.subTest(sql=mutation):
                db.execute(mutation)
                try:
                    with self.assertRaises(ValueError):
                        self.store.derive(RID, "1m")
                finally:
                    db.rollback()
        self.assertTrue(self.store.read(RID, verify=True)["verified"])

    def test_storage_reports_review_only_and_page_limit_preserves_last_checkpoint(self):
        policy = self.store.storage()
        self.assertEqual(policy, dict(bytes=0, limit_bytes=2 * 1024**3, review_days=90,
                                      review_due=False, automatic_delete=False))
        self.assertFalse(Path(self.store.path).exists())
        events = tape.normalize(PLAN, [control("subscribed", -1), *(tick(i, i + 1) for i in range(1000))])
        first, final = [report(events[:n], started="2020-01-01T09:00:00+09:00") for n in (1, len(events))]
        head = self.store.checkpoint(first, events[:1], b"")
        policy = self.store.storage()
        self.assertTrue(policy["review_due"])
        with patch("app.argos_feed_archive.LIMIT_BYTES", policy["bytes"]), self.assertRaises(sqlite3.OperationalError):
            self.store.checkpoint(final, events[1:], head)
        self.assertEqual(self.store.read(RID, verify=True), dict(first, verified=True))
        self.store.checkpoint(final, events[1:], head)
        self.assertEqual(self.store.read(RID, verify=True), dict(final, verified=True))

    def test_legacy_database_keeps_stop_sealed_bar_without_creating_a_v2_decision(self):
        # Fixed pre-5.2.1 summary. A stop at the boundary used to seal the last trade.
        events = tape.normalize(PLAN, [control("subscribed", -1), tick(0, 1), control("stop", 300)])
        bar = dict(symbol=A, occurred=at(300), collected=at(300), available=at(300), historical=False,
                   version=1, open=100, high=100, low=100, close=100, volume=1, eligible=True)
        stats = dict(events=3, ticks=1, duplicates=0, corrections=0, missing=0, gaps=0, bars=1,
                     p50_ms=100.0, p95_ms=100.0, suggested_wait_ms=110)
        saved = dict(run_id=RID, source="stream", started=at(-1), wait_ms=2000, plan=PLAN, gaps=[],
                     stats=stats, bars=[bar], last_tick=last_trade(events[1]), complete=True, verified=False)
        summary = pack(saved)
        payload = zlib.compress(pack(events), 2)
        chain = hashlib.sha256(payload).digest()
        checksum = hashlib.sha256(b"synthetic" + summary + chain).digest()
        with closing(sqlite3.connect(self.store.path)) as db, db:
            db.execute("CREATE TABLE feed_scope(binding TEXT PRIMARY KEY)")
            db.execute("INSERT INTO feed_scope VALUES ('synthetic')")
            db.execute("CREATE TABLE runs(id TEXT PRIMARY KEY,source,started,summary,chain,checksum)")
            db.execute("CREATE TABLE batches(id,seq,payload,PRIMARY KEY(id,seq))")
            db.execute("INSERT INTO runs VALUES (?,?,?,?,?,?)", (RID, "stream", at(-1), summary, chain, checksum))
            db.execute("INSERT INTO batches VALUES (?,?,?)", (RID, 1, payload))
        with closing(Archive(self.path, "synthetic", readonly=True)) as reader:
            self.assertEqual(reader.read(RID, verify=True), dict(saved, verified=True))
            self.assertFalse(reader.conn.execute("SELECT 1 FROM sqlite_master WHERE name='segments'").fetchall())
        self.assertEqual(self.store.read(RID, verify=True), dict(saved, verified=True))
        with self.assertRaises(ValueError):
            self.store.derive(RID, "5m")
        self.save([control("subscribed", -1), tick(0, 1), control("stop", 300)], run_id="b" * 32)
        self.assertEqual(self.store.read("b" * 32, verify=True)["decisions"], [])
        self.assertEqual(self.store.read(RID), saved)

    def test_derivation_is_independent_of_deadline_history_and_duplicates(self):
        original = tick(30, 2, 110)
        saved = self.save([control("subscribed", -1), tick(0, 1), original, original, tick(60, 3, 105),
                           tick(300, 4, 90), control("clock", 302), tick(30, 2, 130, receipt=310),
                           tick(900, 5, 150), control("stop", 910)])
        for interval, count, close, volume in (("1m", 4, 130, 2), ("5m", 3, 105, 3), ("15m", 2, 90, 4)):
            with self.subTest(interval=interval):
                bars = self.store.derive(RID, interval)
                self.assertEqual(len(bars), count)
                first = bars[0]
                self.assertEqual((first["open"], first["high"], first["close"], first["volume"]),
                                 (100, 130, close, volume))
                self.assertTrue(first["complete"])
                self.assertFalse(bars[-1]["complete"])
        day, = self.store.derive(RID, "1d")
        self.assertEqual((day["volume"], day["close"], day["complete"]), (5, 150, False))
        self.assertEqual(saved["decisions"], self.store.read(RID, verify=True)["decisions"])
        decision = next(d for d in saved["decisions"] if d["symbol"] == A)
        self.assertEqual(decision["bar"]["high"], 110)
        with self.assertRaises(ValueError):
            self.store.derive(RID, "2m")

    def test_incomplete_coverage_disconnect_and_volume_conflicts_are_flagged(self):
        self.save([control("subscribed", 10), tick(20, 1), tick(60, 2), tick(60, 2, volume=2),
                   tick(120, 3), control("disconnect", 150), control("reconnect", 155),
                   tick(165, 4), tick(180, 5), tick(240, 6), control("stop", 350)])
        self.assertEqual([r["complete"] for r in self.store.derive(RID, "1m")],
                         [False, False, False, True, False])

    def test_moved_trade_counts_once_and_quarantines_both_intervals(self):
        self.save([control("subscribed", -1), tick(0, 1), tick(30, 2), tick(90, 3),
                   tick(120, 4), tick(65, 2, 130, receipt=130), tick(180, 5)])
        bars = self.store.derive(RID, "1m")
        self.assertEqual([b["volume"] for b in bars], [1, 2, 1, 1])
        self.assertEqual([b["complete"] for b in bars], [False, False, True, False])
        self.assertEqual((bars[1]["open"], bars[1]["version"]), (130, 2))

    def test_skipped_next_bucket_is_not_confirmation(self):
        self.save([control("subscribed", -1), tick(0, 1), tick(120, 2), tick(180, 3)])
        bars = self.store.derive(RID, "1m")
        self.assertEqual([b["complete"] for b in bars], [False, True, False])

    def test_daily_coverage_and_cumulative_resets_are_isolated_by_symbol_and_day(self):
        self.save([control("subscribed", -1), tick(0, 1), tick(1, 1, symbol=B), tick(23400, 2),
                   tick(86400, 1), control("stop", 86402)])
        days = self.store.derive(RID, "1d")
        self.assertEqual([(b["symbol"], b["day"], b["volume"], b["complete"]) for b in days],
                         [(B, "2026-12-18", 1, False), (A, "2026-12-18", 2, True),
                          (A, "2026-12-19", 1, False)])
        saved_days, = self.store.conn.execute("SELECT days FROM segments").fetchone()
        self.assertEqual(json.loads(saved_days), ["2026-12-18", "2026-12-19"])

    def test_history_is_never_a_trade_source(self):
        chart = dict(kind="bar", symbol=A, occurred=at(300), collected=at(600), available=at(600),
                     open=101, high=110, low=100, close=100, volume=20)
        self.save([chart, control("stop", 610)], source="history")
        self.assertEqual(self.store.derive(RID, "5m"), [])


class DeriveCliTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.base = self.folder / "시험 원장.sqlite3"

    def cli(self, owner="local", account="default"):
        script = Path(__file__).resolve().parents[1] / "tools" / "derive_feed.py"
        return subprocess.run([sys.executable, "-B", str(script), "--db", str(self.base),
                               "--owner", owner, "--account", account, "--run-id", RID,
                               "--interval", "5m"], capture_output=True, timeout=15, cwd=self.folder)

    def files(self):
        return {p: (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
                for p in self.folder.rglob("*")}

    def test_readonly_cli_uses_same_feed_binding_for_default_and_named_scopes(self):
        from app.argos_feed import Feed

        for owner, account in (("local", "default"), ("tester", "named")):
            scope = open_scope(self.base, owner=owner, account=account)
            with closing(load("trading.portfolio").Portfolio(scope.db)) as ledger:
                ledger_id, = ledger.db.execute("SELECT account_id FROM account").fetchone()
            events = tape.normalize(PLAN, [control("subscribed", -1), tick(0, 1), tick(300, 2)])
            with closing(Feed(scope, ledger_id, vault=object())) as feed:
                feed.archive.checkpoint(report(events), events, b"")
                expected = feed.archive.derive(RID, "5m")
                path = feed.archive.path
            before = self.files()
            process = self.cli(owner, account)
            self.assertEqual(process.returncode, 0, process.stderr)
            self.assertEqual(json.loads(process.stdout), dict(run_id=RID, interval="5m", bars=expected))
            self.assertEqual(before, self.files())
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("UPDATE feed_scope SET binding='foreign'")
            failed = self.cli(owner, account)
            self.assertEqual((failed.returncode, failed.stdout), (1, b""))

    def test_missing_ledgers_profiles_and_archives_are_never_created(self):
        for owner in ("local", "tester"):
            self.assertEqual(self.cli(owner).returncode, 1)
            self.assertEqual(self.files(), {})
        with closing(load("trading.portfolio").Portfolio(self.base)):
            pass
        before = self.files()
        failed = self.cli()
        self.assertEqual((failed.returncode, failed.stdout), (1, b""))
        self.assertEqual(before, self.files())
