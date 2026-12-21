"""H through K using a fake paginated feed. No network, login, account or orders."""
from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch

from app.argos_feed import Feed
from app.argos_forward import DEFAULT, experiment, plan
from app.argos_history import History, book_for, cal, kiwoom, regular, liquidity
from app.argos_registry import verify_result
from app.argos_scope import open_scope
from app.argos_studio import Studio
from tools.verify_forward import verify


class HistoryRegular(unittest.TestCase):
    def setUp(self):
        self.scope = open_scope(":memory:")
        self.studio = self.enterContext(closing(Studio(self.scope,"trial")))
        self.feed = self.enterContext(closing(Feed(self.scope,"trial",vault=MagicMock())))
        self.feed.client = kiwoom.kiwoom.KiwoomMock("fixture-key","fixture-secret")
        self.h = self.enterContext(closing(History(self.studio,self.feed)))
        self.transport = self.enterContext(patch.object(kiwoom.kiwoom,"HTTPSConnection",side_effect=AssertionError))
        page = self.enterContext(patch.object(kiwoom,"_page"))
        bars = []
        for r in regular.demo_rows(5):
            if r["symbol"] != "980001" or r["time"] >= "15:20":
                continue
            stamp = r["date"].replace("-","")
            bars.append(dict(cntr_tm=stamp+r["time"].replace(":","")+"00",
                             open_pric=str(r["open"]), high_pric=str(r["high"]), low_pric=str(r["low"]),
                             cur_prc=str(r["close"]), trde_qty="250"))
            if r["time"]=="15:19":
                close = str(r["close"]+140)
                bars.append(dict(cntr_tm=stamp+"153000", open_pric=close, high_pric=close, low_pric=close,
                                 cur_prc=close, trde_qty="14000"))
        bars.reverse()
        page.side_effect = [(bars[:140],"mock"),(bars[:3*381],"next"),(bars[3*381:],"")]
        self.fields = dict(symbols=["005930"],start="2022-01-03",end="2022-01-07")
        half = self.send("bulk",**self.fields,interval="1m",confirmed=True,max_pages=1)
        self.assertFalse(half["datasets"])
        done = self.send("bulk",job_id=half["jobs"][0]["id"],confirmed=True,max_pages=2)
        self.assertEqual(done["jobs"][0]["duplicates"],140)
        self.assertEqual(done["jobs"][0]["closing_marks"],5)
        self.assertEqual(done["datasets"][0]["count"],1905)
        self.fields["dataset_id"] = done["datasets"][0]["id"]
        self.options = dict(interval_minutes=5,liquidity=liquidity.settings(),
                            calendar_csv=cal.HEADER+"\n2022-01-05,005930,halt,,,2022-01-04T12:00,FIXTURE")
        self.cfg = dict(DEFAULT,days=4,train_days=1,validation_days=1,test_days=1,holdout_days=1,gap_days=0,
                        epochs=1,impact_bps=3)

    def send(self,action,**options):
        self.h.command(dict(action=action,revision=self.h.revision,**options))
        self.h.thread.join(10)
        state = self.h.state()
        self.assertFalse(state["busy"] or state["error"] or state["order_enabled"],state["error"])
        self.transport.assert_not_called()
        return state

    def test_history_auction_walk_final_and_independent_recalculation(self):
        from app.argos_benchmark import compare

        st = self.send("prepare",**self.fields, regular=self.options)
        m = self.h.freeze(st["quality"]["token"])
        self.assertEqual(st["quality"]["auction_dates"],m["dates"])
        self.assertEqual(st["quality"]["decisions"],73*4)
        self.assertNotIn("2022-01-05",m["dates"])
        reg = dict(kind="register",id="a"*32,label="통합",registered_at="2026-12-20T09:00:00+09:00",
                   config=self.cfg,plan=plan(self.cfg,m))
        prefix = self.h.selected_rows(reg,False)
        self.assertEqual(len(prefix),381*3)
        full = self.h.selected_rows(reg,True)
        with self.assertRaises(ValueError):
            book_for(reg["plan"]["schedule"],m,full,False)
        for phase in ("walk","final"):
            payload = dict(phase=phase,run_id=("b" if phase=="walk" else "c")*32,
                           registration=reg,rows=prefix if phase=="walk" else full)
            if phase=="final":
                payload.update(selection=result["selection"], selection_id=result["report"]["selection_id"])
            result = experiment(payload, lambda *_:None)
            verify_result(result,reg,phase,payload["run_id"],payload.get("selection_id"))
            self.assertTrue(all(a["diagnostics"]["valuation_only"]==2 for a in result["evidence"][0]["accounts"]))
            self.assertEqual(len(result["report"]["rows"]),15)
            with self.subTest(phase=phase):
                table = compare(result["report"],reg)
                self.assertEqual(table["source"],"kiwoom_mock")
                self.assertEqual(table["data_id"],self.fields["dataset_id"])
                self.assertEqual(table["symbols"],["005930"])
                # A scheduled halt is not a missing session. Neither it nor training
                # dates belong to either result, and the walk never opens Friday.
                day = "2022-01-06" if phase == "walk" else "2022-01-07"
                self.assertEqual((table["start"],table["end"],table["days"]),(day,day,1))
                self.assertEqual(table["skipped_days"],0)
                self.assertCountEqual([row["strategy"] for row in table["rows"]],
                                      ["cash","hold","rule","trade_q","scaled","risk_q"])
                by_name = {row["strategy"]:row for row in table["rows"]}
                cash = by_name["cash"]
                for key in ("return_pct","max_drawdown_pct","costs","fills"):
                    self.assertEqual(cash[key],0)
                for name in reg["plan"]["strategies"]:
                    group = [r for r in result["report"]["rows"] if r["strategy"]==name]
                    row = by_name[name]
                    self.assertEqual(row["seeds"],len(group))
                    self.assertEqual(row["idle_seeds"],sum(r["fills"]==0 for r in group))
                    self.assertAlmostEqual(row["excess_hold_pp"],
                                           row["return_pct"]-by_name["hold"]["return_pct"])
        with TemporaryDirectory() as tmp:
            data, report = Path(tmp)/"source.csv", Path(tmp)/"report.json"
            data.write_bytes(self.h.export(m["id"]).encode("utf8"))
            report.write_text(json.dumps(result),encoding="utf8")
            self.assertEqual(verify(report,data),result["report"])
            result["report"]["rows"][0]["filled_qty"] += 1
            report.write_text(json.dumps(result),encoding="utf8")
            with self.assertRaises(ValueError):
                verify(report,data)

    def test_benchmark_warns_about_missing_session_without_counting_it_as_a_halt(self):
        from app.argos_benchmark import compare

        # The same fixture without Wednesday's bars or any declared halt.
        lines = self.h.export(self.fields["dataset_id"]).splitlines()
        text = "\n".join(line for line in lines if ",2022-01-05," not in line)
        data = self.send("csv",csv=text,basis="raw",replace=False)["last"]["summary"]
        fields = dict(self.fields,dataset_id=data["id"])
        st = self.send("prepare",**fields,regular=dict(self.options,calendar_csv=""))
        self.assertEqual(st["quality"]["missing_dates"],["2022-01-05"])
        market = self.h.freeze(st["quality"]["token"])
        reg = dict(config=self.cfg,plan=plan(self.cfg,market))
        payload = dict(phase="walk",run_id="d"*32,registration=reg,rows=self.h.selected_rows(reg,False))
        result = experiment(payload,lambda *_:None)
        table = compare(result["report"],reg)
        self.assertEqual((table["source"],table["data_id"]),("csv",data["id"]))
        self.assertEqual((table["start"],table["end"]),("2022-01-06","2022-01-06"))
        self.assertEqual(table["skipped_days"],1)
        self.assertRegex(" ".join(table["warnings"]),r"누락|결측|불완전")

    def test_registration_binds_cadence_calendar_and_costs(self):
        st = self.send("prepare", **self.fields, regular=self.options)
        token = st["quality"]["token"]
        m = self.h.freeze(token)
        reg = dict(plan=plan(self.cfg,m))
        rows = self.h.selected_rows(reg,False)
        for change in ("calendar","liquidity","interval_minutes"):
            other = deepcopy(m)
            if change=="calendar":
                other["calendar"]["events"][0]["source"]="changed"
            elif change=="liquidity":
                other["liquidity"]["max_slice"]=1
            else:
                other["interval_minutes"]=15
            with self.assertRaises(ValueError):
                book_for(reg["plan"]["schedule"],other,rows,False)
        blocked=self.send("prepare",**self.fields,regular=dict(self.options,
                          calendar_csv=self.options["calendar_csv"].replace("halt","split")))
        self.assertTrue(blocked["quality"]["blocked"])
        self.assertFalse(blocked["selection"])
        with self.assertRaises(ValueError):
            self.h.freeze(token)
        for override in (None,dict(self.options,interval_minutes=True),dict(self.options,calendar_csv=7),
                         dict(self.options,liquidity={"max_slice":True})):
            with self.assertRaises(ValueError):
                self.send("prepare",**self.fields,regular=override)
