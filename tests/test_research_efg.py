"""Research panels through the actual loopback handler, operating on disposable accounts only."""
from contextlib import closing
from http.client import HTTPConnection
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from argos_app import LocalApp
from app.argos_backup import automatic, catalog, verify


class ResearchHTTP(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "paper.sqlite3"
        self.app = LocalApp(0, self.path)
        self.addCleanup(self.close)

    def close(self):
        app = self.app
        if not app.feed.closed:
            app.server_close()
            for service in (app.feed, app.gateway, app.lab, app.diagnostics, app.comparisons, app.app):
                service.close()

    def request(self, route, body=None, expected=200, **change):
        app = self.app
        headers = {"Origin":app.url, "X-Argos-Session":app.token, "Content-Type":"application/json", **change}
        if isinstance(body, dict):
            body = json.dumps(body)
        with closing(HTTPConnection(app.host, timeout=7)) as conn:
            conn.request("GET" if body is None else "POST", route, body, headers)
            app.handle_request()
            response = conn.getresponse()
            output = response.read()
            self.assertEqual(response.status, expected, output[:120])
            self.assertEqual(response.getheader("Cache-Control"), "no-store")
            self.assertNotIn(app.token.encode(), output)
            self.assertNotIn(self.app.app.account["account_id"].encode(), output)
            self.assertNotIn(str(self.path).encode(), output)
            return json.loads(output)

    def test_scope_and_origin(self):
        for route in ["/newsroom","/studio","/studio/export?run_id="+"b"*32,
                      "/study46","/study46/export?run_id="+"b"*32,"/forward","/forward/export?run_id="+"b"*32]:
            self.request(route, expected=403, **{"X-Argos-Session":""})
            self.request(route, expected=403, Host="example.invalid")
        for route in ["/newsroom","/studio","/study46","/forward"]:
            self.request(route, {}, 403, Origin="https://example.invalid")
            self.request(route, {}, 403, **{"Content-Type":"text/plain"})
            self.request(route+"?action=buy", expected=400)
            self.assertFalse(self.request(route)["order_enabled"])
        self.request("/studio/export?run_id=../../bad", expected=400)
        self.request("/studio/export?run_id="+"b"*32, expected=409)
        self.request("/study46/export?run_id=../../bad", expected=400)
        self.request("/study46/export?run_id="+"b"*32, expected=409)
        self.request("/forward/export?run_id=../../bad", expected=400)
        self.request("/forward/export?run_id="+"b"*32, expected=409)

    def test_strict_json_and_no_order_fields(self):
        for route in ["/newsroom","/studio","/study46","/forward"]:
            for raw in ['[]','{"action":"clear","action":"train"}','{"revision":NaN}','x'*16385]:
                self.request(route, raw, 400)
            for key in ("qty","order","model_key","token","url","target","account"):
                self.request(route, dict(action="clear",revision=0,**{key:"invalid"}),409)
            self.assertEqual(self.request(route)["revision"],0)

    def test_candidate_does_not_launch_feed_or_spend_budget(self):
        route = "/newsroom"
        self.request(route, dict(action="collect",revision=0,source="demo"),202)
        self.app.newsroom.thread.join(5)
        state = self.request(route)
        rid = state["stories"][0]["id"]
        body = dict(action="analyze",revision=state["revision"],provider="openai",story_id=rid,confirmed=False)
        with patch("app.argos_newsroom.models.fetch_once",side_effect=AssertionError) as fetch:
            self.request(route,body,409)
            fetch.assert_not_called()
        body.update(provider="mock")
        self.request(route,body,202)
        self.app.newsroom.thread.join(5)
        self.request(route,body,409)
        state = self.request(route)
        self.assertTrue(state["results"][0]["eligible"])
        self.assertEqual(state["budget"]["used"],0)
        self.assertFalse(self.app.feed.thread or self.app.gateway.enabled)
        self.assertFalse(self.request(route,dict(action="clear",revision=state["revision"]))["results"])

    def test_interlock_and_malformed_reply(self):
        with patch.object(self.app.studio,"state",return_value={"order_enabled":True}):
            self.request("/studio",expected=409)
        with patch.object(self.app.newsroom,"state",side_effect=ValueError("private value")):
            self.assertNotIn("private", self.request("/newsroom",expected=409)["error"])

    def test_studio_export_booking_and_backup(self):
        body = dict(action="train",revision=0,source="synthetic",run_ids=[],epochs=2,
                    fee_bps=10,tax_bps=20,slippage_bps=5)
        before = self.app.app.account.copy()
        self.request("/studio",dict(body,qty=1),409)
        self.request("/studio",body,202)
        self.app.studio.thread.join(45)
        state = self.request("/studio")
        self.assertFalse(state["busy"] or state["error"],state["error"])
        self.request("/studio",body,409)
        data = self.request("/studio/export?run_id="+state["selected"])
        self.assertEqual(len(data["diagnostics"]),216)
        self.assertEqual(data["report"],state["report"])
        self.assertEqual(before,self.app.app.account)
        self.close()
        scope = self.app.scope
        self.assertEqual(automatic(scope)["status"],"saved")
        verify(scope,catalog(scope)[0]["id"])
