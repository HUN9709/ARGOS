"""5.7.7. Train, verify and replay two immutable Q recipes through the loopback app."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from http.client import HTTPConnection
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch
from uuid import uuid4

from argos_app import LocalApp
from app.argos_keys import CredentialStore
from app.argos_workers import Job


def sample():
    for code in ("005930", "000660"):
        for i in range(45):
            price = 90000 + 30*i
            yield dict(symbol=code, date="2025-12-15", time=f"09:{i:02d}", interval="1m",
                       open=price, high=price, low=price, close=price, volume=20+i)


class StudioInstances(unittest.TestCase):
    def setUp(self):
        db = Path(self.enterContext(TemporaryDirectory()))/"연구.sqlite3"
        self.keys = self.enterContext(patch.object(CredentialStore,"read", side_effect=AssertionError))
        self.client = self.enterContext(ThreadPoolExecutor(max_workers=1))
        self.app = self.enterContext(LocalApp(0,db,owner="trial",account="research"))
        for item in (self.app.feed, self.app.gateway, self.app.lab, self.app.diagnostics,
                     self.app.comparisons, self.app.app):
            self.addCleanup(item.close)
        self.app.timeout = 5
        self.revision = 0

    def request(self, path="/instances", body=None, expected=200):
        app = self.app
        def call():
            with closing(HTTPConnection(app.host,timeout=15)) as conn:
                headers = {"Origin":app.url, "Content-Type":"application/json", "X-Argos-Session":app.token}
                payload = json.dumps(body,ensure_ascii=False).encode() if body else None
                conn.request("POST" if body else "GET", path, payload, headers)
                response = conn.getresponse()
                return response.status, response.read()
        future = self.client.submit(call)
        app.handle_request()
        code, raw = future.result(timeout=16)
        self.assertEqual(code,expected,raw[:180].decode(errors="replace"))
        self.assertNotIn(app.token.encode(),raw)
        self.assertNotIn(app.app.account["account_id"].encode(),raw)
        data = json.loads(raw)
        if expected in (200,202):
            self.assertIs(data["order_enabled"],False)
            if path == "/instances":
                self.revision = data["revision"]
        return data

    def command(self, action, *, expected=200, **params):
        body = dict(action=action, revision=self.revision, request_id=uuid4().hex, **params)
        return self.request(body=body,expected=expected)

    def wait_studio(self):
        self.app.studio.thread.join(60)
        state = self.request("/studio")
        self.assertFalse(state["busy"] or state["error"],state["error"])
        return state

    def test_verified_studio_policy_overrides_and_comparison(self):
        before = deepcopy(self.app.app.account)
        source = self.app.history.store.save(sample(),source="demo",basis="raw")
        train = dict(action="train",revision=0,source="synthetic",run_ids=[],epochs=1,
                     fee_bps=10,tax_bps=20,slippage_bps=5)
        self.request("/studio",train,202)
        trained = self.wait_studio()
        rid = trained["selected"]
        self.assertFalse(trained["report"]["verified"])
        self.assertEqual([x["id"] for x in self.request()["policies"]],["rule"])
        self.request("/studio",dict(action="verify",run_id=rid,revision=trained["revision"]),202)
        verified = self.wait_studio()
        self.assertTrue(verified["report"]["verified"])
        selection = self.request()["policies"]
        trade, risk = (next(x["id"] for x in selection if x["role"] == role and x["seed"] == 7)
                       for role in ("trade","risk"))
        draft = self.command("theme_draft",text="국내 반도체 테마 만들어줘")["draft"]
        state = self.command("theme_save",draft_id=draft["id"],apply=True)
        common = dict(theme_id=state["themes"][0]["id"],market="KR",interval=5,overrides={},
                      name="매매 비교",policy_id=trade)
        a, b = "KR:005930", "KR:000660"
        for wrong in (dict(interval=1), dict(policy_id=trade.replace(":trade:",":risk:")),
                      dict(overrides={a:dict(interval=15,policy_id=risk)})):
            self.command("recipe_save",expected=400,**dict(common,**wrong))
        self.assertEqual(self.request()["recipes"],[])
        one = self.command("recipe_save",**common)["recipes"][-1]
        overrides = {b:dict(interval=1,policy_id="rule")}
        two = self.command("recipe_save",**dict(common,policy_id=risk,name="위험 비교",
                                                overrides=overrides))["recipes"][-1]
        options = dict(account_id="local-kr",symbols=[a,b],capital=20000000,cost_bps=20)
        first = self.command("start",recipe_id=one["id"],**options)["instances"][-1]
        view = self.command("start",recipe_id=two["id"],**dict(options,cost_bps=40))
        second = view["instances"][-1]
        self.assertEqual(view["instances"][0],first)
        self.assertNotEqual(first["id"],second["id"])
        left, right = [{r["symbol"]:r for r in instance["results"]} for instance in (first,second)]
        for code in (a,b):
            self.assertEqual(left[code]["input_id"],right[code]["input_id"])
            self.assertIn(source["id"][:8],left[code]["source"])
            self.assertEqual((left[code]["policy_id"],left[code]["decisions"]),(trade,7))
            self.assertEqual(left[code]["policy"]["model_id"],verified["report"]["model_id"])
            self.assertEqual(left[code]["policy"]["run_id"],rid)
            self.assertEqual(left[code]["capital"],10000000)
            self.assertEqual((left[code]["cost_bps"],right[code]["cost_bps"]),(20,40))
            self.assertIsNotNone(left[code]["return_pct"])
        self.assertEqual((right[a]["policy_id"],right[a]["decisions"]),(risk,7))
        self.assertEqual((right[b]["policy_id"],right[b]["decisions"]),("rule",44))
        self.assertGreater(right[b]["fees"],0)

        # Hold only the start of the real worker to make the unverified interval observable.
        gate, run = Event(), Job.run
        def wait(job,*args,**kwargs):
            if not gate.wait(20):
                raise TimeoutError
            return run(job,*args,**kwargs)
        with patch.object(Job,"run",wait):
            try:
                self.request("/studio",dict(action="verify",run_id=rid,revision=verified["revision"]),202)
                self.assertEqual([x["id"] for x in self.request()["policies"]],["rule"])
                self.command("refresh",instance_id=first["id"],expected=400)
                self.assertEqual(self.request()["instances"],view["instances"])
            finally:
                gate.set()
            reviewed = self.wait_studio()
        self.assertEqual(reviewed["report"]["replay_id"],verified["report"]["replay_id"])
        refreshed = self.command("refresh",instance_id=first["id"])["instances"]
        self.assertEqual(refreshed[0]["results"],first["results"])
        self.assertEqual(refreshed[1],second)
        self.assertEqual(self.app.app.account,before)
        self.assertFalse(self.app.feed.thread or self.app.gateway.enabled)
        self.keys.assert_not_called()
