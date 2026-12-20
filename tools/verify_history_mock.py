"""Opt-in, bounded Kiwoom mock read. Never open the default laboratory for writing."""
import argparse
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from argos_app import default_database
from app.argos_feed import Feed, KST
from app.argos_history import History
from app.argos_history_store import Store, parse_csv
from app.argos_keys import CredentialStore
from app.argos_scope import open_scope, policy
from app.argos_studio import Studio
from tools.run_intraday import _exclusive
from tools.verify_intraday import existing_profile


def check(v):
    if not v:
        raise ValueError


def verify():
    stage = "프로필 확인"
    try:
        with _exclusive(), TemporaryDirectory(prefix="argos-history-") as tmp:
            user, ledger = existing_profile(default_database())
            binding = policy.fingerprint("feed.v1",user.context("feed").namespace("history"),ledger)
            vault = CredentialStore(binding,False)
            check(vault.exists())
            stage = "임시 저장소 준비"
            scope = open_scope(Path(tmp) / "paper.sqlite3")
            end = datetime.now(KST).date() - timedelta(days=1)
            while end.weekday() >= 5:
                end -= timedelta(days=1)
            start = end - timedelta(days=6 if end.weekday()<4 else 4)
            with closing(Feed(scope,"trial",vault=vault)) as feed, closing(Studio(scope,"trial")) as studio, \
                    closing(History(studio,feed)) as history:
                stage = "모의 분봉 조회"
                history.command(dict(action="kiwoom",revision=0,symbols=["005930"],interval="1m",
                                     start=start.isoformat(),end=end.isoformat(),confirmed=True,max_pages=3))
                history.thread.join(60)
                result = history.state()
                if result["error"]:
                    print(result["error"])
                check(not result["busy"] and not result["error"] and not result["order_enabled"])
                meta = result["last"]["collection"]
                print("005930 1m",start,end,"pages",meta["pages"],"complete",meta["complete"],
                      "outside",meta["outside_dates"],"session excluded",meta["outside_session"],
                      "duplicates",meta["duplicates"],"unfinished",meta["unfinished"])
                info = result["last"]["summary"]
                check(info and 1<=meta["pages"]<=3 and info["symbols"]==["005930"] and info["count"]>0)
                print("stored",info["count"],"days",info["days"],info["start"],info["end"],
                      "missing slots",meta["boundaries"][0]["missing_slots"])
                stage = "공통 거래일 확인"
                history.command(dict(action="prepare",revision=result["revision"],dataset_id=info["id"],
                                     symbols=["005930"],start=info["start"],end=info["end"]))
                history.thread.join(30)
                result=history.state()
                check(not result["busy"] and not result["error"])
                print("usable",result["quality"]["usable_days"],"order_enabled",result["order_enabled"])
            stage = "재개봉 및 중복 검사"
            with closing(Studio(scope,"trial")) as owner:
                store = Store(owner)
                rows = store.read(info["id"])["rows"]
                check(len(rows)==info["count"] and parse_csv(store.export(info["id"]))==rows)
                check(store.save(rows,source="kiwoom_mock",parent=info["id"])["unchanged"])
                check(len(store.list())==1)
        print("reopened CSV dedup OK, temporary workspace removed")
        return 0
    except Exception:
        print("검증 중단 ·",stage)
        return 1


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kiwoom-mock",action="store_true",required=True)
    parser.parse_args()
    raise SystemExit(verify())
