"""Print verified v2 tick aggregates without opening the app or a broker connection."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
import sys
import zlib

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.argos_feed_archive import Archive
from app.argos_modules import load
from app.argos_scope import open_scope, policy


def derive(db, run_id, interval, *, owner="local", account="default"):
    if not re.fullmatch("[a-f0-9]{32}", run_id):
        raise ValueError("시세 수집 기록 ID를 확인하세요.")
    scope = open_scope(db, owner=owner, account=account, readonly=True)
    with closing(sqlite3.connect(scope.db.as_uri() + "?mode=ro", uri=True, timeout=.5)) as ledger:
        if ledger.execute("PRAGMA application_id").fetchone()[0] != load("trading.portfolio").APPLICATION_ID:
            raise ValueError("모의 원장을 확인하세요.")
        (ledger_id,), = ledger.execute("SELECT account_id FROM account WHERE id=1")
    # The account namespace predates the v2 recording format and must remain the same.
    binding = policy.fingerprint("feed.v1", scope.context("feed").namespace("history"), ledger_id)
    with closing(Archive(scope.db, binding, readonly=True)) as archive:
        bars = archive.derive(run_id, interval)
    return dict(run_id=run_id, interval=interval, bars=bars)


def main():
    parser = argparse.ArgumentParser(description="시세 원본을 재생 검증하고 최신 정정을 반영한 분석용 봉을 출력합니다.")
    parser.add_argument("--db", required=True, help="앱의 기존 모의 원장 기준 경로")
    parser.add_argument("--owner", default="local", help="앱을 실행한 사용자 별칭")
    parser.add_argument("--account", default="default", help="앱을 실행한 계좌 별칭")
    parser.add_argument("--run-id", required=True, help="feed.v2 시세 수집 기록 ID")
    parser.add_argument("--interval", required=True, choices=("1m", "5m", "15m", "1d"))
    args = parser.parse_args()
    try:
        data = derive(**vars(args))
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, OverflowError, zlib.error):
        parser.exit(1, "시세 원본을 검증할 수 없습니다. 원장 경로와 별칭, feed.v2 기록 ID를 확인하세요.\n")
    print(json.dumps(data, allow_nan=False, separators=(",", ":")))


if __name__ == "__main__":
    main()
