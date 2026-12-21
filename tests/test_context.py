"""Market context through local HTTP, provider doubles and archived training projections."""
from datetime import UTC,datetime,timedelta
from http.client import HTTPConnection
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from argos_app import LocalApp
from app import argos_backup as backup
from app.argos_context import Busy,ADAPTERS,GLOBAL
from app.argos_context_store import ContextStore,market,attach_context
from app.argos_us import Conflict


DAY = "2026-12-18"
STAMP = datetime(2026,12,21,4,0,tzinfo=UTC)
HEADER = "code,day,price,available_at\n"
CSV = HEADER+"COMP,2026-12-18,22000,2026-12-18T21:05:00Z\n"


class Vault:
    def exists(self):
        return True

    def read(self):
        return "not-a-real-key","not-a-real-secret"


class Provider:
    def __init__(self,key,secret,*,guard):
        self.guard = guard

    def current(self,code):
        assert self.guard()
        return dict(at=STAMP.isoformat(),price="2450",change_pct="0.53",advances=23,declines=24,unchanged=1)

    def bars(self,code,day):
        assert self.guard()
        return [dict(at=day+"T14:30:00Z",symbol=code,open="10",low="9",high="10",close="9",volume=3)]

    def stream(self,codes,seconds,emit):
        assert self.guard() and seconds <= 60
        for code in codes:
            tick=self.current(code)
            emit(code,tick)
            emit(code,dict(tick,advances=None))


class TestContext(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory()))
        self.app = self.enterContext(LocalApp(0,self.base/"local.sqlite3",owner="qa",account="paper"))
        self.addCleanup(self.app.app.close)
        self.scope = self.app.scope
        self.ledger = self.app.app.account["account_id"]
        self.context = self.app.context
        self.clock = self.enterContext(patch("app.argos_context.now",return_value=STAMP))
        self.enterContext(patch.dict(ADAPTERS,{key:Provider for key in ADAPTERS}))

    def enable(self):
        self.app.us.enabled = True
        self.app.us.vaults = {"kiwoom":Vault(),"alpaca":Vault()}
        self.app.feed.vault = Vault()

    def run_job(self,action,**options):
        self.context.command(dict(action=action,revision=self.context.revision,**options))
        if self.context.thread:
            self.context.thread.join(4)
            self.assertFalse(self.context.thread.is_alive())
        return self.context.state()

    def request(self,path="/context",body=None,**headers):
        s = self.app
        conn = HTTPConnection(s.host,timeout=4)
        try:
            h = {"X-Argos-Session":s.token,"Origin":s.url,"Content-Type":"application/json",**headers}
            conn.request("GET" if body is None else "POST",path,body,h)
            s.handle_request()
            r = conn.getresponse()
            data = r.read()
            return r.status, json.loads(data) if "json" in r.getheader("Content-Type") else data
        finally:
            conn.close()

    def test_local_profile_never_connects_or_creates_on_status(self):
        status,s = self.request()
        self.assertEqual(status,200)
        self.assertFalse(any(r["enabled"] for r in s["choices"]))
        self.assertFalse(Path(self.context.store.path).exists())
        with self.assertRaises(Busy):
            self.run_job("current",source="kiwoom-kr",codes=["001"],confirmed=True)
        self.assertFalse(s["order_enabled"])

    def test_permits_and_whitelist(self):
        self.assertEqual(self.request(**{"X-Argos-Session":"wrong"})[0],403)
        self.assertEqual(self.request(body="{}",Origin="https://other.example")[0],403)
        for body in ('{"action":"demo","revision":0,"revision":0}',
                     '{"action":"demo","revision":false}', '{"action":"demo","revision":0,"code":"AAPL"}',
                     '{"action":"buy","revision":0}', '{"action":"stop","revision":NaN}'):
            self.assertEqual(self.request(body=body)[0],400)
        self.app.mock54 = object()
        self.assertEqual(self.request()[0],403)
        self.assertEqual(self.request(body="{}")[0],403)
        self.app.mock54 = None

    def test_user_data_requires_full_consent_and_valid_codes(self):
        self.enable()
        for codes in (["AAPL"],["001"],["QQQ","QQQ"],["QQQ","ONEQ","SPY","DIA"],["QQQ/"],[]):
            with self.assertRaises(ValueError):
                self.run_job("history",source="alpaca-etf",codes=codes,day=DAY,confirmed=True)
        for consent in (False,1,None):
            with self.assertRaises(ValueError):
                self.run_job("current",source="kiwoom-kr",codes=["001"],confirmed=consent)
        with self.assertRaises(ValueError):
            self.run_job("history",source="kiwoom-kr",codes=["001"],day="2026-12-21",confirmed=True)
        with self.assertRaises(Busy):
            self.run_job("stream",source="alpaca-etf",codes=["QQQ"],confirmed=True)
        self.assertIsNone(self.context.thread)

    def test_quotes_preview_persistence_and_no_keys(self):
        self.enable()
        r = self.run_job("stream",source="kiwoom-kr",codes=["001","101"],seconds=2,confirmed=True)
        self.assertEqual(r["error"],"")
        self.assertEqual([q["advances"] for q in r["rows"]],[23,23])
        self.assertNotIn("not-a-real",json.dumps(r))
        self.assertNotIn(b"not-a-real",Path(self.context.store.path).read_bytes())
        self.assertFalse(self.app.feed.backfill)
        self.clock.return_value += timedelta(seconds=61)
        self.assertTrue(all(q["stale"] for q in self.context.state()["rows"]))

    def test_etfs_identical_symbols_keep_separate_provenance(self):
        self.enable()
        for source in ("alpaca-etf","kiwoom-etf"):
            r=self.run_job("history",source=source,day=DAY,codes=["QQQ"],confirmed=True)
            self.assertFalse(r["error"])
        self.assertEqual(len(r["rows"]),2)
        self.assertTrue(all(q["missing"]==389 and q["unit"]=="USD" for q in r["rows"]))
        for row in r["rows"]:
            status,data=self.request("/context/bars.csv?id="+row["id"])
            self.assertEqual(status,200)
            self.assertIn(row["source"].encode(),data)
            self.assertNotIn(b"not-a-real",data)
        self.assertEqual(self.request("/context/bars.csv?id=../")[0],400)

    def test_denied_indices_do_not_fall_back_to_fund(self):
        self.enable()
        with patch.object(Provider,"current",side_effect=GLOBAL.ProviderError("subscription")), \
                patch.object(Provider,"bars") as fallback:
            r=self.run_job("current",source="alpaca-index",codes=["NDX"],confirmed=True)
            self.assertIn("구독",r["error"])
            self.assertFalse(r["rows"])
            fallback.assert_not_called()

    def test_data_provider_failure_rolls_back_all_three(self):
        self.enable()
        with patch.object(Provider,"current",side_effect=[dict(at=STAMP.isoformat(),price="3000"),
                                                          RuntimeError("secret diagnostic")]):
            s=self.run_job("current",source="kiwoom-kr",codes=["001","101","013"],confirmed=True)
            self.assertFalse(s["rows"])
            self.assertTrue(s["error"])
            self.assertNotIn("diagnostic",json.dumps(s))
        self.assertFalse(self.app.feed.backfill)

    def test_credential_rotation_conflict_and_tray_pause(self):
        self.enable()
        started,response = Event(),Event()
        def wait(code):
            started.set()
            response.wait(3)
            return dict(at=STAMP.isoformat(),price="11")
        with patch.object(Provider,"current",side_effect=wait):
            self.context.command(dict(action="current",revision=0,source="alpaca-index",
                                      codes=["VIX"],confirmed=True))
            self.assertTrue(started.wait(1))
            with self.assertRaises(Conflict):
                self.app.us.command(dict(action="delete",provider="alpaca",revision=0))
            self.app.pause_gateway()
            response.set()
            self.context.thread.join(3)
        self.assertFalse(self.app.us.context_busy)
        self.assertFalse(self.context.state()["rows"])

    def test_no_simulation_in_live_and_named_backup(self):
        before = self.app.app.state()
        s = self.run_job("demo")
        self.assertEqual(len(s["rows"]),3)
        self.assertEqual(s["revision"],1)
        self.assertEqual(self.request(body='{"action":"demo","revision":0}')[0],409)
        self.assertNotIn("context_version",self.join(STAMP))
        old_id = s["rows"][0]["id"]
        self.context.close()
        self.assertEqual(backup.automatic(self.scope)["status"],"saved")
        name = backup.status(self.scope)["latest"]
        stage = self.base/"recovery"
        backup.recover(self.scope,name,stage)
        self.assertEqual(backup.verify_stage(self.scope,name,stage)["bytes"],backup.verify(self.scope,name)["bytes"])
        self.assertEqual(len(list(stage.rglob("*.context.sqlite3"))),1)
        store = ContextStore(self.scope,self.ledger)
        self.addCleanup(store.close)
        self.assertIn(b"demo",store.export(old_id))
        foreign = ContextStore(self.scope,"another-ledger")
        with self.assertRaises(ValueError):
            foreign.rows(STAMP)
        after = self.app.app.state()
        for field in ("mode","cash","equity","revision"):
            self.assertEqual(before[field],after[field])

    def join(self,*times):
        return attach_context(self.scope,self.ledger,dict(live=True,rows=[
            dict(deadline=t.isoformat(),state={}) for t in times]))

    def test_publication_precision_and_time_zone_overflow(self):
        for stamp in ("2026-12-18T21:00:00.000000999Z", "0001-01-01T00:00:00+09:00",
                      "9999-12-31T23:00:00-09:00"):
            with self.assertRaises(ValueError):
                market.import_daily(HEADER+"COMP,2026-12-18,22000,"+stamp,STAMP)

    def test_no_late_import_or_lookahead(self):
        response=self.run_job("import",csv=CSV,confirmed=True)
        self.assertEqual(response["rows"][0]["code"],"COMP")
        earlier=STAMP-timedelta(seconds=1)
        self.assertNotIn("context_version",self.join(earlier))
        a,b=self.join(earlier,STAMP)["rows"]
        self.assertEqual(a["state"]["market_context"],[])
        self.assertEqual(b["state"]["market_context"][0]["price"],"22000")
        self.clock.return_value += timedelta(hours=1)
        self.run_job("import",csv=CSV.replace("22000","22500"),confirmed=True)
        self.assertEqual(self.join(STAMP)["rows"][0],b)

    def test_later_breadth_at_same_market_instant_is_not_leaked(self):
        points=[market.quote("kiwoom-kr","001",dict(at=STAMP.isoformat(),price="3000",advances=n),
                             STAMP+timedelta(seconds=n)) for n in (1,2)]
        self.context.store.save([market.series("kiwoom-kr","001","stream",points,
                                               STAMP+timedelta(seconds=3))],lambda:True)
        rows=self.join(STAMP+timedelta(seconds=1),STAMP+timedelta(seconds=2))["rows"]
        self.assertEqual([r["state"]["market_context"][0]["advances"] for r in rows],[1,2])
        self.assertNotIn("context_version",self.join(STAMP+timedelta(minutes=2)))

    def test_archive_tamper_blocks_read_and_export(self):
        saved = self.run_job("demo")["rows"][0]
        store=self.context.store
        with store.db:
            store.db.execute("UPDATE series SET body='{}'")
        with self.assertRaises(ValueError):
            store.export(saved["id"])
        with self.assertRaises(ValueError):
            self.join(STAMP)
