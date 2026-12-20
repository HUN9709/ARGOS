"""Exercise history through a loopback server using only disposable local profiles."""
from codecs import BOM_UTF8
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from http.client import HTTPConnection
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from argos_app import LocalApp
from app import argos_backup as backup
from app.argos_history_store import parse_csv, snapshot_digest
from app.argos_keys import CredentialStore
from app.argos_scope import AppScope


CSV = ("symbol,date,time,interval,open,high,low,close,volume\r\n"
       "005930,2025-12-15,09:00,1m,72000,72100,71900,72050,1300\r\n")
EXPORT = "/history/export?run_id="


class HistoryHTTP(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory()))/"연구.sqlite3"
        self.pool = self.enterContext(ThreadPoolExecutor(max_workers=1))
        self.keys = self.enterContext(patch.object(CredentialStore, "read", side_effect=AssertionError))
        self.collect = self.enterContext(patch("app.argos_history.kiwoom.collect", side_effect=AssertionError))
        self.app = LocalApp(0,self.path)
        self.addCleanup(self.close)

    def tearDown(self):
        self.keys.assert_not_called()
        self.collect.assert_not_called()
        if self.app is not None:
            self.assertFalse(self.app.feed.thread or self.app.gateway.enabled or self.app.feed.backfill)

    def close(self):
        app, self.app = self.app, None
        if app is not None:
            app.server_close()
            for service in (app.feed, app.gateway, app.lab, app.diagnostics, app.comparisons, app.app):
                service.close()

    def request(self, route="/history", body=None, expected=200, **changes):
        app = self.app
        headers = {"Origin":app.url,"Content-Type":"application/json","X-Argos-Session":app.token,**changes}
        payload = json.dumps(body,ensure_ascii=False).encode() if type(body) is dict else body

        def client():
            with closing(HTTPConnection(app.host,timeout=10)) as connection:
                connection.request("GET" if body is None else "POST",route,payload,headers)
                reply = connection.getresponse()
                return reply.status,reply.headers,reply.read()

        # Drain the response concurrently for CSVs larger than the socket buffers.
        # The real request handler and its SQLite owners stay on the creating thread.
        future = self.pool.submit(client)
        app.handle_request()
        status, headers, raw = future.result(timeout=12)
        self.assertEqual(status, expected, route)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(int(headers["Content-Length"]),len(raw))
        self.assertNotIn(app.token.encode(),raw)
        self.assertNotIn(str(self.path).encode(),raw)
        self.assertNotIn(app.app.account["account_id"].encode(),raw)
        if expected == 200 and route.startswith(EXPORT):
            self.assertEqual(headers.get_content_type(),"text/csv")
            self.assertEqual(headers.get_content_charset(),"utf-8")
            self.assertTrue(raw.startswith(BOM_UTF8+b"symbol,date,time,interval,open,high,low,close,volume"))
            return raw
        self.assertEqual(headers.get_content_type(),"application/json")
        result = json.loads(raw)
        if expected in (200,202):
            self.assertIs(result["order_enabled"],False)
        return result

    def job(self, action, *, failed=False, **options):
        revision = self.request()["revision"]
        started = self.request(body=dict(action=action,revision=revision,**options),expected=202)
        self.assertTrue(started["busy"])
        self.app.history.thread.join(12)
        self.assertFalse(self.app.history.thread.is_alive())
        state = self.request()
        self.assertFalse(state["busy"])
        self.assertGreater(state["revision"],revision)
        self.assertEqual(bool(state["error"]),failed,state["error"])
        return state

    def prepare(self, summary):
        return self.job("prepare",dataset_id=summary["id"],symbols=summary["symbols"],
                        start=summary["start"],end=summary["end"])

    def test_session_host_origin_and_scoped_permissions(self):
        for route in ("/history",EXPORT+"1"*32):
            self.request(route,expected=403,**{"X-Argos-Session":""})
            self.request(route,expected=403,Host="example.invalid")
        body = dict(action="demo",revision=0)
        self.request(body=body,expected=403,Origin="https://example.invalid")
        self.request(body=body,expected=403,**{"Content-Type":"text/plain"})
        self.request(body=body,expected=403,**{"X-Argos-Session":"old-session"})
        with patch.object(AppScope,"permits",return_value=False):
            self.request(expected=403)
            self.request(EXPORT+"1"*32,expected=403)
            self.request(body=body,expected=403)
        with patch.object(AppScope,"permits",side_effect=lambda purpose, op:purpose == "research"):
            self.request(body=dict(action="kiwoom",revision=0,confirmed=True),expected=403)
        self.request(body=dict(action="kiwoom",revision=0,confirmed=False,symbols=["005930"],
                               start="2025-12-15",end="2025-12-15",interval="1m",max_pages=1),expected=409)
        self.assertEqual(self.request()["revision"],0)

    def test_reject_ambiguous_or_malformed_requests_and_export_ids(self):
        for route in ("/history?action=demo","/history/export",EXPORT+"../file",
                      EXPORT+"a"*32+"&run_id="+"b"*32):
            self.request(route,expected=400)
        self.request(EXPORT+"a"*32,expected=409)
        for raw in (b"[]",b'{"revision":NaN}',b'{"action":"demo","action":"csv"}',b"{",b"\xff"):
            self.request(body=raw,expected=400)
        self.request(body=b"",expected=400,**{"Content-Length":str(68*1024*1024+1)})
        for field in ("order","qty","url","account","token","model","path","key"):
            self.request(body=dict(action="demo",revision=0,**{field:"not-allowed"}),expected=409)
        for opts in (dict(revision=True),dict(revision=0,replace=True),dict(revision=0,basis="unknown"),
                     dict(revision=0,parent="a"*32)):
            self.request(body=dict(dict(action="csv",basis="raw",replace=False,csv=CSV),**opts),expected=409)
        self.assertEqual(self.request()["datasets"],[])

    def test_csv_malformed_rows_leave_no_raw_input_or_version(self):
        for text in (CSV.replace("005930","PRIVATE-FIELD"), CSV.replace("09:00","08:00"),
                     CSV.replace(",72050,",",99000,"), CSV.replace("1300","-1")):
            state = self.job("csv",failed=True,csv=text,basis="raw",replace=False)
            self.assertNotIn("PRIVATE-FIELD",str(state))
            self.assertNotIn("72050",str(state))
            self.assertFalse(state["datasets"] or state["last"])

    def test_demo_download_reimport_prepare_register_restart_and_recovery_copy(self):
        before = deepcopy(self.app.app.account)
        sample = self.job("demo")["last"]["summary"]
        self.assertEqual((sample["count"],sample["days"],sample["source"]),(13860,84,"demo"))
        self.request(body=dict(action="demo",revision=0),expected=409)
        route = EXPORT+sample["id"]
        self.request(route,expected=403,**{"X-Argos-Session":""})
        raw = self.request(route)
        self.assertGreater(len(raw),16384)
        self.assertEqual(snapshot_digest(parse_csv(raw.decode("utf-8-sig"))),sample["digest"])
        self.assertNotIn(sample["id"].encode(),raw)
        state = self.job("csv",csv=raw.decode("utf-8"),basis="raw",replace=False)
        imported = state["last"]["summary"]
        self.assertEqual(imported["source"],"csv")
        self.assertNotEqual(imported["id"],sample["id"])
        self.assertEqual(imported["digest"],sample["digest"])
        self.assertEqual(self.request(EXPORT+imported["id"]),raw)
        prepared = self.prepare(imported)
        self.assertEqual(prepared["quality"]["usable_days"],84)
        self.assertEqual(prepared["quality"]["missing_minutes"],0)
        self.assertEqual(prepared["selection"]["snapshot"],imported["digest"])
        self.assertNotIn("rows",prepared["selection"])
        token = prepared["quality"]["token"]
        fw = self.request("/forward")
        body = dict(action="register",revision=fw["revision"],label="CSV 자료",config=fw["defaults"],
                    dataset_token=token)
        self.request("/forward",dict(body,dataset_token="f"*64),409)
        self.request("/forward",dict(body,config=dict(body["config"],days=85)),409)
        registered = self.request("/forward",body)
        plan = registered["registration"]["plan"]
        self.assertEqual(plan["dataset"],"history")
        self.assertEqual(plan["market"],prepared["selection"])
        self.assertEqual(plan["execution"],"minute_open_proxy")
        self.assertEqual(registered["next_action"],"walk")
        self.assertEqual(registered["history"],[])
        self.assertEqual(self.app.app.account,before)
        old_token = self.app.token
        self.close()
        self.app = LocalApp(0,self.path)
        self.request(route,expected=403,**{"X-Argos-Session":old_token})
        self.assertEqual(self.request(EXPORT+imported["id"]),raw)
        restored = self.request()
        self.assertEqual(restored["datasets"],state["datasets"])
        self.assertIsNone(restored["selection"])
        self.assertEqual(self.request("/forward")["registration"],registered["registration"])
        scope, path = self.app.scope,self.app.studio.path
        self.close()
        snapshot = backup.create(scope)
        stage = self.path.parent/"복구 검증"
        backup.recover(scope,snapshot["id"],stage)
        self.assertTrue(backup.verify_stage(scope,snapshot["id"],stage)["staged"])
        self.assertEqual((stage/path.name).read_bytes(),path.read_bytes())
        with closing(sqlite3.connect((stage/path.name).as_uri()+"?mode=ro",uri=True)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM history_datasets").fetchone()[0],2)
            self.assertEqual(db.execute("SELECT count(*) FROM forward_log").fetchone()[0],1)

    def test_csv_increment_conflict_and_explicit_replacement(self):
        base = self.job("csv",csv=CSV,basis="raw",replace=False)["last"]["summary"]
        modified = CSV.replace("1300","1234")
        args = dict(basis="raw",parent=base["id"])
        unchanged = self.job("csv",csv=CSV,replace=False,**args)
        self.assertTrue(unchanged["last"]["summary"]["unchanged"])
        rejected = self.job("csv",csv=modified,replace=False,failed=True,**args)
        self.assertEqual(rejected["datasets"],[base])
        updated = self.job("csv",csv=modified,replace=True,**args)["last"]["summary"]
        self.assertEqual((updated["parent"],updated["changed"]),(base["id"],1))
        self.assertEqual(self.request(EXPORT+base["id"]).decode("utf-8-sig"),CSV)
        self.assertEqual(self.request(EXPORT+updated["id"]).decode("utf-8-sig"),modified)
        incomplete = self.prepare(updated)
        self.assertIsNone(incomplete["selection"])
        self.assertEqual(incomplete["quality"]["missing_minutes"],54)
        self.assertEqual(incomplete["quality"]["token"],"")

    def test_unusable_price_basis_or_interval_cannot_enter_research(self):
        for basis,text in (("adjusted",CSV),("raw",CSV.replace("1m","5m")),
                           ("raw",CSV.replace("09:00,1m","00:00,1d"))):
            state = self.job("csv",csv=text,basis=basis,replace=False)
            item = state["last"]["summary"]
            args = dict(action="prepare",revision=state["revision"],dataset_id=item["id"],
                        symbols=item["symbols"],start=item["start"],end=item["end"])
            self.request(body=args,expected=409)
            self.assertIsNone(self.request()["selection"])

    def test_cancel_before_save_disallows_overlap_and_discards_input(self):
        entered, release = Event(),Event()

        def pause(text):
            entered.set()
            if not release.wait(8):
                raise AssertionError
            return parse_csv(text)

        with patch("app.argos_history.parse_csv",side_effect=pause):
            try:
                started = self.request(body=dict(action="csv",csv=CSV,revision=0,basis="raw",replace=False),
                                       expected=202)
                self.assertTrue(entered.wait(3))
                self.request(body=dict(action="demo",revision=started["revision"]),expected=409)
                self.request(body=dict(action="cancel",revision=started["revision"]),expected=202)
            finally:
                release.set()
            self.app.history.thread.join(8)
        state = self.request()
        self.assertFalse(state["datasets"] or state["error"] or state["busy"])
        self.assertIn("중지",state["message"])

    def test_selection_token_invalidated_by_new_import(self):
        sample = self.job("demo")["last"]["summary"]
        token = self.prepare(sample)["quality"]["token"]
        self.job("csv",csv=CSV,basis="raw",replace=False)
        fw = self.request("/forward")
        self.request("/forward",dict(action="register",revision=fw["revision"],config=fw["defaults"],
                                     label="만료된 선택",dataset_token=token),409)
        self.assertIsNone(self.request("/forward")["registration"])


if __name__ == "__main__":
    unittest.main()
