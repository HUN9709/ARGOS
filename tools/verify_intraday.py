"""Read-only replay of one feed.v2 and observation.v1 pair. No broker or credentials."""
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

from app.argos_feed_archive import Archive, pack
from app.argos_modules import load
from app.argos_observe_store import Journal
from app.argos_scope import open_scope, policy


_BAD = "시세 원본, 마감 순번과 관찰 기록을 대조할 수 없습니다."
_FIXED = ("run_id", "source", "started", "complete", "last_seq", "segments", "quality", "gaps")


def _evidence(feed, assessment, evaluation):
    """One adjacent frozen pair per qualifying symbol. Never expose raw ticks or balances."""
    previous, pairs = {}, {}
    rows = {(r["symbol"], r["occurred"]): r for r in evaluation["rows"]}
    for d in feed["decisions"]:
        symbol = d["symbol"]
        if symbol in pairs or symbol not in assessment["symbols"] or not d["eligible"]:
            continue
        bar = {k: d[k] for k in ("start", "occurred", "deadline", "cutoff_seq", "eligible")}
        bar.update({k: d["bar"][k] for k in ("collected", "available", "version", "open", "high",
                                            "low", "close", "volume")})
        prior = previous.get(symbol)
        if prior and prior["occurred"] == d["start"]:
            current = rows[symbol, d["occurred"]]
            pairs[symbol] = dict(bars=[prior, bar], decision={k: current[k] for k in (
                "decision_id", "completed_at", "candidate", "action", "approved", "reason", "valid")})
        previous[symbol] = bar
    return pairs


def _summarize(feed, entry):
    strategy = load("investment.observation")
    saved, context = entry["report"], entry["context"]
    if (feed.get("format") != "feed.v2" or feed["source"] not in ("stream", "normal", "gap")
            or feed["verified"] is not True
            or any(pack(feed[k]) != pack(saved[k]) for k in _FIXED)
            or saved["missed"] != feed["stats"]["missing"]
            or saved["observed_before_stop"] is not context["before_stop"]):
        raise ValueError(_BAD)
    inputs = dict(feed)
    if context["rehearsal"]:
        inputs["rehearsal"] = True
    if context["completed"] is not None:
        inputs["completed_at"] = context["completed"]
    evaluation = strategy.evaluate(inputs, saved["evaluation"]["account"])
    checks = strategy.assess(feed)
    if (pack(evaluation) != pack(saved["evaluation"])
            or any(pack(checks[k]) != pack(saved["assessment"][k])
                   for k in ("pairs", "symbols", "by_symbol", "ready"))):
        raise ValueError(_BAD)

    rehearsal = saved["rehearsal"]
    if (rehearsal is not None) != context["rehearsal"]:
        raise ValueError(_BAD)
    reports = [saved, saved["assessment"], evaluation]
    if rehearsal is not None:
        reports.append(rehearsal)
    counts = [r["external_requests"] for r in reports]
    if any(type(n) is not int or n < 0 for n in counts):
        raise ValueError(_BAD)
    # Nested counters cover the same run. Never add overlapping records together.
    external_requests = max(counts)
    no_send = not external_requests and saved["order_enabled"] is False
    live = (context["external"] is True and checks["live"] and saved["assessment"]["live"] is True
            and not context["rehearsal"])
    app_verified = saved["verified"] is True
    before_stop = context["before_stop"] is True
    # A pair seen before stop does not establish that its decision finished in time.
    valid_before_stop = context.get("valid_before_stop") is True
    restarted = bool(live and app_verified and before_stop and saved["assessment"]["passed"] is True)
    phase523 = restarted and checks["passed"] and no_send
    measured = any(row["valid"] and row["latency_ms"] is not None for row in evaluation["rows"])
    phase53 = phase523 and valid_before_stop and measured and saved["observation_passed"] is True
    remaining = []
    if not live:
        remaining.append("키움 모의 장중 실수신 미확인")
    if not feed["complete"]:
        remaining.append("수집 미완료 · 저장된 순번까지만 대조")
    if not checks["ready"] or not before_stop:
        remaining.append("중지 전 연속 두 구간의 기한 내 확정 미확인")
    if not restarted:
        remaining.append("앱 재시작 후 장중 기록 검증 미확인")
    if not measured or not live:
        remaining.append("실시간 유효 판단과 수신부터 완료까지의 지연 미확인")
    if live and not valid_before_stop:
        remaining.append("수집 중지 전 유효 판단 완료 미확인")
    if not no_send:
        remaining.append("외부 주문 잠금과 미전송 조건 미충족")
    if saved["observation_passed"] is not True:
        remaining.append("앱의 장중 무주문 판단 통과 미확인")
    remaining.append("작업 격리와 실제 증권사 모의 주문은 별도 시험")
    decisions = feed["decisions"]
    return dict(run_id=feed["run_id"], source=feed["source"], live=live,
                complete=feed["complete"], verified=True, app_verified=app_verified,
                restart_verified=restarted, observed_before_stop=before_stop, valid_before_stop=valid_before_stop,
                phase523_passed=phase523, phase53_passed=phase53,
                versions=dict(feed=feed["format"], observation=evaluation["version"],
                              strategy=evaluation["strategy"], model=evaluation["model"]),
                started=feed["started"], last_saved_at=feed["last_saved_at"],
                trading_days=sorted({d["day"] for d in decisions}),
                window_start=decisions[0]["start"] if decisions else None,
                window_end=decisions[-1]["deadline"] if decisions else None,
                time_note="한국 시각(+09:00) · 키움 0B 체결 시각은 초 단위이며 PC 시계 오차 포함 가능",
                last_seq=feed["last_seq"], segments=feed["segments"], wait_ms=feed["wait_ms"],
                plan=feed["plan"], quality=feed["quality"], stats=feed["stats"],
                gaps=feed["gaps"], interruptions=len(feed["interruptions"]),
                pairs=checks["pairs"], pairs_by_symbol=checks["by_symbol"],
                evidence=_evidence(feed, checks, evaluation), decision_differences=0,
                **{k: evaluation[k] for k in ("scheduled", "valid", "valid_rate", "approved",
                                              "deferred", "reasons", "unobserved", "latency")},
                external_requests=external_requests, no_send=no_send,
                local_requests=rehearsal["local_requests"] if rehearsal else 0,
                remaining=remaining)


def existing_profile(db, *, owner="local", account="default"):
    """Resolve an existing scope and its internal ledger binding without opening a writable session."""
    scope = open_scope(db, owner=owner, account=account, readonly=True)
    with closing(sqlite3.connect(scope.db.as_uri() + "?mode=ro", uri=True, timeout=.5)) as ledger:
        if ledger.execute("PRAGMA application_id").fetchone()[0] != load("trading.portfolio").APPLICATION_ID:
            raise ValueError(_BAD)
        (ledger_id,), = ledger.execute("SELECT account_id FROM account WHERE id=1")
    return scope, ledger_id


def verify(db, run_id, *, owner="local", account="default"):
    """Check archive bindings and replay the exact observation, including completion times."""
    if not isinstance(run_id, str) or not re.fullmatch("[a-f0-9]{32}", run_id):
        raise ValueError("관찰 실행 ID를 확인하세요.")
    scope, ledger_id = existing_profile(db, owner=owner, account=account)
    binding = policy.fingerprint("feed.v1", scope.context("feed").namespace("history"), ledger_id)
    with closing(Journal(scope, ledger_id, readonly=True)) as journal:
        entry = journal.read(run_id)
    with closing(Archive(scope.db, binding, readonly=True)) as archive:
        feed = archive.read(run_id, verify=True)
    return _summarize(feed, entry)


def main():
    parser = argparse.ArgumentParser(description="기존 시세와 무주문 판단을 읽기 전용으로 재생 대조합니다.")
    parser.add_argument("--db", required=True, help="기존 앱의 모의 원장 기준 경로")
    parser.add_argument("--owner", default="local", help="앱 실행 시 사용자 별칭")
    parser.add_argument("--account", default="default", help="앱 실행 시 계좌 별칭")
    parser.add_argument("--run-id", required=True, help="시세와 관찰에 공통으로 기록된 실행 ID")
    args = parser.parse_args()
    try:
        data = verify(**vars(args))
        output = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, IndexError, AttributeError,
            OverflowError, zlib.error):
        parser.exit(1, _BAD + " 원장 기준 경로와 별칭, 실행 ID를 확인하세요.\n")
    sys.stdout.reconfigure(encoding="utf-8")
    print(output)


if __name__ == "__main__":
    main()
