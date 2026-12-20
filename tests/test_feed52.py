"""5.2 capture, replay and archive integration. Only synthetic data, temporary DBs and fakes."""
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta
import json
from pathlib import Path
import shutil
import sqlite3
import time
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase
from unittest.mock import patch
import zlib

from app.argos_engine import Session
from app.argos_feed import Capture, Feed, adapter, exposure
from app.argos_feed_archive import Archive, BAD, tape
from app.argos_scope import open_scope


A, B, C, D, E = "005930", "000660", "005380", "035420", "035720"
BASE = datetime.fromisoformat("2026-12-18T09:00:00+09:00")


def at(seconds, ms=0):
    return (BASE + timedelta(seconds=seconds, milliseconds=ms)).isoformat()


def subscribe(seconds=-1):
    return dict(kind="subscribed", collected=at(seconds))


def trade(seconds, cumulative):
    return dict(kind="tick", symbol=A, occurred=at(seconds), collected=at(seconds, 100),
                available=at(seconds, 115), price=90000 + cumulative, volume=1, cumulative=cumulative)


def chart(symbol, end):
    return dict(kind="bar", symbol=symbol, occurred=at(end), collected=at(1200), available=at(1200, 1),
                open=90_000, high=90_100, low=89_900, close=90_100, volume=500)


class FakeVault:
    enabled = True

    def __init__(self):
        self.registered = True
        self.reads = 0

    def exists(self):
        return self.registered

    def read(self):
        self.reads += 1
        return "fixture-public-marker", "fixture-private-marker"


class Client:
    """The fake has no trading methods and cannot reach the network."""

    def __init__(self):
        self.auth = 0
        self.queries = []
        self.subscriptions = []
        self.ready = Event()

    def authenticate(self):
        self.auth += 1

    def bars(self, symbol):
        self.queries.append(symbol)
        return [chart(symbol, 300), chart(symbol, 600)]

    def stream(self, symbols, stop):
        self.subscriptions.append(tuple(symbols))
        yield subscribe()
        yield trade(0, 1)
        yield trade(300, 2)
        self.ready.set()
        if not stop.wait(5):
            raise AssertionError("The test did not request a stop")


class FeedTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name) / "시험 원장.sqlite3"
        self.vault, self.client = FakeVault(), Client()
        self.account = dict(positions={}, open_orders=[])
        self.new_feed()

    def new_feed(self, db=":memory:", account="default"):
        scope = open_scope(db, account=account)
        with closing(Session(scope.db)) as session:
            ledger_id = session.account["account_id"]
        self.feed = Feed(scope, ledger_id, vault=self.vault, client_factory=lambda *_: self.client)
        self.addCleanup(self.feed.close)
        return self.feed

    def send(self, action, **kw):
        body = dict(action=action, revision=self.feed.revision)
        if action in ("history", "stream", "demo"):
            body.update(symbols=[A, B], risk=[], capacity=2, wait_ms=2000)
        if action == "demo":
            body["scenario"] = "normal"
        body.update(kw)
        return self.feed.command(self.account, body)

    def wait(self, *, failed=False):
        self.feed.thread.join(timeout=5)
        self.assertFalse(self.feed.thread.is_alive(), "capture failed to terminate")
        state = self.feed.state(self.account)
        self.assertFalse(state["busy"])
        self.assertFalse(state["connected"])
        self.assertEqual(bool(state["error"]), failed, state["error"])
        return state

    def finish(self, action, **kw):
        self.send(action, **kw)
        return self.wait()["report"]

    def verify(self, report):
        saved = self.finish("verify", run_id=report["run_id"])
        self.assertEqual(saved, dict(report, verified=True))
        return saved

    def test_local_runs_and_replay_skip_vault_read_and_client(self):
        self.vault.registered = False
        normal = self.finish("demo")
        self.assertEqual(normal["stats"]["events"], 27)
        self.assertEqual(normal["format"], "feed.v2")
        self.assertEqual([d["cutoff_seq"] for d in normal["decisions"]], [11,11,19,19,25,25])
        self.assertIsNone(normal["stats"]["suggested_wait_ms"])
        self.assertEqual(normal["stats"]["bars"], 6)
        self.assertTrue(all(row["eligible"] for row in normal["bars"]))
        self.verify(normal)
        gap = self.finish("demo", scenario="gap", wait_ms=365)
        self.assertEqual(gap["stats"]["missing"], 2)
        self.assertEqual(gap["stats"]["corrections"], 1)
        self.assertEqual(gap["stats"]["duplicates"], 1)
        self.assertEqual(sum(b["eligible"] for b in gap["bars"]), 4)
        self.assertTrue(all(not b["eligible"] for b in gap["bars"] if b["historical"]))
        self.verify(gap)
        state = self.feed.state(self.account, normal["run_id"])
        self.assertEqual(state["report"], normal)
        self.assertEqual([x["run_id"] for x in state["recent"]], [gap["run_id"], normal["run_id"]])
        self.assertEqual((self.vault.reads, self.client.auth), (0, 0))

    def test_no_registration_no_network_no_archive(self):
        self.vault.registered = False
        for action in ("history", "stream"):
            with self.assertRaises(ValueError):
                self.send(action)
        self.assertEqual(self.vault.reads, 0)
        self.assertFalse(self.feed.state(self.account)["recent"])

    def test_required_exposure_and_risk_outrank_interest_even_in_history(self):
        self.account = dict(positions={B: 3, E: 0}, open_orders=[
            dict(symbol=A, status="OPEN"), dict(symbol=A, status="CANCELLING"),
            dict(symbol=C, status="UNKNOWN")])
        original = deepcopy(self.account)
        self.assertEqual(exposure(self.account), ([B], [A], [C]))
        self.assertEqual(self.feed.state(self.account)["required"], sorted([A, B, C]))
        with self.assertRaises(ValueError):
            self.send("history", symbols=[E], risk=[D], capacity=3)
        self.assertEqual(self.vault.reads, 0)
        report = self.finish("history", symbols=[E], risk=[D], capacity=4)
        self.assertEqual(self.client.queries, sorted([A, B, C, D]))
        self.assertEqual(report["plan"]["waiting"], [E])
        self.assertEqual(report["plan"]["reasons"][D], ["risk"])
        self.assertEqual(report["plan"]["reasons"][C], ["unknown"])
        self.assertEqual(report["stats"]["bars"], 8)
        self.assertTrue(all(b["historical"] and not b["eligible"] for b in report["bars"]))
        self.assertIsNone(report["stats"]["p95_ms"])
        self.assertIsNone(report["stats"]["suggested_wait_ms"])
        self.assertIsNone(report["last_tick"])
        self.assertEqual(self.account, original)
        self.verify(report)
        self.assertEqual(self.client.auth, 1)

    def test_history_rejects_current_settings_after_new_exposure(self):
        before = self.feed.state(self.account)
        self.account["positions"][C] = 1
        with self.assertRaises(ValueError):
            self.send("history", revision=before["revision"], capacity=3)
        self.assertEqual(self.vault.reads, 0)
        self.assertGreater(self.feed.revision, before["revision"])

    def test_strict_options_cannot_select_another_account_or_action(self):
        for fields in (dict(symbols=[A, A]), dict(symbols=[1]), dict(risk=""), dict(capacity=True),
                       dict(symbols=[]), dict(wait_ms=60001), dict(wait_ms=True), dict(revision=True),
                       dict(owner="other"), dict(environment="live"), dict(account="other"),
                       dict(symbols=["A"+A]), dict(secret="fixture-private-marker")):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                self.send("history", **fields)
        for action in ("submit", "cancel", "amend", "stop", "buy", "sell"):
            with self.assertRaises(ValueError):
                self.send(action)
        self.assertEqual(self.vault.reads, 0)
        self.assertIsNone(self.feed.thread)

    def test_temporary_archive_is_fresh_and_only_exposes_latest_twenty_runs(self):
        ids = [self.finish("demo", symbols=[A])["run_id"] for _ in range(22)]
        latest = self.feed.state(self.account)["recent"]
        self.assertEqual([row["run_id"] for row in latest], ids[-20:][::-1])
        self.assertEqual(self.feed.state(self.account, ids[0])["report"]["run_id"], ids[0])
        self.feed.close()
        self.new_feed()
        self.assertFalse(self.feed.state(self.account)["recent"])
        self.assertFalse(self.base.exists())

    def test_profile_restart_replay_and_isolation_of_copied_archive(self):
        first = self.new_feed(self.base, "alpha")
        old = self.finish("demo", scenario="gap")
        first.close()
        restored = self.new_feed(self.base, "alpha")
        self.assertEqual(restored.state(self.account)["report"], old)
        self.verify(old)
        restored.close()
        peer = self.new_feed(self.base, "beta")
        self.assertEqual(peer.state(self.account)["recent"], [])
        with self.assertRaises(ValueError):
            peer.state(self.account, old["run_id"])
        peer.close()
        shutil.copyfile(first.archive.path, peer.archive.path)
        self.new_feed(self.base, "beta")
        with self.assertRaises(sqlite3.DatabaseError):
            self.feed.state(self.account)
        self.assertEqual(self.vault.reads, 0)

    def test_restore_after_interruption_never_restarts_client(self):
        feed = self.new_feed(self.base)
        seen = []
        capture = Capture(feed.archive, "stream", tape.plan(symbols=[A]), 2000, seen.append)
        capture.append(subscribe())
        capture.append(trade(0, 1))
        capture.save(False)
        self.assertFalse(seen[-1]["complete"])
        feed.close()
        restored = self.new_feed(self.base)
        state = restored.state(self.account)
        self.assertIn("중단", state["message"])
        self.assertEqual(state["report"], seen[-1])
        self.assertEqual(state["active"], "idle")
        self.verify(seen[-1])
        self.assertEqual((self.vault.reads, self.client.auth), (0, 0))

    def test_controller_never_persists_private_values_or_raw_client_error(self):
        self.new_feed(self.base)
        marker = "fixture-private-marker"
        with patch.object(self.client, "bars", side_effect=RuntimeError(marker)):
            self.send("history")
            failed = self.wait(failed=True)
        self.assertEqual(failed["error"], BAD)
        self.assertNotIn(marker, json.dumps(failed))
        with patch.object(self.client, "bars", return_value=[dict(chart(A, 300), extra=marker)]):
            self.send("history")
            rejected = self.wait(failed=True)
        self.assertFalse(rejected["recent"])
        self.assertNotIn(marker, json.dumps(rejected))
        report = self.finish("history")
        self.verify(report)
        self.assertNotIn(marker, json.dumps(self.feed.state(self.account)))
        db = self.feed.archive.conn
        self.assertNotIn(marker, "".join(db.iterdump()))
        for (payload,) in db.execute("SELECT payload FROM batches"):
            self.assertNotIn(marker.encode(), zlib.decompress(payload))

    def test_partial_history_after_network_error_is_replayable_but_incomplete(self):
        def fetch(symbol):
            if symbol == B:
                raise adapter.KiwoomError("network")
            return [chart(symbol, 300)]
        with patch.object(self.client, "bars", side_effect=fetch):
            self.send("history")
            report = self.wait(failed=True)["report"]
        self.assertEqual([b["symbol"] for b in report["bars"]], [A])
        self.assertFalse(report["complete"])
        self.verify(report)

    def test_stream_stops_and_writes_final_checkpoint_without_overlapping_jobs(self):
        self.send("stream", symbols=[A])
        self.assertTrue(self.client.ready.wait(3))
        self.assertTrue(self.feed.state(self.account)["connected"])
        for action in ("demo", "history", "stream", "delete"):
            with self.assertRaises(ValueError):
                self.send(action)
        self.send("stop")
        report = self.wait()["report"]
        self.assertTrue(report["complete"])
        self.assertEqual(report["stats"]["ticks"], 2)
        self.assertEqual(report["last_tick"], dict(symbol=A, price=90002, occurred=at(300)))
        self.assertEqual(self.client.subscriptions, [(A,)])
        self.verify(report)

    def test_stream_cancels_when_required_instruments_change(self):
        self.send("stream", symbols=[A])
        self.assertTrue(self.client.ready.wait(3))
        self.account["positions"][B] = 1
        self.feed.sync(self.account)
        state = self.wait(failed=True)
        self.assertIn("필수", state["error"])
        self.assertEqual(state["required"], [B])
        self.assertFalse(state["report"]["complete"])
        self.assertEqual(state["report"]["plan"]["active"], [A])
        self.assertEqual(self.client.subscriptions, [(A,)])
        self.verify(state["report"])

    def test_shutdown_during_stream_joins_worker_and_restart_is_idle(self):
        active = self.new_feed(self.base)
        self.send("stream", symbols=[A])
        self.assertTrue(self.client.ready.wait(3))
        active.close()
        self.assertFalse(active.thread.is_alive())
        self.assertIsNone(active.archive.conn)
        self.assertIsNone(active.client)
        restored = self.new_feed(self.base)
        state = restored.state(self.account)
        self.assertFalse(state["busy"] or state["connected"])
        self.assertEqual(state["report"]["stats"]["ticks"], 2)
        self.verify(state["report"])
        self.assertEqual(self.client.subscriptions, [(A,)])

    def test_stream_reconnect_reuses_subscription_and_preserves_one_gap(self):
        class Reconnecting(Client):
            def stream(self, symbols, stop):
                self.subscriptions.append(tuple(symbols))
                if len(self.subscriptions) == 1:
                    yield subscribe()
                    yield trade(0, 1)
                    yield trade(300, 2)
                    raise adapter.KiwoomError("network")
                yield subscribe(350)
                yield trade(405, 3)
                yield trade(600, 4)
                yield trade(900, 5)
                self.ready.set()
                stop.wait(5)

        self.client = Reconnecting()
        def clock():
            return at([0, 310, 920][len(self.client.subscriptions)])
        with patch("app.argos_feed.now", clock):
            self.send("stream", symbols=[A])
            self.assertTrue(self.client.ready.wait(4))
            self.send("stop")
            report = self.wait()["report"]
        self.assertEqual(self.client.subscriptions, [(A,), (A,)])
        self.assertEqual(report["gaps"], [dict(start=at(310), end=at(350))])
        self.assertEqual(report["stats"]["missing"], 1)
        self.assertEqual([b["occurred"] for b in report["bars"]], [at(300), at(900)])
        self.verify(report)

    def test_stream_keeps_subscription_across_storage_boundary_and_no_auth_retry(self):
        with patch("app.argos_feed_archive.SEGMENT_SIZE", 3), patch("app.argos_feed.now", return_value=at(301)):
            self.send("stream", symbols=[A])
            self.assertTrue(self.client.ready.wait(2))
            self.send("stop")
            state = self.wait()["report"]
            self.assertEqual((state["last_seq"], state["segments"]), (4, 2))
            self.verify(state)
        self.assertEqual(state["stats"]["ticks"], 2)
        self.assertEqual(self.client.subscriptions, [(A,)])
        with patch.object(self.client, "authenticate", side_effect=adapter.KiwoomError("auth")) as auth:
            self.send("history")
            self.wait(failed=True)
            auth.assert_called_once()
        self.assertFalse(self.client.queries)
        self.assertEqual(self.feed.state(self.account)["live"]["auth"], "failed")

    def test_idle_writer_and_deadline_do_not_depend_on_another_tick(self):
        clock = [at(1)]
        def idle(symbols, stop):
            yield subscribe()
            yield trade(0, 1)
            self.client.ready.set()
            stop.wait(5)

        with patch.object(self.client, "stream", idle), patch("app.argos_feed.now", lambda: clock[0]):
            self.send("stream", symbols=[A])
            self.assertTrue(self.client.ready.wait(2))
            end = time.monotonic() + 1
            while time.monotonic() < end:
                state = self.feed.state(self.account)
                if state["report"]["stats"]["ticks"]:
                    break
                time.sleep(.01)
            self.assertEqual(state["report"]["stats"]["ticks"], 1)
            self.assertTrue(state["live"]["subscribed"])
            self.assertEqual(state["live"]["auth"], "ok")
            self.assertEqual(state["live"]["last_delay_ms"], 100)
            self.assertEqual(state["live"]["last_saved_at"], at(1))
            self.assertFalse(state["live"]["order_enabled"])
            clock[0] = at(302)
            end = time.monotonic() + 1
            while time.monotonic() < end:
                report = self.feed.state(self.account)["report"]
                if report["decisions"]:
                    break
                time.sleep(.01)
            self.assertEqual(report["decisions"][0]["reason"], "unconfirmed")
            self.send("stop")
            stopped = self.wait()
        self.assertFalse(stopped["live"]["subscribed"])
        self.verify(stopped["report"])

    def test_idle_storage_failure_keeps_last_commit_without_retry(self):
        original = self.feed.archive.checkpoint
        def fail_second(report, events, chain):
            if chain:
                raise sqlite3.OperationalError("private-marker")
            return original(report, events, chain)
        with patch("app.argos_feed.now", return_value=at(301)), \
                patch.object(self.feed.archive, "checkpoint", side_effect=fail_second) as write:
            self.send("stream", symbols=[A])
            state = self.wait(failed=True)
        self.assertEqual(write.call_count, 2)
        self.assertEqual(state["report"]["last_seq"], 1)
        self.assertFalse(state["report"]["complete"])
        self.assertIn("저장", state["live"]["paused_reason"])
        self.assertNotIn("private-marker", json.dumps(state))
        self.verify(state["report"])

    def test_ten_minute_gap_on_suspend_network_and_renew_has_no_stale_trade(self):
        for cause in ("sleep", "network", "renew"):
            clock = [0]
            calls = []
            ready = Event()

            def stream(symbols, halt):
                calls.append(tuple(symbols))
                if len(calls) == 1:
                    yield subscribe()
                    clock[0] = 1
                    yield trade(0, 1)
                    if cause == "sleep":
                        clock[0] += 600
                        yield trade(120, 2)  # queued before sleep, must not cross resume
                    else:
                        raise adapter.KiwoomError(cause)
                else:
                    clock[0] = 601
                    yield subscribe(601)
                    ready.set()
                    halt.wait(4)

            with self.subTest(cause=cause), patch("app.argos_feed.RETRY_DELAYS", (0,)), \
                    patch("app.argos_feed.wall_seconds", lambda: clock[0] if cause == "sleep" else 1), \
                    patch("app.argos_feed.now", lambda: at(clock[0])), patch.object(self.client, "stream", stream):
                self.send("stream", symbols=[A])
                self.assertTrue(ready.wait(3))
                live = self.feed.state(self.account)["live"]
                self.assertTrue(live["subscribed"])
                self.assertIsNone(live["last_tick_at"])
                self.assertIsNone(live["last_delay_ms"])
                self.assertEqual(live["auth"], "ok")
                self.send("stop")
                report = self.wait()["report"]
                self.assertEqual(calls, [(A,), (A,)])
                self.assertEqual(report["gaps"], [dict(start=at(1), end=at(601))])
                self.assertEqual(report["stats"]["ticks"], 1)
                self.assertFalse(any(d["eligible"] for d in report["decisions"]))
                self.verify(report)

    def test_fixed_cutoff_late_confirmation_and_corrections_survive_storage(self):
        for change, lag, reason in (({}, 0, "eligible"), ({}, 4, "unconfirmed"),
                                    (dict(volume=2), 0, "correction_mismatch"),
                                    (dict(price=90009), 0, "eligible")):
            with self.subTest(change=change, lag=lag):
                reports = []
                cap = Capture(self.feed.archive, "stream", tape.plan(symbols=[A]), 2000, reports.append)
                cap.append(subscribe())
                cap.append(trade(0, 1))
                cap.append(trade(1, 2))
                if change:
                    cap.append(dict(trade(1, 2), **change))
                cap.append(dict(trade(300+lag, 3), available=at(300+lag, 110)))
                cap.pulse(at(306))
                cap.append(dict(kind="stop", collected=at(310)))
                cap.save(True)
                report = reports[-1]
                decision, = report["decisions"]
                self.assertEqual(decision["reason"], reason)
                if reason == "eligible":
                    self.assertEqual(decision["bar"]["volume"], 2)
                q = report["quality"][A]
                if not change:
                    self.assertEqual(q["confirmation"]["p95_ms"], 110 + lag*1000)
                    self.assertEqual(q["late"], int(lag > 0))
                self.verify(report)

    def test_stop_before_deadline_is_not_a_confirmation(self):
        seen = []
        cap = Capture(self.feed.archive, "stream", tape.plan(symbols=[A]), 2000, seen.append)
        cap.append(subscribe())
        cap.append(trade(0, 1))
        cap.append(dict(kind="stop", collected=at(301)))
        cap.save(True)
        report = seen[-1]
        self.assertFalse(report["decisions"])
        self.assertTrue(report["interruptions"])
        self.verify(report)

    def test_archived_payload_changed_or_removed_fails_verification(self):
        for mutation in ("UPDATE batches SET payload=x'00'", "DELETE FROM batches"):
            self.new_feed()
            report = self.finish("demo")
            with self.feed.archive.conn as db:
                db.execute(mutation)
            self.send("verify", run_id=report["run_id"])
            state = self.wait(failed=True)
            self.assertFalse(state["report"]["verified"])
            self.assertEqual(self.vault.reads, 0)

    def test_corrupt_summary_and_changed_ledger_identity_fail_closed(self):
        self.new_feed(self.base)
        report = self.finish("demo")
        with self.feed.archive.conn as db:
            db.execute("UPDATE runs SET summary=x'00'")
        with self.assertRaises(ValueError):
            self.feed.archive.read(report["run_id"])
        self.feed.close()
        with closing(Archive(self.base, "wrong-ledger")) as other, self.assertRaises(sqlite3.DatabaseError):
            other.recent()
        with self.assertRaises(ValueError):
            open_scope(self.feed.archive.path)

    def test_replay_rejects_index_fields_that_disagree_with_summary(self):
        for column in ("source", "started"):
            self.new_feed()
            rid = self.finish("demo")["run_id"]
            archive = self.feed.archive
            with archive.conn as db:
                db.execute(f"UPDATE runs SET {column}=? WHERE id=?", ("changed", rid))
            with self.assertRaises((ValueError, sqlite3.DatabaseError)):
                archive.read(rid, verify=True)

    def test_interrupted_checkpoint_rolls_back_summary_and_rejects_stale_writer(self):
        archive = self.feed.archive
        p = tape.plan(symbols=[A])
        rows = tape.demo(p)
        seen = []
        writer = Capture(archive, "normal", p, 2000, seen.append)
        writer.accept(rows[0])
        writer.save(False)
        first, head = seen[0], writer.chain
        writer.accept(rows[1])
        with archive.conn as db:
            db.execute("CREATE TRIGGER reject_insert BEFORE INSERT ON batches "
                       "BEGIN SELECT RAISE(ABORT, 'synthetic interruption'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            writer.save(False)
        self.assertEqual(writer.chain, head)
        self.assertEqual(archive.read(first["run_id"], verify=True), dict(first, verified=True))
        with archive.conn as db:
            db.execute("DROP TRIGGER reject_insert")
        writer.save(True)
        with self.assertRaises(sqlite3.DatabaseError):
            archive.checkpoint(first, [rows[2]], head)
        self.assertEqual(archive.read(first["run_id"], verify=True), dict(seen[-1], verified=True))
