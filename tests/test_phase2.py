"""Phase 2 acceptance tests from simulated market messages to the paper ledger."""
from contextlib import closing
from http.client import HTTPConnection
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest

from argos_app import LocalApp, Session
from argos_replay import INTERESTS, options, replay, sample, simulate, watch


A, B, C, D = "005930", "000660", "005380", "035420"
ROOT = Path(__file__).resolve().parents[1]


def row(frame, symbol):
    return next(r for r in frame["rows"] if r["symbol"] == symbol)


class StrategyReplay(unittest.TestCase):
    def assertReproduced(self, original, repeated):
        self.assertNotEqual(original["execution_id"], repeated["execution_id"])
        self.assertEqual(original, dict(repeated, execution_id=original["execution_id"]))

    def test_point_in_time_and_future_perturbation(self):
        dataset = sample()
        first, second, *_ = simulate(dataset, interests=INTERESTS)["frames"]
        start = first["at"]
        self.assertEqual(first["candidates"], [B, A])
        self.assertEqual(row(first, A)["news"], [])
        self.assertEqual(row(first, A)["duplicates"], 1)
        self.assertEqual(row(second, A)["news"][0]["available"][11:16], "10:01")
        for r in first["rows"]:
            self.assertEqual(len(r["bars"]), 2)
            for bar in r["bars"]:
                self.assertTrue(bar["confirmed"])
                self.assertLessEqual(bar["occurred"], bar["collected"])
                self.assertLessEqual(bar["collected"], bar["available"])
                self.assertLessEqual(bar["available"], start)
        # A future report, a partial bar and even a changed later close cannot alter frame one.
        for e in dataset["events"]:
            if e["kind"] == "news":
                e["title"] = "changed"
            if e["kind"] == "bar" and (e["available"] > start or not e["confirmed"]):
                e.update(close=1, low=1, volume=123456789)
        self.assertEqual(simulate(dataset, interests=INTERESTS)["frames"][0], first)

    def test_monitoring_after_removal_and_exit_are_different(self):
        first, second, third, _, last = replay()["frames"]
        self.assertEqual(first["active"], [B, A, D, "035720"])
        self.assertNotIn(A, second["candidates"])
        self.assertIn(A, second["active"])
        self.assertEqual(row(second, A)["roles"], ["보유"])
        self.assertEqual(row(second, A)["intent"], "keep")
        self.assertIsNone(row(second, A)["target_bps"])
        self.assertEqual(second["after"]["positions"][A], 10)
        exit_row = row(third, A)
        self.assertEqual((exit_row["intent"], exit_row["target_bps"], exit_row["side"],
                          exit_row["qty"]), ("target", 0, "sell", 10))
        self.assertEqual(row(third, "051910")["intent"], "missing")
        self.assertEqual(row(last, "051910")["status"], "unfilled")
        self.assertIsNone(row(last, "051910")["price"])

    def test_local_gap_quarantine_restores_without_backdating(self):
        _, blocked, recovered, *_ = replay("scenario=gap")["frames"]
        self.assertIn(C, blocked["candidates"])
        self.assertFalse(blocked["blocked"])
        self.assertEqual(row(blocked, C)["gaps"], [3])
        self.assertEqual(row(blocked, C)["intent"], "missing")
        self.assertIsNone(row(blocked, C)["order_id"])
        self.assertEqual(row(blocked, D)["status"], "filled")
        self.assertTrue(row(recovered, C)["recovered"])
        self.assertEqual(row(recovered, C)["gaps"], [])
        self.assertEqual(row(recovered, C)["filled_at"][11:19], "10:10:05")

    def test_delayed_holding_blocks_whole_batch_until_backfill(self):
        _, blocked, later, *_ = replay("scenario=risk")["frames"]
        self.assertTrue(blocked["blocked"])
        self.assertEqual(blocked["stale"], [A])
        self.assertEqual(row(blocked, A)["intent"], "missing")
        self.assertEqual(row(blocked, C)["intent"], "target")
        self.assertEqual(blocked["before"], blocked["after"])
        self.assertTrue(all(r["order_id"] is None for r in blocked["rows"]))
        self.assertFalse(later["blocked"])
        self.assertTrue(row(later, A)["recovered"])
        self.assertEqual(row(later, A)["bars"][0]["available"][11:16], "10:06")
        self.assertEqual(row(later, A)["side"], "sell")

    def test_sequencing_error_at_match_cannot_use_a_later_repair(self):
        feed = sample()
        first_print = next(e for e in feed["events"] if e["id"] == A+"-tick-3")
        first_print["seq"] = 6
        f = simulate(feed)["frames"][0]
        self.assertTrue(row(f, A)["ready"])
        self.assertEqual(row(f, A)["status"], "unfilled")
        self.assertEqual(row(f, B)["status"], "filled")

    def test_full_decision_and_cost_reconciliation(self):
        report = replay()
        capital = report["initial_cash"]
        rows = [r for frame in report["frames"] for r in frame["rows"]]
        self.assertEqual(len({r["decision_id"] for r in rows}), 30)
        self.assertTrue(all(r["reason"] and r["detail"] for r in rows))
        self.assertEqual(sum(r["fee"] for r in rows), 6511)
        self.assertEqual(sum(r["tax"] for r in rows), 4603)
        first = row(report["frames"][0], A)
        self.assertEqual((first["reference"], first["price"], first["fee"]), (90000, 90100, 901))
        for f in report["frames"]:
            self.assertEqual(f["before"]["cash"], capital)
            for r in f["rows"]:
                if r["status"] == "filled":
                    self.assertLess(f["at"], r["filled_at"])
                    self.assertEqual(r["order_id"], r["decision_id"])
                    capital += r["price"] * r["qty"] * (1 if r["side"] == "sell" else -1)
                    capital -= r["fee"] + r["tax"]
            self.assertEqual(f["after"]["cash"], capital)
        self.assertEqual(capital, 8078886)
        self.assertEqual(report["final"]["equity"], 9906886)
        self.assertEqual(report["final"]["profit"], -93114)
        self.assertEqual(report["statement"]["fills"], 8)

    def test_ordering_and_input_validation(self):
        for code in ("normal", "gap", "risk"):
            original = replay("scenario="+code)
            dataset = json.loads(json.dumps(original["dataset"], sort_keys=True))
            self.assertReproduced(original, simulate(dataset, interests=INTERESTS, scenario=code))
            dataset["events"].reverse()
            self.assertEqual(simulate(dataset, interests=INTERESTS)["frames"], original["frames"])
        with self.assertRaises(ValueError):
            simulate(dict(sample(), times=sample()["times"][::2]))
        for query in ("capacity=0", "capacity=7", "scenario=live", "db=paper.db",
                      "interests=999999", "capacity=1&capacity=3", "interests=,,", "foo", "z"*257):
            with self.assertRaises(ValueError, msg=query):
                options(query)
        self.assertEqual(options("interests=")["interests"], [])
        self.assertEqual(replay("capacity=1")["frames"][1]["active"], [B])

    def test_all_scenarios_capacity_and_interest_combinations(self):
        for scenario in ("normal", "gap", "risk"):
            for capacity in range(1, 7):
                for interests in ("", "035420,035720"):
                    with self.subTest(scenario=scenario, capacity=capacity, interests=interests):
                        report = replay(f"scenario={scenario}&capacity={capacity}&interests={interests}")
                        filled = 0
                        for frame in report["frames"]:
                            active = frame["active"]
                            self.assertEqual(len(set(active)), len(active))
                            self.assertLessEqual(len(active), capacity)
                            self.assertEqual(len(frame["rows"]), 6)
                            for symbol, qty in frame["before"]["positions"].items():
                                if qty:
                                    self.assertIn(symbol, active)
                            for r in frame["rows"]:
                                if r["status"] == "filled":
                                    filled += 1
                                    self.assertIn(r["symbol"], active)
                                    self.assertTrue(r["ready"])
                                    self.assertFalse(frame["blocked"])
                                    if r["side"] == "buy":
                                        self.assertIn(r["symbol"], frame["candidates"])
                                else:
                                    self.assertTrue(r["detail"])
                                    self.assertEqual(r["fee"] + r["tax"], 0)
                            self.assertEqual(frame["after"]["count"], filled)
                            self.assertGreaterEqual(frame["after"]["available"], 0)
                        self.assertEqual(report["statement"]["fills"], filled)

    def test_pending_unknown_and_held_across_a_paper_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/"paper.sqlite3"
            with closing(Session(path)) as app:
                app.command("paper", 0)
                app.command("buy", app.revision, symbol=A, qty=1)
                app.command("buy", app.revision, symbol=A, qty=1, staged=True)
                app.command("unknown", app.revision, symbol=B, side="buy", qty=1)
            with closing(Session(path)) as app:
                soi = app.state()["soi"]
                self.assertTrue(app.locked)
                self.assertEqual(soi["roles"]["보유"], [A])
                self.assertEqual(soi["roles"]["미체결"], [A])
                self.assertEqual(soi["roles"]["미확인"], [B])
                plan, _, required = watch(app.account, [C], [D], 1)
                self.assertEqual(required, {A, B})
                self.assertTrue(plan["blocked"])
                self.assertEqual(plan["missing"], [A])
                self.assertEqual(plan["waiting"], [A, C, D])

    def test_archive_is_idempotent_and_detects_divergence(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp)/"user.sqlite3"
            normal = replay(db=db)
            self.assertReproduced(normal, replay(db=db))
            self.assertFalse(db.exists())
            with closing(sqlite3.connect(str(db)+".replay.sqlite3")) as archive, archive:
                self.assertEqual(archive.execute("SELECT count(*) FROM runs").fetchone()[0], 1)
                self.assertEqual(archive.execute("SELECT count(*) FROM executions").fetchone()[0], 2)
                archive.execute("UPDATE runs SET report='{}'")
            with self.assertRaises(sqlite3.DatabaseError):
                replay(db=db)

    def test_export_verify_and_custom_feed(self):
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp)/"feed.json"
            dest = Path(tmp)/"report.json"
            file.write_text(json.dumps(sample("risk")), encoding="utf-8")
            def run(*args):
                return subprocess.run([sys.executable, "-B", str(ROOT/"argos_replay.py"), *args],
                                      capture_output=True, timeout=10).returncode
            self.assertEqual(run("--input", file, "--output", dest), 0)
            self.assertEqual(run("--verify", dest), 0)
            report = json.loads(dest.read_text(encoding="utf-8"))
            report["frames"][0]["rows"][0]["qty"] += 1
            dest.write_text(json.dumps(report), encoding="utf-8")
            self.assertNotEqual(run("--verify", dest), 0)

    def test_authenticated_http_isolated_from_running_paper_session(self):
        ready = threading.Event()
        def serve():
            with LocalApp(0) as server:
                self.server = server
                ready.set()
                server.run(False)
        worker = threading.Thread(target=serve)
        worker.start()
        self.assertTrue(ready.wait(5))
        server = self.server
        def request(path, expected=200, token=server.token, body=None):
            headers = {"X-Argos-Session": token, "Origin": server.url, "Content-Type": "application/json"}
            with closing(HTTPConnection(server.host, timeout=5)) as conn:
                conn.request("GET" if body is None else "POST", path, body, headers)
                reply = conn.getresponse()
                self.assertEqual(reply.status, expected)
                return json.loads(reply.read())
        try:
            request("/replay", 403, token="")
            request("/replay?scenario=live", 400)
            request("/replay", 403, body="{}")
            request("/command", body=json.dumps(dict(action="paper", revision=0)))
            before = request("/state")
            self.assertTrue(before["paper_enabled"])
            self.assertReproduced(request("/replay?scenario=gap"), replay("scenario=gap"))
            query = "wait_ms=2000&compute_ms=1000&submit_ms=1000&cutoff_seq=7"
            self.assertReproduced(request("/replay?"+query), replay(query))
            request("/replay?wait_ms=299999&compute_ms=1", 400)
            request("/replay?cutoff_seq=-1", 400)
            self.assertEqual(request("/state"), before)
        finally:
            server.enqueue("exit")
            worker.join(timeout=5)
        self.assertFalse(worker.is_alive())
