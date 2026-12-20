"""Stress-test the H page budget, restart and row limit in a disposable database.

Run from the repository root with python -m tools.verify_history_capacity.
All pages are generated here. The transport is hard-disabled during this test.
"""
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic
from unittest.mock import patch

from app import argos_history_kiwoom as api
from app.argos_history_bulk import Bulk
from app.argos_history_store import Store
from app.argos_scope import open_scope
from app.argos_studio import Studio


CODES = ["980001","980002","980003"]
END = date(2025,12,31)


def prior(day):
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return day


START = END
for _ in range(854):
    START = prior(START-timedelta(days=1))


def minute(day, offset):
    stamp = day.strftime("%Y%m%d")+f"{9+offset//60:02d}{offset%60:02d}00"
    price = str(10000+day.toordinal()%1000+offset)
    return dict(cntr_tm=stamp, open_pric=price, high_pric=price, low_pric=price, cur_prc=price,
                trde_qty=str(1+offset*17))


def page(_, code, end, size, cursor, cancel):
    assert size == 1 and not cancel.is_set()
    day = prior(date.fromisoformat(cursor or end))
    # 855 weekdays x 3 symbols x 390 minutes less 350 minutes = one million.
    first = 350 if day == START and code == CODES[-1] else 0
    return [minute(day,i) for i in range(389,first-1,-1)], (day-timedelta(days=1)).isoformat()


def run():
    t0 = monotonic()
    with (TemporaryDirectory(prefix="argos-capacity-") as tmp,
          patch.object(api.kiwoom,"HTTPSConnection", side_effect=AssertionError) as transport,
          patch.object(api,"_page",new=page)):
        scope = open_scope(Path(tmp)/"isolated.sqlite3")
        mock = api.kiwoom.KiwoomMock("fixture-key","fixture-secret")
        args = dict(symbols=CODES, start=START.isoformat(), end=END.isoformat(), interval="1m")
        job = None
        for attempt in range(3):
            with closing(Studio(scope,"b"*32)) as studio:
                store = Store(studio)
                bulk = Bulk(store)
                assert not store.list() and (not job or bulk.list()==[job])
                result = bulk.run(mock, confirmed=True, max_pages=1000, cancel=Event(),
                                  progress=lambda *_:None, **args)
                job = result["job"]
                print(attempt+1,job["status"],job["pages"],job["rows"],flush=True)
                if attempt < 2:
                    assert job["status"] == "paused" and not result["summary"] and not store.list()
                    args = dict(job_id=job["id"])
                    continue
                info = result["summary"]
                assert job["status"]=="complete" and info["count"]==job["rows"]==1000000
                assert job["missing"]==350 and job["duplicates"]==0 and len(store.list())==1
                extra = api._bar(minute(START,0),CODES[-1],"1m")[1]
                try:
                    store.save([extra],source="kiwoom_mock",basis="raw",parent=info["id"])
                except ValueError as exc:
                    assert "100만" in str(exc)
                else:
                    raise AssertionError("exceeded the snapshot limit")
                assert store.list()==[info]
        transport.assert_not_called()
        print("PASS two restarts, three symbols, 1,000,000 rows, +1 blocked, elapsed seconds",round(monotonic()-t0,2))


if __name__=="__main__":
    run()
