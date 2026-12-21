"""5.7.8–14. Exercise the local HTTP boundary, profile restart and ledger backup."""
from http.client import HTTPConnection
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from app import argos_backup as backup
from app.argos_depth import lab
from argos_app import LocalApp


class DepthHTTP(unittest.TestCase):
    def setUp(self):
        self.db = Path(self.enterContext(TemporaryDirectory()))/"test.sqlite3"
        self.launch()

    def launch(self, account="qa"):
        self.app = LocalApp(0,self.db,account=account)
        self.state = self.http()[1]

    def close(self):
        self.app.server_close()
        self.app.feed.close()
        self.app.gateway.close()
        self.app.app.close()

    def tearDown(self):
        self.close()

    def http(self, body=None, **headers):
        client = HTTPConnection(self.app.host,timeout=10)
        try:
            raw = json.dumps(body).encode() if body is not None and type(body)!=bytes else body
            client.request("GET" if raw is None else "POST","/depth",raw,{"Origin":self.app.url,
                           "Content-Type":"application/json","X-Argos-Session":self.app.token,**headers})
            self.app.handle_request()
            response = client.getresponse()
            return response.status,json.loads(response.read())
        finally:
            client.close()

    def act(self, action, *, error=False, **fields):
        code, state = self.http(dict(action=action,revision=self.state["revision"],**fields))
        self.assertIn(code,(200,202),state.get("error"))
        if state["busy"]:
            self.app.depth.thread.join(15)
            code, state = self.http()
            self.assertEqual(code,200)
        self.assertFalse(state["busy"])
        self.assertFalse(state["order_enabled"])
        self.assertEqual(bool(state["error"]),error,state["error"])
        self.state = state
        return state

    def test_session_origin_schema_stale_generation_and_default_settings(self):
        self.assertEqual(self.http(**{"X-Argos-Session":"foreign"})[0],403)
        body = dict(action="demo",revision=0)
        for key,value in (("Origin","https://example.org"),("Content-Type","text/plain")):
            self.assertEqual(self.http(body,**{key:value})[0],403)
        for bad in (dict(body,path="x"),dict(body,action="order"),dict(body,revision=False),
                    dict(body,action="stream",confirmed=True,symbols=["005930"],seconds=10),
                    dict(body,action="prune",confirmed=False),dict(body,action="jev_key"),
                    b'{"action":"demo","revision":0,"revision":0}'):
            self.assertEqual(self.http(bad)[0],400)
        self.assertFalse(self.app.depth.store.catalog.exists())
        cfg = self.state["settings"]
        self.assertEqual((cfg["max_gb"],cfg["free_gb"]),(30,5))
        self.act("settings",settings=dict(cfg,on_full="oldest",max_gb=2))
        self.assertEqual(self.http(body)[0],409)
        self.assertEqual(self.state["settings"]["on_full"],"oldest")

    def test_demo_analysis_recipe_reopen_and_catalog_backup(self):
        ledger = self.app.account_view()
        batches = self.act("demo")["batches"]
        self.assertEqual(len(batches),5)
        self.assertEqual(sum(b["ticks"]+b["books"] for b in batches),5400)
        ids = [b["id"] for b in batches]
        run = self.act("analyze",ids=ids,config={},model="rule",answers="",confirmed=False)["result"]
        self.assertEqual(run["split"]["test_days"],2)
        self.assertGreater(run["summary"]["fees"],0)
        self.assertTrue(all(b["protected"] for b in self.state["batches"]))
        self.act("save_recipe",name="테스트 5초",run_id=run["run_id"])
        self.act("backup")
        self.assertGreater(self.state["storage"]["backup_bytes"],0)
        self.act("verify")
        self.assertEqual(self.app.account_view(),ledger)
        scope = self.app.scope
        self.close()
        record = backup.create(scope)
        backup.verify(scope,record["id"])
        backup.recover(scope,record["id"],self.db.parent/"restored")
        self.launch("other")
        self.assertEqual(self.state["runs"],[])
        self.assertEqual(self.state["batches"],[])
        self.close()
        self.launch()
        self.assertEqual(self.state["result"],run)
        self.assertEqual(self.state["presets"][0]["config"],run["config"])
        self.assertEqual(self.act("show",run_id=run["run_id"])["result"],run)
        self.act("verify")

    def test_import_exact_replay_settings_and_invalid_or_unrelated_inputs(self):
        rows = lab.demo()[:240]
        raw = "\n".join(json.dumps(r) for r in rows)
        for text in ('{"price":1,"price":2}',raw+'\n{}',raw+'\n'+json.dumps(rows[0])):
            state = self.act("import",text=text,error=True)
            self.assertFalse(state["batches"])
        self.act("settings",settings=dict(self.state["settings"],levels=1,codec="none"))
        batch, = self.act("import",text=raw)["batches"]
        ids = [batch["id"]]
        self.act("pin",ids=ids,pinned=True)
        self.assertTrue(self.state["batches"][0]["pinned"])
        self.assertEqual(batch["levels"],1)
        options = dict(ids=ids,config=dict(context_s=0),confirmed=False)
        run = self.act("analyze",model="rule",answers="",**options)["result"]
        self.assertIsNone(run["best"])
        ts = run["summary"]["history"][-1]["ts"]
        with patch("app.argos_depth.jev.predict",side_effect=AssertionError):
            bad = json.dumps([dict(ts=ts+1,action="BUY",latency_ms=30)])
            self.act("analyze",model="replay",answers=bad,error=True,**options)
            reply = json.dumps([dict(ts=ts,action="HOLD",latency_ms=30)])
            replay = self.act("analyze",model="replay",answers=reply,**options)["result"]
            self.assertEqual(replay["answers"],json.loads(reply))
            self.assertEqual(replay["calls"],0)
            self.assertEqual(self.http(dict(action="analyze",revision=self.state["revision"],
                                            answers="",model="jev",**options))[0],400)
            extra = self.act("import",text=raw)["batches"][0]
            self.act("analyze",model="rule",answers="",config={},confirmed=False,
                     ids=ids+[extra["id"]],error=True)

    def test_rejected_small_posts_return_403_without_parsing_body(self):
        from concurrent.futures import ThreadPoolExecutor
        from http.client import HTTPConnection

        def post(path):
            conn = HTTPConnection(self.app.host,timeout=5)
            try:
                conn.request("POST",path,b"not valid json"*1024,
                             {"Origin":self.app.url,"Content-Type":"application/json","X-Argos-Session":"stale"})
                reply = conn.getresponse()
                return reply.status,reply.read()
            finally:
                conn.close()

        with ThreadPoolExecutor(max_workers=1) as pool, patch.object(self.app.depth,"command") as execute:
            for path in ("/depth","/history")*8:
                task = pool.submit(post,path)
                self.app.handle_request()
                self.assertEqual(task.result(timeout=6),(403,b"{}"))
            execute.assert_not_called()

    def test_paper_acceptance_excludes_research(self):
        with patch.object(self.app,"mock54",object()):
            self.assertEqual(self.http()[0],403)
            self.assertEqual(self.http(dict(action="demo",revision=0))[0],403)
