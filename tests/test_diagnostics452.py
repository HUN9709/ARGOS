"""Strategy diagnostics must be isolated, replayable and causal."""
from contextlib import closing, contextmanager
from copy import deepcopy
from http.client import HTTPConnection
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event, Thread
import unittest
from unittest.mock import patch

from argos_app import LocalApp
from argos_diagnostics import verify
from argos_replay import _digest, _serialize
from app.argos_shadow import diagnose, providers, STAGES, INITIAL, FEE, TAX
from app.argos_timing import moment


OPTIONS = dict(seed=7, period="test", scenario="normal")


@contextmanager
def serve(db, **profile):
    ready = Event()
    servers = []
    def run():
        with LocalApp(0,db,**profile) as app:
            servers.append(app)
            ready.set()
            app.run(False)
    thread = Thread(target=run)
    thread.start()
    assert ready.wait(5)
    try:
        yield servers[0]
    finally:
        servers[0].enqueue("exit")
        thread.join(10)
        assert not thread.is_alive()


def call(server, path, body=None, *, expected=200, token=None, origin=None):
    headers = {"X-Argos-Session":server.token if token is None else token,
               "Origin":server.url if origin is None else origin, "Content-Type":"application/json"}
    if isinstance(body,dict):
        body = _serialize(body)
    with closing(HTTPConnection(server.host,timeout=10)) as conn:
        conn.request("GET" if body is None else "POST", path, body, headers)
        response = conn.getresponse()
        assert response.status == expected, (path, response.status, expected)
        payload = response.read()
        return payload if "/export" in path else json.loads(payload)


class DiagnosticsResults(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with patch.object(providers,"fetch_once",side_effect=AssertionError):
            cls.normal = diagnose()
            cls.delay = diagnose(scenario="delay")
            cls.gap = diagnose(scenario="gap")

    def test_each_account_and_session_starts_fresh_and_costs_reconcile(self):
        for dataset in (self.normal,self.delay,self.gap):
            report = dataset["report"]
            self.assertEqual([a["id"] for a in report["accounts"]],list("ABCDEF"))
            self.assertEqual(report["external_calls"],0)
            self.assertFalse(report["promoted"])
            all_ids = set()
            for a in report["accounts"]:
                journal = dataset["logs"][a["id"]]
                self.assertEqual(len(journal),48)
                for reset in (0,24):
                    before = journal[reset]["before"]
                    self.assertEqual((before["cash"],before["equity"],before["count"]),(INITIAL,INITIAL,0))
                rows = [r for s in journal for r in s["rows"]]
                self.assertTrue(all(r["contract"]=="intent.v2" for r in rows))
                ids = {r["decision_id"] for r in rows}
                self.assertEqual(len(ids),288)
                self.assertFalse(ids & all_ids)
                all_ids |= ids
                for attr, field in (("fees","fee"),("taxes","tax")):
                    self.assertEqual(a["metrics"][attr],sum(r[field] for r in rows))
                self.assertEqual(a["metrics"]["profit"],sum(journal[i]["after"]["profit"] for i in (23,47)))
                self.assertEqual(a["metrics"]["count"],sum(r["status"]=="filled" for r in rows))
                self.assertTrue(all(not r["qty"] for s in journal if s["blocked"] for r in s["rows"]))

    def test_loss_attribution_is_exclusive_and_buy_only(self):
        for dataset in (self.normal,self.delay,self.gap):
            for a in dataset["report"]["accounts"]:
                f = a["funnel"]
                journal = dataset["logs"][a["id"]]
                counts = [f[k] for k in STAGES]
                self.assertEqual(counts,sorted(counts,reverse=True))
                self.assertEqual(f["analyzed"],288)
                self.assertEqual(f["candidates"],sum(len(s["candidates"]) for s in journal))
                buys = sum(r["status"]=="filled" and r["side"]=="buy" for s in journal for r in s["rows"])
                self.assertEqual(buys,f["filled"])
                self.assertEqual(f["candidates"]-buys,len(a["opportunities"]))
                self.assertEqual(sum(r["count"] for r in a["reasons"]),len(a["opportunities"]))
                for s in journal:
                    for r in s["rows"]:
                        self.assertEqual("followup" in r, not (r["status"]=="filled" and r["side"]=="buy"))
        a,b,c,d,e,f = self.normal["report"]["accounts"]
        self.assertNotEqual(a["funnel"],b["funnel"])
        self.assertEqual(c["funnel"]["candidates"],87)
        self.assertEqual(c["metrics"]["count"],0)
        self.assertEqual(sorted(r["count"] for r in c["reasons"]),[39,48])
        self.assertEqual((e["metrics"]["profit"],f["metrics"]["profit"]),(83221,244753))
        self.assertEqual(f["opportunities"],[])
        self.assertTrue(any(row["stage"]=="위험 심사" for row in self.delay["report"]["accounts"][3]["opportunities"]))

    def test_independent_share_marks_are_causal_and_net_of_round_trip_costs(self):
        for dataset in (self.normal,self.delay,self.gap):
            ticks = {t["id"]:t for day in dataset["dataset"]["sessions"] for t in day["ticks"]}
            bars = {(code,b["occurred"]):b["close"] for day in dataset["dataset"]["sessions"]
                    for code, bars in day["bars5"].items() for b in bars}
            for a in dataset["report"]["accounts"]:
                for obs in a["opportunities"]:
                    if obs["unavailable"]:
                        self.assertIsNone(obs["net"])
                        self.assertIsNone(obs["return_pct"])
                        continue
                    tick = ticks[obs["tick_id"]]
                    self.assertTrue(moment(obs["order_at"]) < moment(tick["occurred"])
                                    <= moment(tick["available"]) < moment(obs["end_at"]))
                    self.assertEqual(obs["entry_price"],tick["price"])
                    self.assertEqual(tick["symbol"],obs["symbol"])
                    enter = obs["entry_price"]
                    end = bars[obs["symbol"],obs["end_at"]]
                    costs = sum(p*FEE//10000 for p in (enter,end)) + end*TAX//10000
                    self.assertEqual(obs["net"],end-enter-costs)
                    self.assertAlmostEqual(obs["return_pct"],100*obs["net"]/(enter+enter*FEE//10000))
        self.assertTrue(any(o["unavailable"] for o in self.delay["report"]["accounts"][0]["opportunities"]))
        self.assertTrue(any(o["unavailable"] for o in self.gap["report"]["accounts"][0]["opportunities"]))

    def test_future_mark_cannot_modify_decision_or_ledger(self):
        from app.argos_shadow import _follow
        summary = self.normal["report"]["accounts"][2]
        first = summary["opportunities"][0]
        step = next(s for s in self.normal["logs"]["C"] if s["at"] == first["at"])
        before = deepcopy(step)
        row = next(r for r in step["rows"] if r["symbol"]==first["symbol"])
        tick = next(t for day in self.normal["dataset"]["sessions"] for t in day["ticks"]
                    if t["id"]==first["tick_id"])
        def mark(price):
            view = dict(ready=True,bars=[dict(close=price)])
            return _follow(row,step,{row["symbol"]:(0,tick)},
                           dict(at=step["next_at"],views={row["symbol"]:view}),"매매 판단","시험")
        self.assertGreater(mark(tick["price"]*2)["net"],0)
        self.assertLess(mark(tick["price"]//2)["net"],0)
        self.assertEqual(step,before)

    def test_corruption_and_rewritten_economics_fail_reproduction(self):
        with patch.object(providers,"fetch_once",side_effect=AssertionError):
            self.assertEqual(verify(_serialize(self.normal)),self.normal["report"]["run_id"])
            broken = deepcopy(self.normal)
            broken["report"]["accounts"][2]["opportunities"][0]["net"] = 12345678
            with self.assertRaises(ValueError):
                verify(_serialize(broken))
            broken.pop("checksum")
            broken["checksum"] = _digest(broken)
            with self.assertRaises(ValueError):
                verify(_serialize(broken))

    def test_train_validation_test_separation_and_repeatable_inputs(self):
        other = diagnose(period="validation",seed=19)
        repeated = diagnose(period="validation",seed=19)
        report = other["report"]
        self.assertEqual(report["days"],["2026-12-10"])
        self.assertTrue(all(at[:10] in report["days"] for at in other["signals"]))
        self.assertEqual(report["input_fingerprint"],repeated["report"]["input_fingerprint"])
        self.assertNotEqual(report["run_id"],repeated["report"]["run_id"])
        self.assertNotEqual(report["input_fingerprint"],self.normal["report"]["input_fingerprint"])
        self.assertEqual(len(other["logs"]["A"]),24)


class DiagnosticsHTTP(unittest.TestCase):
    def test_session_auth_and_duplicate_launch_guard_while_paper_stays_responsive(self):
        started, release = Event(), Event()
        def job(**options):
            started.set()
            release.wait(5)
            return diagnose(**options)
        with serve(":memory:") as server:
            before = call(server,"/state")
            for path in ("/shadow","/scope","/shadow/export?run_id="+"a"*32):
                call(server,path,token="",expected=403)
            call(server,"/shadow",OPTIONS,origin="null",expected=403)
            for bad in (dict(OPTIONS,seed=True), dict(OPTIONS,account="x"),dict(OPTIONS,scenario="live"),
                        dict(OPTIONS,period="train"), dict(OPTIONS,send=True), '{"seed":7,"seed":19}'):
                call(server,"/shadow",bad,expected=400)
            call(server,"/shadow?run_id=../",expected=400)
            self.assertEqual(call(server,"/shadow")["status"],"idle")
            with patch("argos_diagnostics.diagnose",side_effect=job):
                self.assertEqual(call(server,"/shadow",OPTIONS,expected=202)["status"],"running")
                try:
                    self.assertTrue(started.wait(3))
                    call(server,"/shadow",OPTIONS,expected=409)
                    self.assertEqual(call(server,"/state"),before)
                finally:
                    release.set()
                    server.diagnostics.close()
            result = call(server,"/shadow")
            self.assertEqual(result["status"],"done")
            self.assertEqual(result["recent"],[])
            self.assertEqual(call(server,"/state"),before)
            url = "/shadow/export?run_id="+result["report"]["run_id"]
            self.assertEqual(json.loads(call(server,url))["report"],result["report"])

    def test_profile_switch_isolates_credentials_permissions_reservations_and_archives(self):
        with TemporaryDirectory() as folder:
            db = Path(folder)/"base.sqlite3"
            with serve(db,owner="alpha",account="one") as server:
                old_token = server.token
                scope = call(server,"/scope")
                self.assertEqual(scope["account"],"one")
                initial = call(server,"/state")
                draft = server.scope.draft("양자컴퓨터에 집중 투자하자")
                self.assertEqual(draft["kind"],"research_draft")
                for secret in ("실전 켜고 한도 풀어","양자컴퓨터 sk-mock-secret"):
                    with self.assertRaises(ValueError):
                        server.scope.draft(secret)
                call(server,"/command",dict(action="paper",revision=0,account="two"),expected=400)
                self.assertEqual(initial,call(server,"/state"))
                call(server,"/command",dict(action="paper",revision=0))
                call(server,"/command",dict(action="buy",symbol="005930",qty=1,staged=True,revision=1))
                before = call(server,"/state")
                self.assertEqual(before["reserved"],90000)
                call(server,"/shadow",OPTIONS,expected=202)
                server.diagnostics.close()
                run = call(server,"/shadow")["report"]["run_id"]
                url = "/shadow/export?run_id="+run
                payload = call(server,url)
                self.assertEqual(before,call(server,"/state"))
                path = server.diagnostics.path
            for user,account in (("alpha","two"),("beta","one")):
                with serve(db,owner=user,account=account) as server:
                    self.assertNotEqual(scope["scope_id"],call(server,"/scope")["scope_id"])
                    call(server,"/state",token=old_token,expected=403)
                    self.assertEqual(call(server,"/state")["reserved"],0)
                    self.assertEqual(call(server,"/shadow")["status"],"idle")
                    call(server,url,expected=404)
                    self.assertIsNone(call(server,"/shadow?run_id="+run)["report"])
            with serve(db,owner="alpha",account="one") as server:
                self.assertEqual(scope,call(server,"/scope"))
                self.assertEqual(call(server,"/state")["reserved"],90000)
                self.assertEqual(call(server,"/state")["mode"],"off")
                self.assertEqual(payload,call(server,url))
                self.assertEqual(call(server,"/shadow")["recent"],[run])
                with closing(sqlite3.connect(path)) as conn, conn:
                    conn.execute("UPDATE runs SET archive=X'00'")
                call(server,url,expected=404)
            self.assertFalse(db.exists())
            self.assertFalse(any(b"sk-mock-secret" in p.read_bytes() for p in Path(folder).rglob("*.sqlite3")))

    def test_worker_failure_is_redacted_and_old_export_still_works(self):
        with TemporaryDirectory() as folder, serve(Path(folder)/"paper") as server:
            call(server,"/shadow",OPTIONS,expected=202)
            server.diagnostics.close()
            first = call(server,"/shadow")["recent"][0]
            with patch("argos_diagnostics.diagnose",side_effect=ValueError("sensitive")):
                call(server,"/shadow",OPTIONS,expected=202)
                server.diagnostics.close()
            state = call(server,"/shadow")
            self.assertEqual(state["status"],"failed")
            self.assertNotIn("sensitive",state["error"])
            self.assertEqual(call(server,"/shadow?run_id="+first)["report"]["run_id"],first)
