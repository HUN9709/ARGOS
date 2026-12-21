"""Replay an exported walk-forward or final evaluation with no profile or provider calls."""
from argparse import ArgumentParser
from collections import Counter
from datetime import date, timedelta
import json
from math import isfinite
from pathlib import Path
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import argos_forward as forward, argos_walk as walk
from app.argos_registry import verify_result
from app.argos_studio import _rid
from app.argos_timing import moment
from argos_replay import _digest


MAX_BYTES = 96 * 1024 * 1024
MAX_CSV_BYTES = 128 * 1024 * 1024
_ERROR = "검증 실패 · 파일 형식, 원본 시세, 등록 조건 또는 재계산 결과가 다릅니다."


def _check(ok):
    if not ok:
        raise ValueError(_ERROR)


def _unique(items):
    result = dict(items)
    _check(len(result) == len(items))
    return result


def _finite(text):
    value = float(text)
    _check(isfinite(value))
    return value


def _text(path, limit):
    path = Path(path)
    _check(not path.drive.startswith("\\\\") and path.is_file() and 0 < path.stat().st_size <= limit)
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    _check(len(raw) <= limit)
    return raw.decode("utf-8-sig")


def _read(path):
    return json.loads(_text(path, MAX_BYTES), object_pairs_hook=_unique,
                      parse_float=_finite, parse_constant=_finite)


def _registration(record):
    _check(record.keys() == {"kind", "id", "label", "config", "plan", "registered_at"}
           and record["kind"] == "register" and _rid(record["id"]))
    label = record["label"]
    _check(type(label) is str and 1 <= len(label) <= 48 and label == label.strip() and label.isprintable())
    moment(record["registered_at"])
    # Only the local engine defines valid settings, workload limits and chronology.
    cfg = record["config"]
    market = record["plan"].get("market")
    if market is None:
        plan = forward.plan(cfg)
    else:
        from app.argos_history import check_market
        check_market(market)
        plan = forward.plan(cfg, market=market)
    _check(_digest(plan) == _digest(record["plan"]))
    return dict(kind="register", id=record["id"], label=label, registered_at=record["registered_at"],
                config={k: cfg[k] for k in forward.DEFAULT}, plan=plan)


def _silent(*_):
    pass


def _history_rows(path, market):
    """Validate the complete CSV snapshot, including unused symbols and out-of-session rows."""
    from app.argos_history_store import parse_csv, snapshot_digest

    rows = parse_csv(_text(path, MAX_CSV_BYTES))
    _check(rows[0]["interval"] == "1m" and snapshot_digest(rows, market["basis"]) == market["snapshot"])
    if market["execution"] == "minute_volume_proxy":
        from app import argos_regular_tape as regular
        # Compact preparation checks the original bars only. No holdout
        # features, proxies, or rewards are built before policy selection.
        data = regular.prepare(rows, symbols=market["symbols"], start=market["start"], end=market["end"],
                               interval_minutes=market["interval_minutes"], calendar=market["calendar"],
                               execution=market["liquidity"], compact=True)
        _check(data["dates"] == market["dates"] and data["day_digests"] == market["day_digests"]
               and data["diagnostics"]["zero_volume_minutes"] == market["zero_minutes"])
        return rows
    # snapshot_digest has already rejected duplicate keys. Verify coverage without
    # constructing holdout features, prices or execution proxies for the learner.
    counts, empty = Counter(), Counter()
    symbols = set(market["symbols"])
    first, last = date.fromisoformat(market["start"]), date.fromisoformat(market["end"])
    _check(0 <= (last-first).days <= 3660)
    for row in rows:
        day = row["date"]
        if (row["symbol"] in symbols and market["start"] <= day <= market["end"]
                and "09:00" <= row["time"] < "09:55"):
            counts[day] += 1
            empty[day] += row["volume"] == 0
    complete = sorted(d for d, n in counts.items() if n == len(symbols)*55)
    weekdays = sum((first+timedelta(days=i)).weekday() < 5 for i in range((last-first).days+1))
    _check(complete == market["dates"] and weekdays-len(complete) == market["skipped_days"]
           and sum(empty[d] for d in complete) == market["zero_minutes"])
    return rows


def _replay(data, csv_path):
    _check(data.keys() == {"version", "registration", "report", "reference", "selection",
                           "evidence", "statistics", "order_enabled"})
    registration = _registration(data["registration"])
    report = data["report"]
    phase, rid = report["phase"], report["run_id"]
    _check(phase in ("walk", "final") and _rid(rid) and data["order_enabled"] is False)
    verify_result(data, registration, phase, rid, report["selection_id"])
    payload = dict(phase=phase, run_id=rid, registration=registration)
    market = registration["plan"].get("market")
    schedule = registration["plan"]["schedule"]
    _check((market is None) == (csv_path is None))
    if market is not None:
        from app import argos_history as history
        rows = _history_rows(csv_path, market)
        payload["rows"] = history.subset(rows, market, schedule["final"]["test"][0])
    if phase == "final":
        # A self-consistent model checksum alone is not evidence of the training run.
        # Rebuild training, validation and scale choices before touching the holdout.
        config = registration["config"]
        book = (walk.Sealed(schedule, config["seed"]) if market is None else
                history.book_for(schedule, market, payload["rows"], False))
        frozen = forward._fit(book, schedule["final"], config, _silent)
        del book
        selection = dict(registration=_digest(registration), frozen=frozen)
        selection_id = _digest(selection)
        _check(selection_id == report["selection_id"] == _digest(data["selection"]))
        payload.update(selection=selection, selection_id=selection_id)
        if market is not None:
            payload["rows"] = history.subset(rows, market, len(market["dates"]))
    if market is not None:
        del rows
    expected = forward.experiment(payload, _silent)
    _check(_digest(data) == _digest(expected))
    return expected["report"]


def verify(report, csv_path=None, *, benchmark=False):
    """Use one immutable input for independent replay and the optional strategy table."""
    try:
        data = _read(report)
        result = _replay(data, csv_path)
        if benchmark:
            from app.argos_benchmark import compare
            record = data["registration"]
            return dict(phase=result["phase"], config=record["config"], **compare(result, record))
        return result
    except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError,
            ArithmeticError, RecursionError) as exc:
        raise ValueError(_ERROR) from exc


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("export", type=Path, help="순차 검증 또는 최종 평가에서 저장한 JSON 파일")
    parser.add_argument("--csv", type=Path, help="저장 시세 실험에 사용한 원본 버전 전체 CSV")
    parser.add_argument("--benchmark", action="store_true", help="재계산이 일치하면 현금 포함 6개 전략의 비교표를 JSON으로 출력")
    args = parser.parse_args()
    try:
        report = verify(args.export, args.csv, benchmark=args.benchmark)
    except ValueError:
        parser.exit(2, _ERROR + "\n")
    if args.benchmark:
        print(json.dumps(report, allow_nan=False))
        return
    print("재계산 일치 ·", "순차 검증" if report["phase"] == "walk" else "최종 평가",
          "·", report["days"], "일 · 외부 주문 없음")


if __name__ == "__main__":
    main()
