"""Only mocked HTTPS responses. Never open a socket, local profile or credential store."""
from datetime import datetime, timedelta
import json
import ssl
from threading import Event
import unittest
from unittest.mock import MagicMock, patch

from app import argos_history_kiwoom as adapter


kiwoom = adapter.kiwoom
DAY, SYMBOL, OTHER = "2026-12-18", "005930", "000660"
NOW = datetime.fromisoformat(DAY+"T16:00:00+09:00")
KEY, SECRET, TOKEN = "fixture-appkey", "fixture-only-secret", "fixture-only-token"
AUTH = dict(return_code=0, token_type="bearer", expires_dt="20261225203000", token=TOKEN)


def bar(start="0900", day=DAY, **changes):
    row = dict(cntr_tm=day.replace("-", "")+start+"00", open_pric="+92300",
               high_pric="92400", low_pric="-91900", cur_prc="-92000", trde_qty="42")
    row.update(changes)
    return row


def session(size):
    opening = NOW.replace(hour=9)
    return [bar((opening+timedelta(minutes=n)).strftime("%H%M")) for n in reversed(range(0,390,size))]


def chart(rows, symbol=SYMBOL):
    return dict(return_code="0", stk_cd=symbol, stk_min_pole_chart_qry=rows)


def response(body, status=200, *, key="", more=None, tr="ka10080"):
    reply = MagicMock()
    reply.__enter__.return_value = reply
    reply.status = status
    headers = {"api-id":tr}
    if more is not None or key:
        headers.update({"cont-yn":more or "Y", "next-key":key})
    reply.getheader.side_effect = headers.get
    reply.read.return_value = body if type(body) is bytes else json.dumps(body).encode("ascii")
    return reply


class KiwoomHistoryTests(unittest.TestCase):
    def setUp(self):
        self.stop = Event()
        self.clock = self.enterContext(patch.object(kiwoom, "_now", return_value=NOW))
        self.http = self.enterContext(patch.object(kiwoom, "HTTPSConnection"))
        self.sleep = self.enterContext(patch.object(kiwoom.time, "sleep"))
        self.enterContext(patch.object(kiwoom, "_socket", side_effect=AssertionError))
        self.client = kiwoom.KiwoomMock(KEY, SECRET)
        self.progress = MagicMock()
        self.config = dict(symbols=[SYMBOL], start=DAY, end=DAY, interval="5m", max_pages=3)

    def collect(self, *responses, **options):
        self.http.return_value.getresponse.side_effect = [response(AUTH), *responses]
        return adapter.collect(self.client, **dict(self.config, cancel=self.stop, progress=self.progress, **options))

    def test_invalid_inputs_never_authenticate(self):
        for edit in (dict(symbols=[]), dict(symbols=SYMBOL), dict(symbols=[SYMBOL,SYMBOL]),
                     dict(symbols=[str(i).zfill(6) for i in range(21)]), dict(symbols=[SYMBOL+"_NX"]),
                     dict(symbols=[SYMBOL+"_AL"]), dict(symbols=["００５９３０"]), dict(symbols=[5930]),
                     dict(start="20261218"), dict(start="2026-02-29"), dict(end="2026-12-19"),
                     dict(end="2026-12-17"), dict(interval="3m"), dict(interval=[]), dict(max_pages=0),
                     dict(max_pages=True), dict(max_pages=1001)):
            with self.subTest(edit=edit), self.assertRaises(ValueError):
                self.collect(**edit)
        self.http.assert_not_called()

    def test_fixed_endpoints_raw_bars_shared_session_and_cursor_reset(self):
        rows = session(5)
        other = [bar("1530"), *rows, bar("0855"), bar("1525", "2026-12-17")]
        data = self.collect(response(chart(rows[:30]), key="page-2"),
                            response(chart(rows[29:]), more="N"),
                            response(chart(other, "A"+OTHER)), symbols=[SYMBOL,OTHER])
        calls = self.http.return_value.request.call_args_list
        self.assertEqual([(c.args[0],c.args[1]) for c in calls],
                         [("POST","/oauth2/token")]+[("POST","/api/dostk/chart")]*3)
        for call in self.http.call_args_list:
            self.assertEqual(call.args, ("mockapi.kiwoom.com",))
            self.assertEqual(call.kwargs["timeout"], 8)
            self.assertTrue(call.kwargs["context"].check_hostname)
            self.assertEqual(call.kwargs["context"].verify_mode, ssl.CERT_REQUIRED)
        self.assertEqual(self.sleep.call_count, 2)
        for call, code, key in zip(calls[1:], (SYMBOL,SYMBOL,OTHER), ("","page-2","")):
            self.assertEqual(json.loads(call.args[2]), dict(stk_cd=code, tic_scope="5",
                                                           upd_stkpc_tp="0", base_dt="20261218"))
            self.assertEqual(call.args[3], {"Content-Type":"application/json;charset=UTF-8",
                                           "api-id":"ka10080","authorization":"Bearer "+TOKEN,
                                           "cont-yn":"Y" if key else "N","next-key":key})
        self.assertTrue(data["complete"])
        self.assertEqual((data["pages"],data["duplicates"],data["outside_session"],data["outside_dates"]),
                         (3,1,2,1))
        self.assertEqual([r["missing_slots"] for r in data["boundaries"]], [0,0])
        self.assertEqual(len(data["rows"]), 156)
        self.assertEqual(data["rows"][0], dict(symbol=OTHER, date=DAY, time="09:00", interval="5m",
                                               open=92300, high=92400, low=91900, close=92000, volume=42))
        self.assertEqual(data["rows"][-1]["time"], "15:25")
        for value in (KEY, SECRET, TOKEN, "page-2"):
            self.assertNotIn(value, str(data)+str(self.progress.call_args_list))

    def test_cutoff_uses_kst_and_does_not_advance_between_symbols(self):
        self.clock.return_value = datetime.fromisoformat(DAY+"T00:03:00+00:00")
        self.progress.side_effect = lambda *_: setattr(self.clock, "return_value", NOW)
        rows = [bar("0903"), bar("0902"), bar("0901"), bar(), bar("0859")]
        data = self.collect(response(chart(rows)), response(chart(rows, OTHER)),
                            interval="1m", symbols=[SYMBOL,OTHER])
        self.assertFalse(data["complete"])
        self.assertEqual(data["unfinished"], 2)
        self.assertEqual(data["outside_session"], 2)
        self.assertEqual(data["skipped"], 4)
        self.assertEqual([r["time"] for r in data["rows"]], ["09:00"]*2+["09:01"]*2+["09:02"]*2)
        self.assertEqual(json.loads(self.http.return_value.request.call_args.args[2])["tic_scope"], "1")

    def test_weekend_excluded_and_first_boundary_stops_continuation(self):
        self.clock.return_value = NOW+timedelta(days=3)
        rows = [bar("0900","2026-12-19"), *session(1)]
        data = self.collect(response(chart(rows), key="earlier"), interval="1m", end="2026-12-20")
        self.assertTrue(data["complete"])
        self.assertEqual((data["pages"],data["outside_session"],len(data["rows"])), (1,1,390))
        self.assertEqual(self.http.call_count, 2)

    def test_missing_internal_bar_and_exhausted_empty_result(self):
        rows = session(5)
        del rows[35]
        data = self.collect(response(chart(rows)), response(chart([], "")), symbols=[SYMBOL,OTHER])
        self.assertFalse(data["complete"])
        self.assertTrue(data["reason"])
        self.assertEqual([b["missing_slots"] for b in data["boundaries"]], [1,78])
        self.assertEqual(data["boundaries"][0]["last"], DAY+" 15:25")
        self.assertIsNone(data["boundaries"][1]["first"])

    def test_page_budget_applies_to_all_symbols(self):
        data = self.collect(response(chart([bar("1525")]), key="next"), max_pages=1, symbols=[SYMBOL,OTHER])
        self.assertFalse(data["complete"])
        self.assertIn("페이지",data["reason"])
        self.assertEqual([b["pages"] for b in data["boundaries"]], [1,0])
        self.assertEqual(self.http.call_count, 2)

    def test_no_call_after_cancellation(self):
        self.stop.set()
        self.assertTrue(self.collect()["cancelled"])
        self.http.assert_not_called()
        self.stop.clear()
        self.progress.side_effect = lambda *_: self.stop.set()
        data = self.collect(response(chart([bar("1525")]), key="next"))
        self.assertTrue(data["cancelled"])
        self.assertFalse(data["complete"])
        self.assertEqual((self.http.call_count,data["pages"]), (2,1))

    def test_stop_during_pacing_prevents_chart_after_auth(self):
        def pace(name):
            if name == "chart":
                self.stop.set()
        with patch.object(self.client, "_pace", side_effect=pace):
            result = self.collect()
        self.assertTrue(result["cancelled"])
        self.assertEqual((result["pages"],result["rows"]), (0,[]))
        self.assertEqual(self.http.call_count, 1)
        self.assertEqual(self.http.return_value.request.call_args.args[1], "/oauth2/token")
        self.assertFalse(self.client._rest.locked())

    def test_occupied_rest_lock_times_out_without_request(self):
        self.client._rest.acquire()
        try:
            with patch.object(adapter.time, "monotonic", side_effect=[0, 0, 9]), self.assertRaises(
                    adapter.KiwoomError) as caught:
                self.collect()
            self.assertEqual(caught.exception.code, "timeout")
            self.assertTrue(self.client._rest.locked())
            self.http.assert_not_called()
        finally:
            self.client._rest.release()

    def test_rate_timeout_tls_auth_and_redirect_are_sanitised_without_retry(self):
        for reply, expected in ((response({},429),"rate"), (response(dict(return_code=1701)),"rate"),
                                (TimeoutError(TOKEN),"timeout"), (ssl.SSLError(SECRET),"tls"),
                                (response({},302),"network"), (OSError(KEY),"network"),
                                (response(dict(return_msg=TOKEN,return_code=8031),403),"auth")):
            self.client = kiwoom.KiwoomMock(KEY, SECRET)
            before = self.http.call_count
            with self.subTest(error=expected), self.assertRaises(adapter.KiwoomError) as caught:
                self.collect(reply)
            self.assertEqual(caught.exception.code, expected)
            self.assertFalse(self.client._rest.locked())
            self.assertEqual(self.http.call_count-before, 2)
            for value in (KEY, SECRET, TOKEN):
                self.assertNotIn(value, str(caught.exception))
        self.assertIsNone(self.client._token)

    def test_invalid_or_repeated_continuation_and_stale_page(self):
        page = chart([bar("1510")])
        for chain in ((response(page,more="Y"),), (response(page,more="N",key="bad"),),
                      (response(page,key="x"*51),), (response(page,key="line\r\nnext"),),
                      (response(page,key="next"),response(chart([bar("1505")]),key="next")),
                      (response(page,key="next"),response(page,key="other")),
                      (response(page,key="next"),response(chart([bar("1515")])))):
            self.client = kiwoom.KiwoomMock(KEY, SECRET)
            with self.assertRaises(adapter.KiwoomError) as caught:
                self.collect(*chain)
            self.assertEqual(caught.exception.code, "response")

    def test_bad_instrument_ohlcv_tr_or_duplicate_fields_rejected(self):
        valid = chart([bar()])
        malformed = [response(valid,tr="kt10000"), response(valid,tr=None),
                     response(chart([bar()], OTHER)), response(chart([],OTHER)),
                     response(b'{"return_code":0,"return_code":0,"stk_min_pole_chart_qry":[]}'),
                     response(chart([bar("0910"),bar("0910",cur_prc=92100)])),
                     response(chart([bar("0900"),bar("0910")])),
                     response(b"x"*(kiwoom._MAX_BYTES+1))]
        for edit in (dict(cntr_tm="20261218090100"), dict(cntr_tm="20261218090001"),
                     dict(cntr_tm="20261318090000"), dict(stk_cd=OTHER), dict(open_pric=0),
                     dict(cur_prc=True),dict(high_pric=92000),dict(low_pric=92100),
                     dict(trde_qty=-1),dict(trde_qty=2**53)):
            malformed.append(response(chart([bar(**edit)])))
        for item in malformed:
            self.client = kiwoom.KiwoomMock(KEY, SECRET)
            with self.assertRaises(adapter.KiwoomError) as caught:
                self.collect(item)
            self.assertEqual(caught.exception.code, "response")

    def test_row_limit_never_returns_truncated_success(self):
        with patch.object(adapter, "MAX_ROWS", 1), self.assertRaises(ValueError):
            self.collect(response(chart([bar("0905"),bar()])))
