"""End-to-end historical worker checks with local fixtures only."""
from contextlib import closing
from datetime import datetime
import json
from threading import Event
import unittest
from unittest.mock import MagicMock, patch

from app.argos_feed import Feed
from app.argos_forward import DEFAULT, experiment, plan
from app.argos_history import History, book_for, kiwoom, tape
from app.argos_registry import Registry, verify_result
from app.argos_scope import open_scope
from app.argos_studio import Studio


class Pipeline(unittest.TestCase):
    def setUp(self):
        self.scope = open_scope(":memory:")
        self.owner = self.enterContext(closing(Studio(self.scope,"trial")))
        self.vault = MagicMock()
        self.vault.read.return_value = ("fixture-key","fixture-secret")
        self.feed = self.enterContext(closing(Feed(self.scope,"trial",vault=self.vault)))
        self.h = self.enterContext(closing(History(self.owner,self.feed)))
        self.http = self.enterContext(patch.object(kiwoom.kiwoom,"HTTPSConnection"))
        self.args = dict(action="kiwoom",revision=0,confirmed=True,interval="1m",symbols=["005930"],
                         max_pages=1,start="2022-01-03",end="2022-01-07")
        self.cfg = dict(DEFAULT,days=4,train_days=1,validation_days=1,test_days=1,gap_days=0,holdout_days=1)
        self.rows = [dict(r,symbol="005930") for r in tape.demo_rows(5) if r["symbol"]=="980001"][55:]

    def dispatch(self,body):
        self.h.command(body)
        self.h.thread.join(5)
        state = self.h.state()
        self.assertFalse(state["busy"] or state["order_enabled"] or self.feed.backfill)
        return state

    def test_authorization_required_and_host_is_not_configurable(self):
        for fields in (dict(confirmed=False),dict(confirmed=1),dict(host="example.invalid"),
                       dict(symbols=["005930_NX"]),dict(max_pages=True),dict(parent="a"*32)):
            with self.assertRaises(ValueError):
                self.h.command(dict(self.args,**fields))
        self.feed.active="stream"
        with self.assertRaises(ValueError):
            self.h.command(self.args)
        self.vault.read.assert_not_called()
        self.http.assert_not_called()

    def test_mock_protocol_to_snapshot_to_sealed_evaluation(self):
        def reply(data,headers):
            r=MagicMock(status=200)
            r.__enter__.return_value=r
            r.getheader.side_effect=headers.get
            r.read.return_value=json.dumps(data).encode()
            return r
        rows=[dict(cntr_tm=r["date"].replace("-","")+r["time"].replace(":","")+"00",
                   open_pric=str(r["open"]),high_pric=str(r["high"]),low_pric=str(r["low"]),
                   cur_prc=str(r["close"]),trde_qty=str(r["volume"])) for r in reversed(self.rows)]
        self.http.return_value.getresponse.side_effect=[
            reply(dict(return_code=0,token_type="bearer",token="fixture-token",expires_dt="20220201200000"),{}),
            reply(dict(return_code=0,stk_cd="005930",stk_min_pole_chart_qry=rows),
                  {"api-id":"ka10080","cont-yn":"Y","next-key":"fixture-cursor"})]
        stamp=datetime.fromisoformat("2022-01-12T21:00:00+09:00")
        with patch.object(kiwoom.kiwoom,"_now",return_value=stamp):
            state=self.dispatch(self.args)
        self.assertFalse(state["error"],state["error"])
        self.assertNotIn("fixture-",json.dumps(state))
        info=state["datasets"][0]
        self.assertEqual(info["coverage"],dict(start="2022-01-03",end="2022-01-07",pages=1,
                         complete=False,symbols=["005930"],missing=1950-220))
        with closing(History(self.owner,self.feed)) as again:
            self.assertEqual(again.state()["datasets"],[info])
        st=self.dispatch(dict(action="prepare",revision=state["revision"],dataset_id=info["id"],
                              start=info["start"],end=info["end"],symbols=info["symbols"]))
        market=self.h.freeze(st["quality"]["token"])
        reg=dict(plan=plan(self.cfg,market),config=self.cfg)
        prefix=self.h.selected_rows(reg,False)
        self.assertEqual(len(prefix),165)
        self.assertLess(max(r["date"] for r in prefix),market["dates"][-1])
        with self.assertRaises(ValueError):
            book_for(reg["plan"]["schedule"],market,self.rows,False)
        prefix[-1]["volume"]+=1
        with self.assertRaises(ValueError):
            book_for(reg["plan"]["schedule"],market,prefix,False)
        selection=None
        for phase in ("walk","final"):
            payload=dict(phase=phase,registration=reg,run_id="a"*32,rows=self.h.selected_rows(reg,phase=="final"))
            if selection:
                payload.update(selection=selection,selection_id=sid)
            result=experiment(payload,lambda *_:None)
            verify_result(result,reg,phase,payload["run_id"],payload.get("selection_id"))
            selection,sid=result["selection"],result["report"]["selection_id"]
            self.assertEqual(result["report"]["dataset"],"kiwoom_mock")
            self.assertEqual(len(result["report"]["rows"]),15)
            self.assertIsNone(result["reference"])
        self.assertEqual(self.http.call_count,2)
        self.vault.read.assert_called_once()

    def test_stop_during_read_guards_keys_and_keeps_nothing(self):
        gate, go = Event(), Event()
        def pending(client,**args):
            gate.set()
            go.wait(5)
            return dict(rows=self.rows,cancelled=True)
        with patch.object(kiwoom,"collect",pending):
            self.h.command(self.args)
            try:
                self.assertTrue(gate.wait(2))
                self.assertTrue(self.feed.backfill)
                with self.assertRaisesRegex(ValueError,"시세 작업"):
                    self.feed.command(dict(open_orders=[],positions={}),dict(action="delete",revision=0))
                self.h.command(dict(action="cancel",revision=self.h.revision))
            finally:
                go.set()
                self.h.thread.join(5)
        self.vault.delete.assert_not_called()
        self.assertFalse(self.feed.backfill or self.h.store.list())
        self.http.assert_not_called()

    def test_authentication_failure_cannot_persist_or_leak(self):
        self.vault.read.side_effect=OSError("private details")
        state=self.dispatch(self.args)
        self.assertTrue(state["error"])
        self.assertNotIn("private",json.dumps(state))
        self.assertFalse(state["datasets"])
        self.http.assert_not_called()

    def test_empty_window_is_not_saved_and_no_automatic_retry(self):
        with patch.object(kiwoom,"collect",return_value=dict(rows=[],complete=False,pages=1)) as collect:
            state=self.dispatch(self.args)
            self.assertFalse(state["last"]["summary"] or state["datasets"])
            self.assertEqual(collect.call_count,1)

    def test_too_few_complete_days_never_make_a_token(self):
        info=self.h.store.save(self.rows[1:],source="csv")
        state=self.dispatch(dict(action="prepare",revision=0,dataset_id=info["id"],start=info["start"],
                                 end=info["end"],symbols=info["symbols"]))
        self.assertEqual(state["quality"]["usable_days"],3)
        self.assertFalse(state["quality"]["token"] or state["selection"])
        self.assertEqual(state["quality"]["missing_minutes"],1)
        with self.assertRaises(ValueError):
            self.h.freeze("")
        self.vault.read.assert_not_called()

    def test_trial_limits_and_history_watermarks_follow_individual_symbols(self):
        with closing(Registry(self.owner)) as r:
            m=dict(symbols=["005930","000660"],dates=sorted({row["date"] for row in self.rows}))
            r.records["demo"]=dict(config=self.cfg,plan=dict(market=dict(m,id="b"*32,source="csv",day_digests=[])),label="demo")
            for i in range(5):
                self.assertFalse(r._admission(self.cfg,m))
                r._apply(dict(id=str(i),kind="start",phase="walk",registration_id="demo"))
            self.assertIn("횟수",r._admission(self.cfg,dict(m,symbols=["005930"])))
            r._apply(dict(id="end",kind="start",phase="final",registration_id="demo"))
            self.assertIn("최종",r._admission(self.cfg,dict(m,symbols=["000660","035420"])))
            self.assertFalse(r._admission(self.cfg,dict(m,symbols=["035420"])))
            self.assertFalse(r._admission(self.cfg))
