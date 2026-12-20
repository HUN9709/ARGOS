"""Only local temporary archives and test-only synthetic evidence are used here."""
from contextlib import closing
from datetime import datetime, timedelta
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from app.argos_feed_archive import Archive, last_trade, result, tape
from app.argos_modules import load
from app.argos_observe_store import Journal
from app.argos_scope import open_scope, policy
from app.argos_training_data import BAD, dataset


ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "tools" / "export_training.py"
A, B = "005930", "000660"
RID, NEXT = "1" * 32, "2" * 32
FRIDAY, MONDAY = "2026-12-18", "2026-12-21"


def session(day=FRIDAY, *, windows=78, gap=None, correction=None, jump=None):
    """Each bar has a boundary print then a print after the decision latency."""
    start = datetime.fromisoformat(day + "T09:00:00+09:00")

    def stamp(minute, sec=0):
        return (start + timedelta(minutes=minute, seconds=sec)).isoformat()

    rows = [dict(kind="subscribed", collected=stamp(-1))]
    for i in range(windows+1):
        for n, sec in enumerate((0, 20)):
            if i == windows and n:
                break
            row = dict(kind="tick", symbol=A, occurred=stamp(i*5, sec),
                       collected=stamp(i*5, sec+.1), available=stamp(i*5, sec+.12),
                       price=90000+i*20+n+(500 if i == jump else 0), volume=1, cumulative=2*i+n+1)
            rows.append(row)
        if gap == i:
            rows += [dict(kind="disconnect", collected=stamp(i*5, 30)),
                     dict(kind="reconnect", collected=stamp(i*5, 40))]
        if i == 3 and correction:
            rows.append(dict(rows[2], price=correction, collected=stamp(16), available=stamp(16)))
    rows += [dict(kind="clock", collected=stamp(5*windows, 3)),
             dict(kind="stop", collected=stamp(5*windows, 4))]
    return rows


class TrainingDataTests(unittest.TestCase):
    def setUp(self):
        td = self.enterContext(TemporaryDirectory())
        self.base = Path(td) / "시험.sqlite3"
        self.profile(self.base)

    def profile(self, path, **aliases):
        self.scope = open_scope(path, **aliases)
        with closing(load("trading.portfolio").Portfolio(self.scope.db)) as ledger:
            self.ledger_id = ledger.snapshot()["account_id"]

    def capture(self, rid=RID, *, events=None, source="normal", rehearsal=False, official=False,
                reviewed=False, complete=True, wait_ms=2000, change=None, loopback=None, balances=None):
        plan = (tape.plan(symbols=[A, B], capacity=1) if events
                else tape.plan(symbols=[A, B], capacity=2))
        rows = tape.normalize(plan, events) if events else tape.demo(plan, source, momentum=True)
        if not complete:
            rows.pop()
        meta = dict(run_id=rid, format="feed.v2", source=source, wait_ms=wait_ms,
                    started=rows[0]["available"], last_saved_at=rows[-1]["available"])
        last = last_trade(next(e for e in reversed(rows) if e["kind"] == "tick"))
        feed = result(meta, tape.replay(plan, rows, wait_ms=wait_ms), last, complete)
        binding = policy.fingerprint("feed.v1", self.scope.context("feed").namespace("history"), self.ledger_id)
        with closing(Archive(self.scope.db, binding)) as archive:
            archive.checkpoint(feed, rows, b"")
            self.feed_path = archive.path
        observer = load("investment.observation")
        account = dict(day=rows[0]["day"], cash=10_000_000, available=10_000_000, reserved=0,
                       positions={}, sellable={}, open_orders=[], version=0)
        account.update(balances or {})
        inputs = dict(feed, rehearsal=rehearsal)
        completed = None
        if official:
            # Model the persisted timing and provenance flags. This fixture never uses a network.
            completed = inputs["completed_at"] = {d["occurred"]: d["deadline"] for d in feed["decisions"]}
        evaluation = observer.evaluate(inputs, account)
        checks = dict(observer.assess(feed), live=official, passed=reviewed and official)
        exercise = None
        if rehearsal:
            broker = load("trading.kiwoom_orders" if loopback else "trading.rehearsal")
            exercise = broker.simulate(evaluation, loopback or "normal", used=set())
        entry = dict(session="test-only",
                     context=dict(external=official, before_stop=official, valid_before_stop=official,
                                  rehearsal=rehearsal, completed=completed),
                     report=dict(run_id=rid, source=source, started=feed["started"], complete=complete,
                                 verified=False, last_seq=feed["last_seq"], segments=feed["segments"],
                                 gaps=feed["gaps"], quality=feed["quality"], evaluation=evaluation,
                                 assessment=checks, observation_passed=reviewed and official,
                                 missed=feed["stats"]["missing"], observed_before_stop=official,
                                 order_enabled=False, external_requests=0, rehearsal=exercise))
        if change:
            change(entry["report"])
        with closing(Journal(self.scope, self.ledger_id)) as journal:
            journal.save(entry)
            if reviewed:
                journal.verified(entry, dict(entry["report"], verified=True))

    def export(self, **kw):
        return dataset(self.scope, self.ledger_id, RID, **kw)

    def files(self):
        return {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in self.base.parent.rglob("*") if p.is_file()}

    def test_synthetic_screen_keeps_non_candidates_and_missing_horizons(self):
        self.capture()
        before = self.files()
        data = self.export()
        self.assertEqual(data, self.export())
        self.assertEqual(before, self.files())
        self.assertEqual(data["summary"], dict(rows=6, valid=4, candidates=2, deferred=2,
                                               unobserved=0, trainable=0, local_fills=0,
                                               counts={"5m": 4, "15m": 0, "60m": 0, "1d": 0}))
        self.assertEqual(len({r["decision_id"] for r in data["rows"]}), 6)
        self.assertTrue(all(r["llm"] is None for r in data["rows"]))
        self.assertIsNone(data["broker_orders"])
        self.assertFalse(any(data["training_ids"].values()))
        self.assertTrue(any(r["risk"]["action"] == "defer" and r["risk"]["reason"] for r in data["rows"]))
        self.assertTrue(any(r["selection"]["candidate"] and r["risk"]["approved"] > 0
                            and r["proposal"]["proposal_reason"] for r in data["rows"]))
        self.assertFalse(any(data["market_labels"][data["rows"][-1]["decision_id"]].values()))

    def test_one_minute_last_bucket_has_only_visible_ticks_and_no_fill_forward(self):
        self.capture()
        state = next(r for r in self.export()["rows"] if r["symbol"] == A)["state"]["market"]
        self.assertEqual(state["last_1m"], dict(start=FRIDAY+"T09:04:00+09:00", open=90300, high=90300,
                                               low=90300, close=90300, volume=3))
        self.assertEqual(state["last_1m"], state["current_5m"]["minutes"][4])
        self.assertIsNone(state["current_5m"]["minutes"][3])
        self.profile(self.base.parent / "sparse.sqlite3")
        self.capture(events=session(windows=4))
        sparse = self.export()["rows"][0]["state"]["market"]
        self.assertIsNone(sparse["last_1m"])
        self.assertTrue(sparse["current_5m"]["volume"])

    def test_virtual_risk_sizing_uses_available_cash_and_pending_scope(self):
        order = dict(symbol=B, action="buy", remaining=1, status="OPEN")
        self.capture(balances=dict(reserved=100000, available=9900000, open_orders=[order]))
        rows = self.export()["rows"]
        b = next(r for r in rows if r["symbol"] == B and r["selection"]["candidate"])
        state = b["state"]
        self.assertEqual((state["cash"], state["available"], state["reserved"]), (10000000, 9900000, 100000))
        self.assertEqual(state["pending"], [dict(action="buy", remaining=1, status="OPEN")])
        self.assertTrue(all(not r["state"]["pending"] for r in rows if r["symbol"] == A))
        self.assertEqual(b["risk"]["action"], "defer")
        self.assertEqual(b["risk"]["cash_before"], 9900000)

    def test_local_receipt_links_two_distinct_fills_and_never_resubmits(self):
        self.capture(rehearsal=True)
        with patch.object(load("trading.rehearsal"), "simulate", side_effect=AssertionError):
            data = self.export()
        identity, = data["local_orders"]
        order = data["local_orders"][identity]
        self.assertEqual(order["environment"], "local")
        self.assertEqual(order["request_id"], "R-" + identity)
        self.assertEqual([f["fill_id"] for f in order["fills"]], ["F2", "F4"])
        self.assertEqual(sum(f["fee"] for f in order["fills"]), 182)
        self.assertEqual(order["filled"] + order["cancelled"], order["qty"])
        self.assertNotIn(identity, data["counterfactuals"])
        self.assertEqual(data["summary"]["local_fills"], 2)

    def test_loopback_receipts_use_originating_request_and_exclude_duplicate(self):
        for scenario, count in (("normal", 2), ("unknown", 1), ("reject", 0), ("blocked", 0)):
            with self.subTest(scenario=scenario):
                self.profile(self.base.parent / (scenario + ".sqlite3"))
                self.capture(rehearsal=True, loopback=scenario)
                with patch.object(load("trading.kiwoom_orders"), "simulate", side_effect=AssertionError):
                    data = self.export()
                self.assertEqual(data["summary"]["local_fills"], count)
                self.assertIsNone(data["broker_orders"])
                if scenario == "normal":
                    identity, = data["local_orders"]
                    local = data["local_orders"][identity]
                    self.assertEqual(local["transport"], "loopback")
                    self.assertEqual([f["fill_id"] for f in local["fills"]], ["0000002", "0000004"])
                    self.assertEqual(local["fills"][-1]["request_id"], "R-" + identity + "-A")

    def test_inconsistent_receipt_or_changed_decision_blocks_export(self):
        for change in (lambda r: r["rehearsal"].update(filled=9),
                       lambda r: r["rehearsal"].update(transport="loopback"),
                       lambda r: r["rehearsal"]["events"][2].update(order_id="O17"),
                       lambda r: r["evaluation"]["rows"][1].update(action="buy"),
                       lambda r: r.update(external_requests=1)):
            self.profile(self.base.with_name(str(id(change)) + ".sqlite3"))
            self.capture(rehearsal=True, change=change)
            with self.assertRaisesRegex(ValueError, BAD):
                self.export()

    def test_full_day_observation_with_next_session_and_delayed_counterfactual(self):
        self.capture(events=session(), source="stream", official=True, reviewed=True)
        first = self.export()
        self.capture(NEXT, events=session(MONDAY), source="stream", official=True, reviewed=True)
        data = self.export(follow_up=[NEXT])
        self.assertEqual(data["summary"]["counts"], {"5m": 77, "15m": 75, "60m": 66, "1d": 78})
        self.assertEqual(data["summary"]["trainable"], 76)
        self.assertEqual(len(data["training_ids"]["1d"]), 77)
        self.assertEqual(first["summary"]["counts"]["1d"], 0)
        self.assertEqual(first["rows"], data["rows"])
        self.assertEqual(data["unobserved"], [B])
        row = data["rows"][1]
        values = data["market_labels"][row["decision_id"]]
        self.assertAlmostEqual(values["5m"]["return_bps"], 20*10000/90021, places=5)
        self.assertEqual(values["1d"]["run_id"], NEXT)
        self.assertEqual(values["1d"]["occurred"], MONDAY+"T09:10:00+09:00")
        self.assertEqual(values["1d"]["return_bps"], 0)
        case = data["counterfactuals"][row["decision_id"]]
        self.assertGreater(case["entry"]["seq"], row["cutoff_seq"])
        self.assertEqual(case["entry"]["occurred"], FRIDAY+"T09:10:20+09:00")
        self.assertEqual(case["net"], -360)
        self.assertEqual(data["rows"][2]["state"]["market"]["last_15m"]["volume"], 6)
        self.assertEqual(data["rows"][-1]["state"]["market"]["last_1d"]["volume"], 156)
        self.assertEqual(row["state"]["market"]["current_5m"]["minutes"][0]["volume"], 2)
        self.assertIsNone(row["state"]["market"]["current_5m"]["minutes"][1])
        self.assertIsNone(row["state"]["market"]["last_1d"])

    def test_later_prices_and_revisions_cannot_change_earlier_features(self):
        self.capture(events=session(windows=8))
        original = self.export()
        self.profile(self.base.parent / "other.sqlite3")
        self.capture(events=session(windows=8, jump=3, correction=96000))
        changed = self.export()
        self.assertEqual(original["rows"][:3], changed["rows"][:3])
        identity = original["rows"][2]["decision_id"]
        self.assertNotEqual(original["market_labels"][identity], changed["market_labels"][identity])
        self.assertEqual(changed["rows"][0]["state"]["market"]["current_5m"]["close"], 90001)

    def test_gap_blocks_every_crossing_horizon_but_allows_later_clean_pairs(self):
        self.capture(events=session(gap=3, windows=20))
        data = self.export()
        before = data["market_labels"][data["rows"][1]["decision_id"]]
        after = data["market_labels"][data["rows"][5]["decision_id"]]
        self.assertTrue(before["5m"] and after["60m"])
        self.assertIsNone(before["15m"])
        self.assertIsNone(before["60m"])
        self.assertIsNone(data["rows"][3]["state"]["market"]["current_5m"])

    def test_follow_up_rejects_overlap_mix_unreviewed_settings_and_duplicate_ids(self):
        self.capture(events=session(), source="stream", official=True, reviewed=True)
        for index, options in enumerate([
                dict(events=session()),
                dict(official=False),
                dict(reviewed=False),
                dict(wait_ms=4000)]):
            rid = f"{index+3:032x}"
            self.capture(rid, **dict(dict(events=session(MONDAY), source="stream", official=True,
                                           reviewed=True), **options))
            with self.assertRaisesRegex(ValueError, BAD):
                self.export(follow_up=[rid])
        with self.assertRaisesRegex(ValueError, BAD):
            self.export(follow_up=[RID])

    def test_missing_weekday_may_not_be_filled_with_a_later_day(self):
        self.capture(events=session(), source="stream", official=True, reviewed=True)
        self.capture(NEXT, events=session("2026-12-22"), source="stream", official=True, reviewed=True)
        data = self.export(follow_up=[NEXT])
        self.assertEqual(data["summary"]["counts"]["1d"], 0)

    def test_synthetic_stream_and_unreviewed_records_do_not_qualify_for_training(self):
        for index, official in enumerate((False, True)):
            self.profile(self.base.parent / f"test{index}.sqlite3")
            self.capture(events=session(windows=4), source="stream", official=official)
            self.assertEqual(self.export()["summary"]["trainable"], 0)

    def test_profile_and_batch_integrity_checked_without_exposing_paths(self):
        self.capture()
        with self.assertRaisesRegex(ValueError, BAD):
            dataset(self.scope, "wrong", RID)
        with self.assertRaisesRegex(ValueError, BAD):
            dataset(self.scope, self.ledger_id, "private-path")
        with closing(sqlite3.connect(self.feed_path)) as db, db:
            db.execute("UPDATE batches SET payload=?", (b"broken",))
        with self.assertRaisesRegex(ValueError, BAD):
            self.export()

    def test_interrupted_observation_has_no_export(self):
        self.capture(complete=False)
        with self.assertRaisesRegex(ValueError, BAD):
            self.export()

    def test_cli_uses_named_profile_excludes_labels_and_refuses_overwrite(self):
        self.profile(self.base, owner="alice", account="test")
        self.capture(rehearsal=True)
        path = self.base.with_suffix(".json")
        command = [sys.executable, "-B", str(CLI), "--db", str(self.base), "--run-id", RID,
                   "--owner", "alice", "--account", "test", "--output", str(path), "--inputs-only"]
        subprocess.run(command, capture_output=True, timeout=20, check=True)
        output = path.read_text("utf8")
        for value in (self.ledger_id, "account_id", "counterfactuals", "market_labels", "risk",
                      "proposal", "order_id", "llm", "completed_at", "training_ids"):
            self.assertNotIn(value, output)
        self.assertEqual(len(json.loads(output)["rows"]), 6)
        duplicate = subprocess.run(command[:-1], capture_output=True, timeout=20)
        self.assertNotEqual(duplicate.returncode, 0)
        self.assertEqual(output, path.read_text("utf8"))
