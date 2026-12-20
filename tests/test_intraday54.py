"""Read-only intraday evidence checks. Every file lives under a temporary directory."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from app.argos_feed_archive import Archive, last_trade, result, tape
from app.argos_modules import load
from app.argos_observe_store import Journal
from app.argos_scope import open_scope, policy
from tools.verify_intraday import existing_profile, verify


ROOT = Path(__file__).resolve().parents[1]
RID = "a" * 32
A, B = "005930", "000660"


class IntradayVerificationTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name) / "합성 원장.sqlite3"

    def capture(self, source="normal", *, profile=None, app_verified=False, rehearsal=False,
                complete=True, timed=False, change=None):
        self.scope = open_scope(self.base, **(profile or {}))
        with closing(load("trading.portfolio").Portfolio(self.scope.db)) as ledger:
            ledger_id = ledger.snapshot()["account_id"]
        self.ledger_id = ledger_id
        plan = tape.plan(symbols=[A, B], capacity=2)
        events = tape.demo(plan, "gap" if source == "gap" else "normal", momentum=True)
        if not complete:
            events.pop()
        last = last_trade(next(e for e in reversed(events) if e["kind"] == "tick"))
        meta = dict(run_id=RID, format="feed.v2", source=source, wait_ms=2000,
                    started="2026-12-18T08:59:00+09:00", last_saved_at=events[-1]["available"])
        feed = result(meta, tape.replay(plan, events), last, complete)
        binding = policy.fingerprint("feed.v1", self.scope.context("feed").namespace("history"), ledger_id)
        with closing(Archive(self.scope.db, binding)) as archive:
            archive.checkpoint(feed, events, b"")
            self.feed_db = archive.path
        module = load("investment.observation")
        account = dict(day="2026-12-18", cash=10_000_000, available=10_000_000, reserved=0,
                       positions={}, sellable={}, open_orders=[], version=0)
        facts = dict(feed, rehearsal=rehearsal)
        completed = None
        if timed:
            completed = facts["completed_at"] = {d["occurred"]: d["deadline"] for d in feed["decisions"]}
        evaluation = module.evaluate(facts, account)
        assessment = dict(module.assess(feed), live=False, passed=False)
        entry = dict(session="synthetic",
                     context=dict(external=False, before_stop=False, rehearsal=rehearsal, completed=completed),
                     report=dict(run_id=RID, source=source, started=feed["started"],
                                 complete=complete, verified=False, last_seq=feed["last_seq"],
                                 segments=feed["segments"], gaps=feed["gaps"], quality=feed["quality"],
                                 evaluation=evaluation, assessment=assessment, observation_passed=False,
                                 missed=feed["stats"]["missing"], observed_before_stop=False,
                                 order_enabled=False, external_requests=0,
                                 rehearsal=load("trading.rehearsal").simulate(evaluation, "normal", used=set())
                                 if rehearsal else None))
        if change:
            change(entry)
        with closing(Journal(self.scope, ledger_id)) as journal:
            self.observation_db = journal.path
            journal.save(entry)
            if app_verified:
                journal.verified(entry, dict(entry["report"], verified=True))

    def files(self):
        return {p.name: (p.stat().st_mtime_ns, p.read_bytes())
                for p in self.base.parent.rglob("*") if p.is_file()}

    @staticmethod
    def reviewed_stream(entry):
        # Model the journal fields after a restart. All events are still local test fixtures.
        entry["context"].update(external=True, before_stop=True, valid_before_stop=True)
        entry["report"].update(observed_before_stop=True, observation_passed=True)
        entry["report"]["assessment"].update(live=True, passed=True)

    def test_existing_profile_reads_only_the_selected_ledger_and_rejects_other_databases(self):
        aliases = dict(owner="team", account="temp")
        self.capture(profile=aliases)
        before = self.files()
        self.assertEqual(existing_profile(self.base, **aliases), (self.scope, self.ledger_id))
        with self.assertRaises(sqlite3.DatabaseError):
            existing_profile(self.base)
        self.assertEqual(self.files(), before)
        with closing(sqlite3.connect(self.scope.db)) as db:
            db.execute("PRAGMA application_id = 0")
        with self.assertRaises(ValueError):
            existing_profile(self.base, **aliases)

    def test_cli_named_profile_no_mutation_and_no_account_projection(self):
        profile = dict(owner="team", account="temp")
        self.capture(profile=profile, app_verified=True)
        before = self.files()
        command = [sys.executable, "-B", str(ROOT / "tools" / "verify_intraday.py"),
                   "--db", str(self.base), "--owner", "team", "--account", "temp", "--run-id", RID]
        output = subprocess.run(command, capture_output=True, check=True, timeout=20).stdout.decode("utf8")
        self.assertNotIn(self.ledger_id, output)
        self.assertNotIn("10000000", output)
        report = json.loads(output)
        self.assertTrue(report["verified"] and report["app_verified"] and report["no_send"])
        self.assertFalse(report["live"] or report["phase523_passed"] or report["phase53_passed"])
        self.assertFalse(report["restart_verified"])
        self.assertEqual((report["valid"], report["scheduled"], report["approved"]), (4, 6, 2))
        self.assertEqual(report["pairs_by_symbol"], {A: 2, B: 2})
        self.assertEqual([b["cutoff_seq"] for b in report["evidence"][A]["bars"]], [11, 19])
        self.assertEqual([b["volume"] for b in report["evidence"][A]["bars"]], [12, 16])
        self.assertEqual(report["evidence"][B]["decision"]["approved"], 10)
        self.assertEqual(report["decision_differences"], 0)
        self.assertEqual(report["versions"]["observation"], "observation.v1")
        self.assertEqual(report["quality"][B]["received"]["count"], 12)
        self.assertEqual(self.files(), before)

    def test_stream_name_and_replayed_timings_are_insufficient_for_live_credit(self):
        self.capture(source="stream", timed=True, app_verified=True)
        report = verify(self.base, RID)
        self.assertEqual((report["valid"], report["pairs"], report["latency"]["count"]), (4, 4, 6))
        self.assertFalse(report["live"] or report["restart_verified"] or report["phase53_passed"])
        self.assertTrue(report["remaining"])

    def test_reviewed_pair_and_timing_still_require_explicit_valid_before_stop(self):
        for index, flag in enumerate((None, False, 1, "true")):
            with self.subTest(flag=flag):
                self.base = self.base.with_name(f"case-{index}.sqlite3")

                def change(entry):
                    self.reviewed_stream(entry)
                    if flag is None:
                        del entry["context"]["valid_before_stop"]
                    else:
                        entry["context"]["valid_before_stop"] = flag

                self.capture(source="stream", timed=True, app_verified=True, change=change)
                report = verify(self.base, RID)
                self.assertTrue(report["phase523_passed"] and report["observed_before_stop"])
                self.assertFalse(report["valid_before_stop"] or report["phase53_passed"])
                self.assertIn("수집 중지 전 유효 판단 완료 미확인", report["remaining"])

    def test_valid_before_stop_does_not_replace_measured_completion(self):
        self.capture(source="stream", app_verified=True, change=self.reviewed_stream)
        report = verify(self.base, RID)
        self.assertTrue(report["phase523_passed"] and report["valid_before_stop"])
        self.assertFalse(report["phase53_passed"])
        self.assertEqual(report["latency"]["count"], 0)

    def test_consistent_review_and_measured_pre_stop_decision_meet_both_checks(self):
        self.capture(source="stream", timed=True, app_verified=True, change=self.reviewed_stream)
        report = verify(self.base, RID)
        self.assertTrue(report["valid_before_stop"] and report["phase523_passed"] and report["phase53_passed"])
        self.assertEqual(report["decision_differences"], 0)

    def test_gap_never_uses_late_chart_revisions(self):
        self.capture("gap")
        report = verify(self.base, RID)
        self.assertEqual((report["valid"], report["pairs"], report["deferred"]), (0, 0, 6))
        self.assertEqual(report["evidence"], {})
        self.assertEqual(report["stats"]["corrections"], 1)
        self.assertFalse(report["app_verified"])

    def test_incomplete_archive_only_verifies_the_stored_prefix(self):
        self.capture(complete=False)
        report = verify(self.base, RID)
        self.assertTrue(report["verified"])
        self.assertFalse(report["complete"] or report["phase523_passed"])
        self.assertTrue(any("저장된 순번" in item for item in report["remaining"]))

    def test_rehearsal_replay_never_invokes_the_broker(self):
        from unittest.mock import patch
        self.capture(rehearsal=True)
        with patch.object(load("trading.rehearsal"), "simulate", side_effect=AssertionError):
            report = verify(self.base, RID)
        self.assertEqual((report["external_requests"], report["local_requests"]), (0, 3))
        self.assertFalse(report["live"])

    def test_missing_alias_run_and_database_never_create_files(self):
        self.capture()
        before = self.files()
        for path, rid, options in [(self.base, RID, {"account": "other"}), (self.base, "b" * 32, {}),
                                   (self.base, "../bad", {}), (self.base.with_suffix(".missing"), RID, {})]:
            with self.assertRaises((sqlite3.DatabaseError, ValueError)):
                verify(path, rid, **options)
        self.assertEqual(self.files(), before)

    def test_observation_checksum_and_scope_mismatch_are_rejected(self):
        self.capture()
        with closing(Journal(self.scope, "other", readonly=True)) as journal:
            with self.assertRaises(sqlite3.DatabaseError):
                journal.read(RID)
        with closing(sqlite3.connect(self.observation_db)) as db, db:
            db.execute("UPDATE decisions SET digest=zeroblob(32)")
        with self.assertRaises(ValueError):
            verify(self.base, RID)

    def test_feed_chain_mismatch_is_rejected(self):
        self.capture()
        with closing(sqlite3.connect(self.feed_db)) as db, db:
            db.execute("UPDATE batches SET payload=zeroblob(32)")
        with self.assertRaises(ValueError):
            verify(self.base, RID)

    def test_recomputed_whole_evaluation_must_match_even_if_stored_digest_is_valid(self):
        def alter(entry):
            entry["report"]["evaluation"]["rows"][2]["approved"] -= 1
        self.capture(change=alter)
        with self.assertRaises(ValueError):
            verify(self.base, RID)

    def test_missing_completion_cannot_silently_change_the_decision(self):
        def remove(entry):
            entry["context"]["completed"] = None
        self.capture(source="stream", timed=True, change=remove)
        with self.assertRaises(ValueError):
            verify(self.base, RID)

    def test_order_request_disqualifies_no_send_evidence(self):
        self.capture(change=lambda entry: entry["report"].update(external_requests=1))
        report = verify(self.base, RID)
        self.assertEqual(report["external_requests"], 1)
        self.assertFalse(report["no_send"] or report["phase523_passed"] or report["phase53_passed"])
