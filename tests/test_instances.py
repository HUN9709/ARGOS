"""5.7.5–7 offline HTTP, profile, persistence and read-only comparison scenarios."""
from datetime import datetime, timedelta, UTC
from http.client import HTTPConnection
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from app import argos_backup as backup
from app.argos_us_store import sessions
from app.argos_us import USDesk
from argos_app import LocalApp


def candles(provider, code, offset):
    day = "2026-12-18"
    base = datetime.fromisoformat(day+"T14:30:00Z")
    data = []
    for minute in range(60):
        price = str(offset+minute)
        data.append(dict(symbol=code, at=(base+timedelta(minutes=minute)).isoformat(),
                         open=price, high=price, low=price, close=price, volume=100+minute))
    return sessions.normalize(provider,code,day,data)


class FakeVault:
    enabled = True
    version_number = 7

    def version(self):
        return self.version_number

    def read(self):
        return "local","test","8001"


class MockData:
    def __init__(self, key, secret, *, guard):
        self.guard = guard

    def account(self,expected_suffix):
        assert expected_suffix=="8001" and self.guard()
        return dict(account="99998001", cash="900", equity=None, available=None, currency="USD",
                    positions=[dict(symbol="IONQ",qty="7",price="36",avg="35")])


class InstancesHTTP(unittest.TestCase):
    def setUp(self):
        self.db = Path(self.enterContext(TemporaryDirectory()))/"test.sqlite3"
        self.launch()

    def launch(self, account="qa"):
        self.app = LocalApp(0,self.db,account=account)
        self.s = self.http()[1]

    def close(self):
        self.app.server_close()
        self.app.app.close()

    def tearDown(self):
        self.close()

    def http(self, body=None, path="/instances", **overrides):
        app = self.app
        headers = {"Origin":app.url,"Content-Type":"application/json","X-Argos-Session":app.token,**overrides}
        client = HTTPConnection(app.host,timeout=5)
        try:
            raw = json.dumps(body).encode() if body is not None and not isinstance(body, bytes) else body
            client.request("GET" if body is None else "POST",path,raw,headers)
            app.handle_request()
            response = client.getresponse()
            return response.status, json.loads(response.read())
        finally:
            client.close()

    def act(self, action, **fields):
        body = dict(revision=self.s["revision"], request_id=uuid4().hex, action=action, **fields)
        code, self.s = self.http(body)
        self.assertEqual(code,200,self.s.get("error"))
        self.assertFalse(self.s["order_enabled"])
        return body

    def create(self):
        self.act("theme_draft",text="미국 양자컴퓨터 테마 만들어줘")
        self.act("theme_save",draft_id=self.s["draft"]["id"],apply=True)
        self.spec = dict(theme_id=self.s["themes"][0]["id"],name="양자 관찰",market="US",interval=5,
                         overrides={"US:IONQ":dict(interval=1,policy_id="rule")},policy_id="rule")
        self.act("recipe_save",**self.spec)
        self.recipe = self.s["recipes"][0]["id"]

    def start(self, account="replay-kiwoom", symbols=None, cost=0):
        self.act("start",recipe_id=self.recipe,account_id=account,symbols=symbols or ["US:IONQ"],
                 capital=10001,cost_bps=cost)
        return self.s["instances"][-1]

    def test_authorization_and_untrusted_body(self):
        self.assertEqual(self.http(**{"X-Argos-Session":"bad"})[0],403)
        self.assertEqual(self.http({}, Origin="null")[0],403)
        self.assertEqual(self.http({}, **{"Content-Type":"text/plain"})[0],403)
        for body in (b'{"action":"start","action":"stop"}', b"["*17000, [], {"revision":True},
                     dict(action="order",revision=0,request_id="abc12345"),
                     dict(action="theme_draft",text="미국 양자컴퓨터",account="abc",revision=0,request_id="abc12345")):
            self.assertEqual(self.http(body)[0],400)
        self.assertEqual(self.http()[1]["revision"],0)
        try:
            self.app.mock54 = True
            self.assertEqual(self.http()[0],403)
            self.assertEqual(self.http({})[0],403)
        finally:
            self.app.mock54 = None

    def test_double_apply_is_idempotent_conflicts_rejected(self):
        self.act("theme_draft",text="미국 양자컴퓨터")
        body = self.act("theme_save",draft_id=self.s["draft"]["id"],apply=True)
        self.assertEqual(self.http(body),(200,self.s))
        self.assertEqual(self.http(dict(body, apply=False))[0],409)
        self.assertEqual(self.http(dict(body, request_id=uuid4().hex))[0],409)
        self.assertEqual(len(self.s["watch"]),4)
        self.assertEqual(sum(r["waiting"] for r in self.s["watch"]),1)

    def test_sync_suggests_without_subscribing_or_overwriting(self):
        self.create()
        self.act("sync",market="US")
        us = self.http(path="/us")[1]
        self.assertEqual(us["symbols"],["AAPL"])
        self.assertEqual(len(us["preset"]["symbols"]),3)
        self.assertFalse(us["busy"])
        self.act("theme_manual",symbol="KR:005930",apply=True)
        self.act("sync",market="KR")
        self.assertEqual(self.http(path="/feed")[1]["preset"]["symbols"],["005930"])
        self.act("theme_manual",symbol="KR:005930",apply=False)
        self.assertIsNone(self.http(path="/feed")[1]["preset"])

    def test_two_observers_different_costs_same_bars_and_frozen_members(self):
        self.create()
        a = self.app.us.archive
        a.commit(a.load(),[candles("kiwoom","IONQ",60),candles("alpaca","IONQ",100)])
        first = self.start()
        second = self.start(cost=90)
        third = self.start("replay-alpaca")
        x,y,z = [r["results"][0] for r in (first,second,third)]
        self.assertEqual(x["interval"],1)
        self.assertEqual(x["input_id"],y["input_id"])
        self.assertNotEqual(x["input_id"],z["input_id"])
        self.assertGreater(x["decisions"],0)
        self.assertGreater(x["return_pct"],y["return_pct"])
        self.assertEqual(x["at"],"2026-12-18T10:30:00-05:00")
        self.act("recipe_save",base_id=self.recipe,**dict(self.spec,interval=15,overrides={}))
        self.act("theme_archive",theme=self.spec["theme_id"])
        self.act("recipe_archive",recipe_id=self.recipe)
        self.act("refresh",instance_id=first["id"])
        self.assertEqual(self.s["instances"][0]["results"], first["results"])
        self.assertEqual(len(self.s["watch"]),1)
        for r in (first,second,third):
            self.act("stop",instance_id=r["id"])
        self.assertEqual(self.s["watch"],[])
        self.assertFalse(self.app.app.account["positions"])

    def test_account_change_expiry_and_no_credential_persistence(self):
        self.create()
        app = self.app
        app.us.close()
        vaults = {p:FakeVault() for p in ("kiwoom","alpaca")}
        app.us = USDesk(app.scope,app.app.account["account_id"],True,vaults=vaults,
                        adapters=dict(kiwoom=MockData,alpaca=MockData))
        desk = app.us
        def balance(p):
            desk.command(dict(action="balance",revision=desk.revision,confirmed=True,provider=p,suffix="8001"))
            desk.thread.join(4)
            self.assertFalse(desk.error)
        for p in vaults:
            balance(p)
        first = self.start("paper-kiwoom")
        self.start("paper-alpaca")
        self.assertEqual(first["results"][0]["account_held"],"7")
        self.assertIsNone(first["results"][0]["return_pct"])
        self.assertNotIn("99998001",json.dumps(self.s))
        self.assertNotIn("99998001",json.dumps(app.instances.workspace.load()))
        self.assertNotIn("account_bindings",json.dumps(self.s))
        vaults["kiwoom"].version_number += 1
        self.s = self.http()[1]
        self.assertEqual([r["status"] for r in self.s["instances"]],["paused","running"])
        self.assertIsNone(self.s["instances"][0]["results"][0]["account_held"])
        balance("kiwoom")
        bad = dict(action="resume",revision=self.s["revision"],request_id=uuid4().hex,instance_id=first["id"])
        self.assertEqual(self.http(bad)[0],400)
        desk.expires["alpaca"] = 0
        self.assertEqual(self.http()[1]["instances"][1]["status"],"paused")

    def test_scope_backup_restart_no_auto_replay(self):
        self.create()
        row = self.start(symbols=["US:IONQ","US:RGTI"])
        self.assertEqual(sum(r["capital"] for r in row["results"]),10001)
        scope = self.app.scope
        self.close()
        record = backup.create(scope)
        backup.verify(scope,record["id"])
        backup.recover(scope,record["id"],self.db.parent/"restored")
        self.launch("other")
        self.assertEqual(self.s["themes"],[])
        self.close()
        self.launch()
        self.assertEqual(self.s["instances"][0]["status"],"paused")
        self.act("resume",instance_id=row["id"])
        self.assertEqual(self.s["instances"][0]["status"],"running")
        self.act("archive",instance_id=row["id"])
        self.assertFalse(self.s["instances"])

    def test_ollama_explicit_local_draft_guards_and_idempotency(self):
        from app.argos_modules import load
        from threading import Event
        gate = Event()
        self.addCleanup(gate.set)
        body = dict(revision=0, request_id=uuid4().hex, action="theme_draft",
                    text="미국 우주 기술 테마 만들어줘",exclude=["US:IONQ"])
        def infer(topic, market, names):
            gate.wait(3)
            return ["US:IONQ","US:RGTI"]
        with patch.object(load("ai.theme_suggest"), "suggest", side_effect=infer) as ollama:
            code, ticket = self.http(body, "/instances/suggest")
            self.assertEqual(code,202)
            url = "/instances/suggest?id="+ticket["job_id"]
            self.assertEqual(self.http(path=url)[0],202)
            self.assertEqual(self.http(body, "/instances/suggest")[1],ticket)
            gate.set()
            self.app.instances.job.thread.join(2)
            code, self.s = self.http(path=url)
            self.assertEqual(code,200)
            self.assertEqual(self.s["draft"]["symbols"],["US:RGTI"])
            self.assertFalse(self.s["watch"])
            self.assertEqual(self.http(path=url)[1], self.s)
            self.assertEqual(ollama.call_count,1)
            topic, market, names = ollama.call_args.args
            self.assertEqual((topic,market),("우주 기술","US"))
            self.assertTrue(all(k.startswith("US:") for k in names))
            self.act("theme_save",draft_id=self.s["draft"]["id"],apply=True)
            self.assertEqual(self.s["watch"][0]["symbol"],"US:RGTI")

    def test_late_model_result_and_offline_failure(self):
        from app.argos_modules import load
        body = dict(revision=0,request_id=uuid4().hex,action="theme_draft",text="미국 반도체")
        for result in (RuntimeError("sensitive data"),["US:IONQ"]):
            with patch.object(load("ai.theme_suggest"),"suggest",side_effect=[result]):
                body["request_id"] = uuid4().hex
                code, ticket = self.http(body,"/instances/suggest")
                self.assertEqual(code,202)
                self.app.instances.job.thread.join(2)
                if type(result) is list:
                    self.act("theme_manual",symbol="US:IONQ",apply=True)
                code, err = self.http(path="/instances/suggest?id="+ticket["job_id"])
                self.assertEqual(code,409)
                self.assertNotIn("sensitive",err["error"])
                self.assertIsNone(self.http()[1]["draft"])

    def test_most_recent_trading_day_and_verified_codes(self):
        store = self.app.history.store
        for day, code, source in (("2026-12-17","005930","csv"),("2026-12-15","005930","csv"),
                                  ("2026-12-17","111222","kiwoom_mock")):
            rows = [dict(symbol=code,interval="1m",date=day,time=f"09:{i:02d}",volume=5000,
                         open=100+i,high=100+i,low=100+i,close=100+i) for i in range(30)]
            store.save(rows,source=source)
        self.act("theme_draft",text="국내 반도체",include=["111222"])
        self.assertIn("KR:111222",self.s["draft"]["symbols"])
        self.act("theme_save",draft_id=self.s["draft"]["id"],apply=True)
        self.act("recipe_save",name="국내 반도체",theme_id=self.s["themes"][0]["id"],
                 market="KR",interval=5,policy_id="rule",overrides={})
        self.recipe = self.s["recipes"][0]["id"]
        item = self.start("local-kr",["KR:005930"])["results"][0]
        self.assertEqual(item["at"],"2026-12-17T09:30:00+09:00")

    def test_bad_digest_does_not_reset_or_block_other_screens(self):
        self.create()
        self.app.instances.workspace.close()
        path = str(self.app.scope.db)+".instances.sqlite3"
        db = sqlite3.connect(path)
        with db:
            db.execute("UPDATE workspace SET payload='{}'")
        db.close()
        self.assertEqual(self.http()[0],503)
        self.assertEqual(self.http(path="/us")[0],200)
        self.assertEqual(self.http(path="/feed")[0],200)
        self.assertEqual(self.http()[0],503)
