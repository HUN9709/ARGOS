"""Isolated, deterministic replay of a single KRX paper session."""
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timedelta
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from urllib.parse import parse_qsl

from argos_modules import load
from argos_samples import NAMES, SCENARIOS, sample


data = load("data.point_in_time")
baseline = load("investment.baseline")
execution = load("trading.execution")
Portfolio = load("trading.portfolio").Portfolio
VERSION = "price-volume.5m.v1"
INITIAL = 10_000_000
FEE, TAX = 10, 20
PERIOD = timedelta(minutes=5)
INTERESTS = ("035420", "035720")


def _serialize(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":"))


def _digest(value):
    return hashlib.sha256(_serialize(value).encode()).hexdigest()


def options(query):
    """Only trusted local datasets can be selected over HTTP."""
    if len(query) > 256:
        raise ValueError("재생 설정이 너무 깁니다.")
    pairs = parse_qsl(query, keep_blank_values=True, strict_parsing=True, max_num_fields=3)
    args = dict(pairs)
    if len(pairs) != len(args) or args.keys() - {"scenario", "capacity", "interests"}:
        raise ValueError("재생 설정을 확인하세요.")
    scenario = args.get("scenario", "normal")
    capacity = args.get("capacity", "4")
    if scenario not in SCENARIOS or not re.fullmatch("[1-6]", capacity):
        raise ValueError("시나리오와 구독 한도를 확인하세요.")
    codes = args.get("interests", ",".join(INTERESTS))
    interests = list(dict.fromkeys(codes.split(","))) if codes else []
    if not set(interests) <= NAMES.keys():
        raise ValueError("모집단에 있는 종목코드를 입력하세요.")
    return dict(scenario=scenario, capacity=int(capacity), interests=interests)


def _validate(dataset, capacity, interests):
    names, times, events = (dataset[k] for k in ("universe", "times", "events"))
    if (not isinstance(names, dict) or not 1 <= len(names) <= 200
            or any(not re.fullmatch("[0-9]{6}", code) or not isinstance(name, str) or not name
                   for code, name in names.items())
            or type(capacity) is not int or not 1 <= capacity <= 200
            or not set(interests) <= names.keys()):
        raise ValueError("모집단, 관심 종목, 구독 한도를 확인하세요.")
    if not isinstance(times, list) or not 1 <= len(times) <= 288:
        raise ValueError("단일 거래일의 판단 시각이 필요합니다.")
    start = datetime.fromisoformat(times[0])
    if (start.utcoffset() != timedelta(hours=9) or start.minute % 5 or start.second or start.microsecond
            or times != [(start + i*PERIOD).isoformat() for i in range(len(times))]
            or times[0][:10] != times[-1][:10]):
        raise ValueError("같은 거래일의 연속된 한국 시간 5분 단위를 입력하세요.")
    if not isinstance(events, list) or any(not isinstance(e, dict) or e.get("symbol") not in names
                                          for e in events):
        raise ValueError("원자료와 모집단 종목코드를 확인하세요.")


def watch(account, candidates, interests, capacity):
    """Use the same order status and position fields as the phase 1 paper account."""
    held = [s for s, n in account["positions"].items() if n > 0]
    pending, unknown = [], []
    for order in account["open_orders"]:
        (unknown if order["status"] == "UNKNOWN" else pending).append(order["symbol"])
    plan = data.plan_soi(held, pending, unknown, candidates, interests, capacity)
    roles = {"보유": held, "미체결": pending, "미확인": unknown, "선정": candidates, "관심": interests}
    required = set(held + pending + unknown)
    return plan, roles, required


def _account(ledger, marks):
    s = ledger.snapshot(marks)
    fields = ("cash", "available", "reserved", "equity", "profit", "realized", "fees", "taxes",
              "count", "positions", "version", "open_orders")
    return {key: s[key] for key in fields}


def _prints(feeds, at, active, required):
    """Check the sequence as each print arrives, never using later repairs retroactively."""
    end = (datetime.fromisoformat(at) + PERIOD).isoformat()
    arrivals = defaultdict(set)
    for symbol in active:
        for e in feeds[symbol]:
            observed = e.get("available")
            if e.get("kind") == "tick" and isinstance(observed, str) and at < observed < end:
                arrivals[observed].add(symbol)
    failed = set()
    for observed, symbols in sorted(arrivals.items()):
        views = {s: data.snapshot(feeds[s], s, observed) for s in sorted(symbols)}
        failed.update(s for s, v in views.items() if not v["stream_ok"])
        if required & failed:
            break
        for s, view in views.items():
            if s not in failed:
                for tick in view["ticks"]:
                    if tick["available"] == observed and tick["source"] == "stream" and at < tick["occurred"]:
                        yield tick


def _frame(ledger, feeds, at, capacity, interests, marks, previous, selector=None):
    # The broad scan consumes a low-frequency bar feed only. Individual subscriptions
    # must separately pass the tick/backfill checks before entering the account.
    views, scan = {}, {}
    for symbol, events in feeds.items():
        views[symbol] = dict(data.snapshot(events, symbol, at), symbol=symbol, at=at)
        scan[symbol] = dict(data.snapshot((e for e in events if e.get("kind") == "bar"),
                                          symbol, at), symbol=symbol, at=at)
        if scan[symbol]["ready"]:
            marks[symbol] = scan[symbol]["bars"][-1]["close"]
    candidates = baseline.rank(scan, limit=2) if selector is None else selector.prepare(at, scan)
    before = _account(ledger, marks)
    pool = candidates if selector is None else candidates + selector.observers
    plan, roles, required = watch(before, pool, interests, capacity)
    if selector is not None:
        roles.update({"선정": candidates, "비교": selector.observers})
    stale = sorted(s for s in required if not views[s]["ready"])
    reason = ""
    if plan["missing"]:
        reason = "필수 구독 한도 초과 · " + ", ".join(plan["missing"])
    elif stale:
        reason = "계좌 평가 시세 미확인 · " + ", ".join(stale)
    elif roles["미확인"]:
        reason = "미확인 주문 대조 필요"
    decisions = []
    sources = {}
    for symbol, view in views.items():
        selected = symbol in candidates
        subscribed = symbol in plan["active"]
        decision = baseline.propose(view, selected, before["positions"].get(symbol, 0))
        if not subscribed:
            why = "구독 한도 초과 · 대기" if symbol in plan["waiting"] else "구독 대상 아님"
            decision = dict(intent="missing", target_bps=None, reason=why)
        extra = {}
        prefix = "p2"
        if selector is not None:
            prefix = "p3"
            decision, extra = selector.check(symbol, at, decision, not reason)
        identity = f"{prefix}-{at[11:13]}{at[14:16]}-{symbol}"
        decisions.append(dict(symbol=symbol, decision_id=identity, **decision))
        sources[symbol] = dict(roles=[label for label, codes in roles.items() if symbol in codes],
                               ready=view["ready"], recovered=symbol in previous and view["ready"],
                               quality=view["reason"], bars=view["bars"][-2:], news=view["news"],
                               gaps=view["gaps"], duplicates=view["duplicates"],
                               ticks=[e["id"] for e in view["ticks"]], candidate=selected,
                               subscribed=subscribed, reference=marks.get(symbol), **extra)
    # No later print is visible to the selection or proposal code above.
    ticks = [] if reason else list(_prints(feeds, at, plan["active"], required))
    results = execution.execute(ledger, at, decisions, dict(marks), ticks, blocked=bool(reason),
                                fee_bps=FEE, tax_bps=TAX)
    rows = []
    for result in results:
        symbol = result["symbol"]
        rows.append(dict(result, **sources[symbol]))
        if result["status"] == "filled":
            marks[symbol] = result["price"]
    return dict(plan, at=at, candidates=candidates, blocked=bool(reason), reason=reason,
                stale=stale, before=before, after=_account(ledger, marks), rows=rows,
                **(selector.details if selector is not None else {}))


def simulate(dataset, *, scenario="custom", capacity=4, interests=(), selector=None):
    """One run, one fresh paper ledger. The dataset and all decisions are exportable."""
    _validate(dataset, capacity, interests)
    names, times = dataset["universe"], dataset["times"]
    feeds = {s: [] for s in sorted(names)}
    for record in dataset["events"]:
        feeds[record["symbol"]].append(record)
    spec = dict(version=VERSION, market="KRX", day=times[0][:10], interval=5, universe=names,
                scenario=scenario, capacity=capacity, interests=list(interests), initial_cash=INITIAL,
                fee_bps=FEE, tax_bps=TAX, dataset_hash=_digest(dataset))
    frames, marks, previous = [], {}, set()
    with closing(Portfolio(":memory:", initial_cash=INITIAL,
                           clock=lambda: datetime.fromisoformat(times[0]))) as ledger:
        for at in times:
            frame = _frame(ledger, feeds, at, capacity, interests, marks, previous, selector)
            previous = {r["symbol"] for r in frame["rows"] if not r["ready"]}
            frames.append(frame)
        statement = ledger.statement()
    return dict(spec, run_id=_digest(spec), frames=frames, final=frames[-1]["after"],
                statement=statement, dataset=dataset)


def replay(query="", db=":memory:"):
    args = options(query)
    result = simulate(sample(args["scenario"]), **args)
    if str(db) != ":memory:":
        # Independent audit history. Never open or modify the paper ledger here.
        archive = Path(str(db) + ".replay.sqlite3")
        with closing(sqlite3.connect(archive, timeout=.4)) as connection, connection:
            connection.execute("CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, report TEXT NOT NULL)")
            payload = _serialize(result)
            connection.execute("INSERT OR IGNORE INTO runs VALUES (?,?)", (result["run_id"], payload))
            if connection.execute("SELECT report FROM runs WHERE id=?", (result["run_id"],)
                                  ).fetchone()[0] != payload:
                raise sqlite3.DatabaseError("동일 입력의 이전 기록과 결과가 다릅니다.")
    return result


if __name__ == "__main__":
    import argparse
    import sys

    parser = argparse.ArgumentParser(description="5분봉 로컬 계좌 재생과 기록 대조")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--scenario", choices=SCENARIOS, default="normal")
    source.add_argument("--input", type=Path, help="universe, times, events를 담은 JSON 파일")
    source.add_argument("--verify", type=Path, help="내보낸 재생 기록을 재현하고 전체 결과 비교")
    parser.add_argument("--capacity", type=int)
    parser.add_argument("--interests", help="관심 종목코드, 쉼표로 구분")
    parser.add_argument("--output", type=Path, help="새 결과 파일 경로")
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        if args.verify:
            if args.capacity is not None or args.interests is not None or args.output:
                parser.error("대조할 때는 기록에 저장된 설정을 사용합니다.")
            saved = json.loads(args.verify.read_text(encoding="utf-8-sig"))
            report = simulate(saved["dataset"], scenario=saved["scenario"],
                              capacity=saved["capacity"], interests=saved["interests"])
            if _serialize(saved) != _serialize(report):
                raise ValueError("판단·체결·잔고 또는 원자료가 일치하지 않습니다.")
            print("재생 대조 통과", report["run_id"])
        else:
            custom = args.input is not None
            dataset = json.loads(args.input.read_text(encoding="utf-8-sig")) if custom else sample(args.scenario)
            interests = () if custom else INTERESTS
            if args.interests is not None:
                interests = list(dict.fromkeys(filter(None, args.interests.split(","))))
            report = simulate(dataset, scenario="custom" if custom else args.scenario,
                              capacity=4 if args.capacity is None else args.capacity, interests=interests)
            payload = _serialize(report)
            if args.output:
                with args.output.open("x", encoding="utf-8") as f:
                    f.write(payload + "\n")
                print("재생 저장", report["run_id"])
            else:
                print(payload)
    except (ValueError, KeyError, OSError, TypeError, OverflowError) as exc:
        parser.error(str(exc))
