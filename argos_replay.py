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
from uuid import uuid4

from app.argos_modules import load
from app.argos_samples import NAMES, SCENARIOS, sample
from app.argos_scope import guard_archive
from app.argos_timing import (DEFAULT_TIMING, add_timing_options, moment, normalize_timing,
                          schedule, timing_from_args)


data = load("data.point_in_time")
baseline = load("investment.baseline")
execution = load("trading.execution")
Portfolio = load("trading.portfolio").Portfolio
LEGACY = "price-volume.5m.v1"
VERSION = "price-volume.5m.v2"
INITIAL = 10_000_000
FEE, TAX = 10, 20
PERIOD = timedelta(minutes=5)
INTERESTS = ("035420", "035720")


def _serialize(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":"))


def _digest(value):
    return hashlib.sha256(_serialize(value).encode()).hexdigest()


class UnsupportedHistory(ValueError):
    """A historical format or recipe has no current replay implementation."""


def deterministic(report):
    """Separate the execution instance from the complete reproducible output."""
    if "execution_id" in report:
        key = report["execution_id"]
        if not isinstance(key, str) or not re.fullmatch("[a-f0-9]{32}", key):
            raise ValueError("실행 ID 형식 오류")
    return {k:v for k,v in report.items() if k != "execution_id"}


def options(query):
    """Only trusted local datasets can be selected over HTTP."""
    if len(query) > 256:
        raise ValueError("재생 설정이 너무 깁니다.")
    pairs = parse_qsl(query, keep_blank_values=True, strict_parsing=True,
                      max_num_fields=3+len(DEFAULT_TIMING))
    args = dict(pairs)
    if len(pairs) != len(args) or args.keys() - {"scenario", "capacity", "interests", *DEFAULT_TIMING}:
        raise ValueError("재생 설정을 확인하세요.")
    scenario = args.get("scenario", "normal")
    capacity = args.get("capacity", "4")
    if scenario not in SCENARIOS or not re.fullmatch("[1-6]", capacity):
        raise ValueError("시나리오와 구독 한도를 확인하세요.")
    codes = args.get("interests", ",".join(INTERESTS))
    interests = list(dict.fromkeys(codes.split(","))) if codes else []
    if not set(interests) <= NAMES.keys():
        raise ValueError("모집단에 있는 종목코드를 입력하세요.")
    timing = {}
    for key in args.keys() & DEFAULT_TIMING.keys():
        if not re.fullmatch("[0-9]+", args[key]):
            raise ValueError("재생 시각 설정을 확인하세요.")
        timing[key] = int(args[key])
    return dict(scenario=scenario, capacity=int(capacity), interests=interests,
                timing=normalize_timing(timing))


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
    start = moment(at)
    end = start + PERIOD
    arrivals = defaultdict(set)
    for symbol in active:
        for e in feeds[symbol]:
            if e.get("kind") != "tick":
                continue
            try:
                observed = moment(e.get("available"))
            except (TypeError, ValueError):
                continue
            if start < observed < end:
                arrivals[observed].add(symbol)
    failed = set()
    for observed, symbols in sorted(arrivals.items()):
        views = {s: data.snapshot(feeds[s], s, observed.isoformat()) for s in sorted(symbols)}
        failed.update(s for s, v in views.items() if not v["stream_ok"])
        if required & failed:
            break
        for s, view in views.items():
            if s not in failed:
                for tick in view["ticks"]:
                    if (moment(tick["available"]) == observed and tick["source"] == "stream"
                            and start < moment(tick["occurred"])):
                        yield tick


def _frame(ledger, feeds, at, capacity, interests, marks, previous, selector, clock):
    # The broad scan consumes a low-frequency bar feed only. Individual subscriptions
    # must separately pass the tick/backfill checks before entering the account.
    visibility = dict(input_cutoff=clock["input_cutoff"], cutoff_seq=clock["cutoff_seq"])
    views, scan = {}, {}
    for symbol, events in feeds.items():
        views[symbol] = dict(data.snapshot(events, symbol, at, **visibility), symbol=symbol, at=at)
        scan[symbol] = dict(data.snapshot((e for e in events if e.get("kind") == "bar"),
                                          symbol, at, **visibility), symbol=symbol, at=at)
        if scan[symbol]["ready"]:
            marks[symbol] = scan[symbol]["bars"][-1]["close"]
    if selector is None:
        candidates = baseline.rank(scan, limit=2)
    else:
        candidates = selector.prepare(at, scan, **visibility, decision_at=clock["decision_at"])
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
            decision, extra = selector.check(symbol, at, decision, not reason,
                                             input_cutoff=clock["input_cutoff"],
                                             decision_at=clock["decision_at"], order_at=clock["order_at"])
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
                                fee_bps=FEE, tax_bps=TAX, order_at=clock["order_at"])
    rows = []
    for result in results:
        symbol = result["symbol"]
        rows.append(dict(result, **sources[symbol]))
        if result["status"] == "filled":
            marks[symbol] = result["price"]
    return dict(plan, at=at, candidates=candidates, blocked=bool(reason), reason=reason,
                stale=stale, before=before, after=_account(ledger, marks), rows=rows,
                **(selector.details if selector is not None else {}))


def simulate(dataset, *, scenario="custom", capacity=4, interests=(), selector=None,
             timing=None, legacy=False):
    """One run, one fresh paper ledger. The dataset and all decisions are exportable."""
    _validate(dataset, capacity, interests)
    names, times = dataset["universe"], dataset["times"]
    feeds = {s: [] for s in sorted(names)}
    for record in dataset["events"]:
        feeds[record["symbol"]].append(record)
    if legacy and timing is not None:
        raise ValueError("이전 버전의 재생에는 시간 설정을 추가할 수 없습니다.")
    timing = normalize_timing(timing)
    spec = dict(version=LEGACY if legacy else VERSION, market="KRX", day=times[0][:10], interval=5, universe=names,
                scenario=scenario, capacity=capacity, interests=list(interests), initial_cash=INITIAL,
                fee_bps=FEE, tax_bps=TAX, dataset_hash=_digest(dataset))
    if not legacy:
        spec["timing"] = timing
    frames, marks, previous = [], {}, set()
    with closing(Portfolio(":memory:", initial_cash=INITIAL,
                           clock=lambda: datetime.fromisoformat(times[0]))) as ledger:
        for at in times:
            clock = schedule(at, timing)
            frame = _frame(ledger, feeds, at, capacity, interests, marks, previous, selector, clock)
            if not legacy:
                frame.update(clock)
            previous = {r["symbol"] for r in frame["rows"] if not r["ready"]}
            frames.append(frame)
        statement = ledger.statement()
    report = dict(spec, run_id=_digest(spec), frames=frames, final=frames[-1]["after"],
                  statement=statement, dataset=dataset)
    if not legacy:
        report.update(execution_id=uuid4().hex, input_fingerprint=report["run_id"])
    return report


def replay(query="", db=":memory:"):
    args = options(query)
    result = simulate(sample(args["scenario"]), **args)
    if str(db) != ":memory:":
        # Independent history. Named archives verify their account binding read-only.
        archive = Path(str(db) + ".replay.sqlite3")
        with closing(sqlite3.connect(archive, timeout=.4)) as connection, connection:
            guard_archive(connection, archive, create=True)
            connection.execute("CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, report TEXT NOT NULL)")
            # Repeated runs must agree byte-for-byte, but every execution has its own lookup key.
            connection.execute("CREATE TABLE IF NOT EXISTS executions ("
                               "execution_id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(id), "
                               "checksum TEXT NOT NULL)")
            payload = _serialize(deterministic(result))
            connection.execute("INSERT OR IGNORE INTO runs VALUES (?,?)", (result["run_id"], payload))
            if connection.execute("SELECT report FROM runs WHERE id=?", (result["run_id"],)
                                  ).fetchone()[0] != payload:
                raise sqlite3.DatabaseError("동일 입력의 이전 기록과 결과가 다릅니다.")
            connection.execute("INSERT INTO executions VALUES (?,?,?)",
                               (result["execution_id"], result["run_id"], _digest(result)))
    return result


def verify_replay(saved):
    """Recompute a supported archive without assigning a new identity to its output."""
    if saved["version"] not in (LEGACY, VERSION):
        raise UnsupportedHistory("재계산 불가 · 지원하지 않는 재생 버전입니다.")
    legacy = saved["version"] == LEGACY
    if legacy == ("execution_id" in saved):
        raise ValueError("재생 버전과 실행 ID가 일치하지 않습니다.")
    expected = simulate(saved["dataset"], scenario=saved["scenario"], capacity=saved["capacity"],
                        interests=saved["interests"], timing=saved.get("timing"), legacy=legacy)
    if _serialize(deterministic(saved)) != _serialize(deterministic(expected)):
        raise ValueError("판단·체결·잔고 또는 원자료가 일치하지 않습니다.")


def read_execution(archive, identity):
    """Read an execution UUID, or a pre-4.5.1 content ID, with no schema or report writes."""
    uri = Path(archive).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=.4)) as conn:
        guard_archive(conn, archive)
        if re.fullmatch("[a-f0-9]{64}", identity):
            row = conn.execute("SELECT report FROM runs WHERE id=?", (identity,)).fetchone()
            if not row:
                raise ValueError("이전 재생 기록을 찾을 수 없습니다.")
            saved = json.loads(row[0])
            if saved["version"] != LEGACY or saved["run_id"] != identity:
                raise ValueError("새 재생 기록은 개별 실행 ID로 조회하세요.")
        else:
            row = conn.execute("SELECT runs.report, executions.checksum FROM executions "
                               "JOIN runs ON runs.id=executions.run_id WHERE execution_id=?",
                               (identity,)).fetchone()
            if not row:
                raise ValueError("실행 기록을 찾을 수 없습니다.")
            saved = dict(json.loads(row[0]), execution_id=identity)
            if _digest(saved) != row[1]:
                raise ValueError("저장된 실행 기록의 검증값이 일치하지 않습니다.")
    verify_replay(saved)
    return saved


def lookup_decision(report, decision_id):
    """Decision IDs repeat between runs. Keep the selected execution in the result."""
    found = [(frame, row) for frame in report["frames"] for row in frame["rows"]
             if row["decision_id"] == decision_id]
    if len(found) != 1:
        raise ValueError("이 실행에 해당하는 판단 한 건을 찾을 수 없습니다.")
    frame, row = found[0]
    return dict(run_id=report["run_id"], execution_id=report.get("execution_id"),
                input_fingerprint=report.get("input_fingerprint"), at=frame["at"], row=row)


if __name__ == "__main__":
    import argparse
    import sys

    parser = argparse.ArgumentParser(description="5분봉 로컬 계좌 재생과 기록 대조")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--scenario", choices=SCENARIOS, default="normal")
    source.add_argument("--input", type=Path, help="universe, times, events를 담은 JSON 파일")
    source.add_argument("--verify", type=Path, help="내보낸 재생 기록을 재현하고 전체 결과 비교")
    source.add_argument("--archive", type=Path, help="읽기 전용 .replay.sqlite3 경로")
    parser.add_argument("--execution-id", help="개별 실행 ID 또는 4.5.1 이전 기록의 run_id")
    parser.add_argument("--decision-id", help="조회한 실행에서 한 판단만 추출")
    parser.add_argument("--capacity", type=int)
    parser.add_argument("--interests", help="관심 종목코드, 쉼표로 구분")
    parser.add_argument("--output", type=Path, help="새 결과 파일 경로")
    add_timing_options(parser)
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        timing = timing_from_args(args)
        if bool(args.archive) != (args.execution_id is not None):
            parser.error("--archive와 --execution-id를 함께 지정하세요.")
        if args.decision_id is not None and not args.archive:
            parser.error("--decision-id는 기록 조회에만 사용할 수 있습니다.")
        if (args.verify or args.archive) and (args.capacity is not None or args.interests is not None
                                              or timing is not None):
            parser.error("대조할 때는 기록에 저장된 설정을 사용합니다.")
        if args.verify:
            if args.output:
                parser.error("대조 명령에 출력 경로를 지정할 수 없습니다.")
            saved = json.loads(args.verify.read_text(encoding="utf-8-sig"))
            verify_replay(saved)
            print("재생 대조 통과", saved.get("execution_id", saved["run_id"]))
        elif args.archive:
            report = read_execution(args.archive, args.execution_id)
            if args.decision_id is not None:
                report = lookup_decision(report, args.decision_id)
        else:
            custom = args.input is not None
            dataset = json.loads(args.input.read_text(encoding="utf-8-sig")) if custom else sample(args.scenario)
            interests = () if custom else INTERESTS
            if args.interests is not None:
                interests = list(dict.fromkeys(filter(None, args.interests.split(","))))
            report = simulate(dataset, scenario="custom" if custom else args.scenario,
                              capacity=4 if args.capacity is None else args.capacity, interests=interests,
                              timing=timing)
        if not args.verify:
            payload = _serialize(report)
            if args.output:
                with args.output.open("x", encoding="utf-8") as f:
                    f.write(payload + "\n")
                print("재생 저장", report.get("execution_id") or report["run_id"])
            else:
                print(payload)
    except (ValueError, KeyError, OSError, TypeError, OverflowError, sqlite3.Error) as exc:
        parser.error(str(exc))
