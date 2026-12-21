"""Synthetic contracts for the account boundary, HTTP, backups and US data. No external I/O."""
from datetime import UTC, datetime, timedelta
from http.client import HTTPConnection
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from app import argos_backup as backup
from app.argos_keys import KeyErrorLocal
from app.argos_us import USDesk, Conflict, SOURCES
from app.argos_us_keys import USKeys
from app.argos_us_store import Archive
from argos_app import LocalApp


DAY = "2026-12-18"
OPEN = datetime(2026,12,18,14,31,10,tzinfo=UTC)


class Vault:
    enabled = True
    generation = 1

    def version(self):
        return self.generation

    def read(self):
        return "private-test-key","private-test-secret","5678"

    def delete(self):
        self.generation = 0


class Fixture:
    def __init__(self, key, secret, *, guard):
        self.guard = guard

    def account(self,expected_suffix):
        assert expected_suffix == "5678" and self.guard()
        return dict(account="12345678",cash="90",equity=None,available=None,currency="USD",
                    positions=[dict(symbol="META",qty="2",price="5",avg="4")])

    def bars(self,symbol,day):
        return [dict(symbol=symbol,at=day+"T14:30:00Z",open="10",high="11",low="9",close="10",volume=15)]

    def stream(self,symbols,seconds,emit):
        assert self.guard() and 0 < seconds <= 60
        emit(dict(kind="quote",symbol=symbols[0],at="2026-12-18T14:31:01Z",bid="10",ask="11"))
        emit(dict(kind="trade",symbol=symbols[0],at="2026-12-18T14:31:06Z",price="10.25"))


class USIntegration(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(TemporaryDirectory())
        self.db = Path(root)/"ledger.sqlite3"
        self.clock = self.enterContext(patch("app.argos_us.now",return_value=OPEN+timedelta(days=2)))
        server = self.server = self.enterContext(LocalApp(0,self.db,account="qa"))
        self.ledger = server.app.account["account_id"]
        self.addCleanup(server.app.close)
        self.assertFalse(server.us.state()["enabled"])
        server.us.close()
        self.desk = server.us = USDesk(server.scope,self.ledger,True,
            vaults={p:Vault() for p in SOURCES},adapters={p:Fixture for p in SOURCES})

    def send(self,action,**fields):
        self.desk.command(dict(action=action,revision=self.desk.revision,**fields))
        if self.desk.thread:
            self.desk.thread.join(4)
            self.assertFalse(self.desk.thread.is_alive())
        return self.desk.state(500000)

    def http(self,path="/us",body=None,**overrides):
        s = self.server
        headers = {"Origin":s.url,"Content-Type":"application/json","X-Argos-Session":s.token,**overrides}
        conn = HTTPConnection(s.host,timeout=4)
        try:
            conn.request("GET" if body is None else "POST",path,body,headers)
            s.handle_request()
            reply = conn.getresponse()
            data = reply.read()
            return reply.status, json.loads(data) if "json" in reply.getheader("Content-Type") else data
        finally:
            conn.close()

    def test_http_scope_origin_no_order_or_extra_fields(self):
        self.assertEqual(self.http(**{"X-Argos-Session":"bad"})[0],403)
        self.assertEqual(self.http(body="{}",Origin="https://invalid.example")[0],403)
        for data in ('{"action":"buy","revision":0}', '{"action":"paste","revision":0,"key":"x"}',
                     '{"revision":1,"revision":0,"action":"clear"}','{"revision":false,"action":"clear"}',
                     '{"action":"history","revision":0,"provider":"both","day":"2026-12-18","confirmed":1}'):
            self.assertEqual(self.http(body=data)[0],400)
        self.assertFalse(self.http()[1]["order_enabled"])
        self.assertIsNone(self.desk.thread)
        self.server.mock54 = object()
        self.assertEqual(self.http()[0],403)
        self.assertEqual(self.http(body="{}")[0],403)
        self.server.mock54 = None

    def test_http_both_csv_fees_and_no_ledger_side_effect(self):
        before = self.server.app.state()
        body = json.dumps(dict(action="history",revision=0,day=DAY,provider="both",confirmed=True))
        self.assertIn(self.http(body=body)[0],(200,202))
        self.desk.thread.join(4)
        s = self.http()[1]
        self.assertEqual(s["error"],"")
        self.assertEqual(s["comparisons"][0]["reference_price"],"10")
        self.assertEqual([x["missing"] for x in s["bars"]],[389,389])
        url = "/us/bars.csv?provider=kiwoom&symbol=AAPL&day="+DAY
        self.assertIn(b"US,kiwoom,AAPL,USD",self.http(url)[1])
        self.assertEqual(self.http(url+"&x=0")[0],400)
        self.assertEqual(self.http(body=body)[0],409)
        terms = dict(bps="0",per_share="0",minimum="0",extras="0")
        costs = self.http(body=json.dumps(dict(action="fees",revision=s["revision"],price="337.94",qty=1,
                                              kiwoom=dict(terms,bps="25"),alpaca=terms)))[1]
        self.assertEqual([r["total"] for r in costs["fees"]["rows"]],["1.68","0.00"])
        after = self.server.app.state()
        for field in ("equity","cash","mode","revision"):
            self.assertEqual(before[field],after[field])

    def test_account_projection_fx_expiry_and_vault_change(self):
        self.send("fx",rate="1300",fee_bps=10)
        for p in SOURCES:
            s = self.send("balance",provider=p,confirmed=True,suffix="5678")
        self.assertNotIn("12345678",json.dumps(s))
        self.assertEqual(s["total"]["combined_krw"],"760000")
        self.assertEqual(s["total"]["net"],"259740")
        self.desk.vaults["kiwoom"].generation += 1
        self.assertEqual(self.desk.state()["total"]["providers"],1)
        self.desk.expires["alpaca"] = 0
        self.assertIsNone(self.desk.state()["total"])
        self.assertNotIn(b"META",Path(self.desk.archive.path).read_bytes())

    def test_suffix_guard_precedes_connection(self):
        with patch.object(Fixture,"account") as account:
            s = self.send("balance",provider="alpaca",confirmed=True,suffix="5679")
            self.assertTrue(s["error"])
            account.assert_not_called()
        self.assertIsNone(s["total"])

    def test_delete_forgets_only_selected_key(self):
        s = self.send("delete",provider="kiwoom")
        self.assertEqual(s["registered"],dict(kiwoom=False,alpaca=True))
        with self.assertRaises(Conflict):
            self.send("history",provider="both",day=DAY,confirmed=True)

    def test_no_secret_or_partial_update_on_failure(self):
        class Bad(Fixture):
            def bars(self,symbol,day):
                raise RuntimeError("private-test-secret")
        self.desk.adapters["alpaca"] = Bad
        s = self.send("history",provider="both",day=DAY,confirmed=True)
        self.assertTrue(s["error"])
        self.assertNotIn("private",json.dumps(s))
        self.assertFalse(self.desk.archive.read("kiwoom","AAPL",DAY))

    def test_conflicting_observations_do_not_overwrite(self):
        self.send("history",provider="kiwoom",day=DAY,confirmed=True)
        record = self.desk.archive.read("kiwoom","AAPL",DAY)[0]
        with self.assertRaises(ValueError):
            self.desk.archive.commit(self.desk.archive.settings, [[dict(record,volume=999)]])
        self.assertEqual(self.desk.archive.read("kiwoom","AAPL",DAY),[record])

    def test_backup_and_restore_named_profile(self):
        self.send("watch",symbols=["MSFT","AAPL"])
        self.send("fx",rate="1340.12",fee_bps=30)
        self.send("history",provider="both",day=DAY,confirmed=True)
        self.desk.close()
        scope = self.server.scope
        restored = Archive(scope,self.ledger)
        self.addCleanup(restored.close)
        self.assertEqual(restored.load()["symbols"],["MSFT","AAPL"])
        self.assertEqual(restored.load()["fx"]["rate"],"1340.12")
        self.assertTrue(restored.read("alpaca","MSFT",DAY))
        self.assertEqual(backup.automatic(scope)["status"],"saved")
        name = backup.status(scope)["latest"]
        stage = self.db.parent/"recovered"
        backup.recover(scope,name,stage)
        self.assertEqual(backup.verify_stage(scope,name,stage)["bytes"],backup.verify(scope,name)["bytes"])
        self.assertEqual(len(list(stage.rglob("*.us.sqlite3"))),1)
        foreign = Archive(scope,"invalid-ledger")
        with self.assertRaises(ValueError):
            foreign.load()

    def test_late_archive_open_rejects_stale_writer(self):
        other = Archive(self.server.scope,self.ledger)
        self.addCleanup(other.close)
        stale = other.load()
        self.send("watch",symbols=["META"])
        with self.assertRaises(ValueError):
            other.commit(stale)
        self.assertEqual(other.load()["symbols"],["META"])

    def test_stream_freshness_and_regular_session_only(self):
        with self.assertRaises(Conflict):
            self.send("stream",provider="both",confirmed=True)
        self.clock.return_value = OPEN
        with self.assertRaises(ValueError):
            self.send("history",provider="alpaca",day=DAY,confirmed=True)
        s = self.send("stream",provider="both",confirmed=True)
        self.assertEqual(len(s["quotes"]),2)
        self.assertTrue(all(not q["stale"] and q["price"]=="10.25" and q["bid"] is None for q in s["quotes"]))
        self.clock.return_value += timedelta(seconds=5)
        self.assertTrue(all(q["stale"] for q in self.desk.state()["quotes"]))
        self.server.pause_gateway()
        self.assertFalse(self.desk.state()["quotes"])

    def test_stop_between_response_and_commit(self):
        started,release = Event(),Event()
        class Slow(Fixture):
            def bars(self,*args):
                started.set()
                release.wait(3)
                return super().bars(*args)
        self.desk.adapters["kiwoom"] = Slow
        self.desk.command(dict(action="history",provider="kiwoom",day=DAY,confirmed=True,revision=0))
        self.assertTrue(started.wait(2))
        with self.assertRaises(Conflict):
            self.desk.command(dict(action="clear",revision=1))
        self.desk.stop()
        release.set()
        self.desk.thread.join(3)
        self.assertFalse(self.desk.state()["bars"])
        self.assertFalse(Path(self.desk.archive.path).exists())

    def test_separate_vault_targets_and_no_real_form(self):
        left,right = (USKeys(self.db,p) for p in SOURCES)
        self.assertNotEqual(left.target,right.target)
        self.assertNotEqual(left.target,USKeys(self.server.db,"kiwoom").target)
        with self.assertRaises(KeyErrorLocal):
            right.validate("AK"+"A"*18,"a"*40,"1234")
        with self.assertRaises(KeyErrorLocal):
            left.validate("PK"+"A"*18,"a"*40,"1234")
