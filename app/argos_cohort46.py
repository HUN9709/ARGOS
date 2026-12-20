"""Offline 4.6.1 cohort evidence. No session, account, network or order adapters."""
from collections import defaultdict
from datetime import datetime, timedelta
from hashlib import sha256
import json
from math import isfinite
from random import Random
import re


VERSION = "cohort46.v1"
_PHASES = ("train", "validation", "test")
_PRIORITY = ("held", "open_orders", "unconfirmed", "risk")
_STEP = timedelta(minutes=5)
_BAD = "연구 표본의 모집단·마감 시각·수신 순번·배정 기록을 확인하세요."
_UNKNOWN = "시점별 모집단 원본이 없어 관측 종목만 표시합니다."
# Fixed before the demo begins. Neither bucket describes a real industry or turnover.
_DEMO = {"000660": ("demo-A", "demo-high"), "005380": ("demo-A", "demo-high"),
         "005930": ("demo-A", "demo-high"), "035420": ("demo-B", "demo-low"),
         "035720": ("demo-B", "demo-low"), "051910": ("demo-B", "demo-low")}


def _check(ok):
    if not ok:
        raise ValueError(_BAD)


def _number(n):
    _check(type(n) is int and 0 <= n < 2**53)
    return n


def _text(value):
    _check(type(value) is str and value.strip() and value.isprintable())
    return value


def _symbol(value):
    _check(type(value) is str and re.fullmatch("[0-9]{6}", value))
    return value


def _codes(values):
    _check(isinstance(values, (tuple, list, set, frozenset)))
    _check(len({_symbol(code) for code in values}) == len(values))
    return values


def _time(value):
    _check(type(value) is str and re.fullmatch(
        r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?\+09:00", value, re.ASCII))
    return datetime.fromisoformat(value)


def _digest(value):
    return sha256(json.dumps(value, sort_keys=True, allow_nan=False,
                             separators=(",", ":")).encode()).hexdigest()


def _visible(event, cutoff, seq):
    """Check time before looking at IDs, contents, versions or any later correction."""
    _check(type(event) is dict)
    available = _time(event.get("available"))
    if available > cutoff:
        return False
    n = event.get("ingest_seq")
    if n is not None and _number(n) > seq:
        return False
    if available == cutoff and n is None:
        return False  # Cannot prove which side of the cutoff the event belongs to.
    occurred, collected = _time(event.get("occurred")), _time(event.get("collected"))
    corrected = _time(event.get("corrected", event["occurred"]))
    if max(occurred, collected, corrected) > cutoff:
        return False
    _check(occurred <= corrected <= collected <= available)
    return True


def freeze(events, input_cutoff, cutoff_seq):
    """Latest available revisions per (kind, symbol, id), with an explicit payload allowlist."""
    cutoff, seq = _time(input_cutoff), _number(cutoff_seq)
    fields = {"member": ("status", "sector", "liquidity", "source_version", "action", "adjustment"),
              "bar": ("confirmed", "close", "volume"), "news": ("title",),
              "summary": ("text",), "signal": ("score", "expires")}
    _check(isinstance(events, (list, tuple)))
    revisions, latest = {}, {}
    for event in events:
        if not _visible(event, cutoff, seq):
            continue
        kind = _text(event.get("kind"))
        _check(kind in fields)
        if kind == "bar" and event.get("confirmed") is not True:
            continue
        symbol = _symbol(event.get("symbol"))
        key = kind, symbol, _text(event.get("id", symbol if kind == "member" else None))
        version = _number(event.get("version", 1))
        _check(version > 0)
        record = {k: event[k] for k in ("occurred", "collected", "corrected", "available",
                                        "ingest_seq", *fields[kind]) if k in event}
        _check(all(type(v) in (str, int, bool, float, type(None)) for v in record.values()))
        _check(all(isfinite(v) for v in record.values() if type(v) is float))
        record.update(kind=kind, symbol=symbol, id=key[-1], version=version)
        _check(revisions.setdefault((key, version), record) == record)
        if key not in latest or latest[key]["version"] < version:
            latest[key] = record
    # Expiration of a revision does not bring an earlier revision back to life.
    return [row for _, row in sorted(latest.items())
            if "expires" not in row or _time(row["expires"]) > cutoff]


def _draw(strata, slots, at, seed):
    """Allocate seats before sampling. Cover each stratum once if the budget permits."""
    quotas = dict.fromkeys(sorted(strata), 0)
    for _ in range(min(slots, sum(map(len, strata.values())))):
        available = (s for s, n in quotas.items() if n < len(strata[s]))
        chosen = max(available, key=lambda s: (not quotas[s], len(strata[s]) / (1 + quotas[s])))
        quotas[chosen] += 1
    drawn, design = set(), {}
    for group, quota in quotas.items():
        pool = sorted(strata[group])
        rng = Random(_digest([VERSION, seed, at, group]))
        drawn.update(rng.sample(pool, quota))
        design[group] = dict(pool=pool, population=len(pool), sample=quota,
                             probability=quota / len(pool))
    return drawn, design


def sample(members, *, at, input_cutoff, cutoff_seq, candidates=(), held=(), open_orders=(),
           unconfirmed=(), risk=(), designated=(), deferred=(), seed=7, capacity=4):
    """Freeze a supplied pre-selection roster. Mandatory watches survive ineligible status.

    Each member revision has kind=member, a stable symbol, status, source_version,
    sector and prior liquidity bucket plus occurrence, collection and availability times.
    Allocation is a plan only. Receipt evidence belongs in observe(), after the draw.
    """
    _number(seed)
    _number(capacity)
    _check(_time(at) <= _time(input_cutoff) < _time(at) + _STEP)
    _check(isinstance(candidates, (tuple, list)))
    reasons = defaultdict(list)
    for label, codes in zip(_PRIORITY, (held, open_orders, unconfirmed, risk)):
        for code in _codes(codes):
            reasons[code].append(label)
    mandatory = sorted(reasons)
    rank = {code: i for i, code in enumerate(_codes(candidates), 1)}
    deferred, designated = set(_codes(deferred)), set(_codes(designated))
    records = freeze(members, input_cutoff, cutoff_seq)
    roster = {row["symbol"]: row for row in records}
    _check(len(roster) == len(records) and all(r["kind"] == "member" for r in records))
    codes = sorted(set(roster).union(rank, mandatory, designated, deferred))
    rows, strata = {}, defaultdict(list)
    for code in codes:
        record = roster.get(code, {})
        status = record.get("status")
        if record:
            _text(record.get("source_version"))
            _check(status in ("listed", "halted", "delisted", "unlisted", "corporate_action"))
        sector, liquidity = record.get("sector"), record.get("liquidity")
        exclusion = (None if status == "listed" else status or "unknown_population")
        if not exclusion and (not sector or not liquidity):
            exclusion = "unknown_stratum"
        if not exclusion:
            _text(sector)
            _text(liquidity)
        eligible = exclusion is None
        selection = ("excluded" if not eligible else "deferred" if code in deferred
                     else "candidate" if code in rank else "rejected")
        if selection == "candidate":
            reasons[code].append("candidate")
        if code in designated:
            reasons[code].append("designated")
        if selection == "rejected" and not reasons[code]:
            strata[sector, liquidity].append(code)
        rows[code] = dict(at=at, day=at[:10], market="KRX", session="regular",
                          input_cutoff=input_cutoff, cutoff_seq=cutoff_seq, seed=seed, symbol=code,
                          member=record, eligible=eligible, exclusion=exclusion, selection=selection,
                          rank=rank.get(code), sector=sector, liquidity=liquidity, order_enabled=False)
    protected = list(dict.fromkeys(mandatory + [c for c in rank if "candidate" in reasons[c]]
                                   + sorted(designated)))
    controls, design = _draw(strata, max(0, capacity - len(protected)), at, seed)
    allocated = set(protected[:capacity]) | controls
    for code, row in rows.items():
        if code in controls:
            reasons[code].append("control")
        group = row["sector"], row["liquidity"]
        if row["selection"] == "rejected" and (not reasons[code] or code in controls):
            row.update(design[group], sampling_reason=(
                None if code in controls else "capacity" if not design[group]["sample"] else "not_drawn"))
        else:
            row.update(pool=[], population=None, sample=None, probability=None, sampling_reason=None)
        row.update(reasons=reasons[code], role=reasons[code][0] if reasons[code] else row["selection"],
                   allocated=code in allocated,
                   missing_reason="capacity" if reasons[code] and code not in allocated else None)
    return dict(rows=list(rows.values()), mandatory=mandatory,
                shortage=max(0, len(mandatory)-capacity), controls=sorted(controls),
                allocated=sorted(allocated), zero_probability_strata=sum(not v["sample"]
                                                                       for v in design.values()))


def observe(plan, *, requested, approved, received, restarted=()):
    """Attach independent subscription evidence without mutating the plan or resampling."""
    requested, approved, received, restarted = (set(_codes(v)) for v in
                                                (requested, approved, received, restarted))
    _check(received <= approved <= requested <= set(plan["allocated"]) and restarted <= approved)
    rows = []
    for row in plan["rows"]:
        code, missing = row["symbol"], row["missing_reason"]
        if row["allocated"]:
            missing = ("not_requested" if code not in requested else "rejected" if code not in approved
                       else "restart" if code in restarted else "no_receipt" if code not in received
                       else None)
        rows.append(dict(row, requested=code in requested, approved=code in approved,
                         received=code in received, missing_reason=missing))
    return dict(plan, rows=rows)


def control_mean(observation, outcomes):
    """Inverse-inclusion weighted diagnostic for one complete draw, never a cash flow."""
    if observation["zero_probability_strata"]:
        return None
    weighted, total = 0.0, 0
    for row in observation["rows"]:
        if row["probability"] is None:
            continue
        total += 1
        if row["role"] != "control":
            continue
        value = outcomes.get(row["symbol"])
        if (not row.get("received") or row["missing_reason"] or type(value) not in (int, float)
                or not isfinite(value)):
            return None
        weighted += value / row["probability"]
    return weighted / total if total else None


def _demo_members():
    stamp = "2026-12-01T09:00:00+09:00"
    return [dict(kind="member", symbol=code, sector=sector, liquidity=liquidity,
                 status="listed", source_version="synthetic.v1", occurred=stamp,
                 collected=stamp, available=stamp, ingest_seq=0)
            for code, (sector, liquidity) in _DEMO.items()]


def _demo_frame(frame):
    views = frame["views"]
    _check(type(views) is dict)
    return (frame.get("cutoff_seq") is None and set(views) == set(_DEMO)
            and all(type(v) is dict and type(v.get("bars")) is list and v["bars"]
                    and type(v["bars"][-1]) is dict
                    and v["bars"][-1].get("id") == f"{code}-5m-{frame['at']}"
                    for code, v in views.items()))


def _read_view(view, code, frame, seq, synthetic):
    """Validate the frozen ranking window independently of the supplied candidate list."""
    cutoff, end = _time(frame["input_cutoff"]), _time(frame["at"])
    if (type(view) is not dict or view.get("ready") is not True or view.get("symbol") != code
            or view.get("at") != frame["at"] or view.get("input_cutoff") != frame["input_cutoff"]
            or view.get("cutoff_seq") != frame["cutoff_seq"]):
        return None
    evidence = []
    for key, step in (("bars", 5), ("minutes", 1)):
        bars = view.get(key)
        if not isinstance(bars, list) or len(bars) != 3:
            return None
        for i, bar in enumerate(bars):
            _check(type(bar) is dict)
            # The demo tape has no receive sequence. Its confirmed bars precede
            # the decision at that same minute by construction, unlike a live tape.
            if synthetic and "ingest_seq" not in bar:
                bar = dict(bar, ingest_seq=seq - (2-i)*step)
            if (not _visible(bar, cutoff, seq) or bar.get("symbol") != code
                    or bar.get("market") != "KRX" or bar.get("day") != frame["at"][:10]
                    or bar.get("kind") != "bar" or bar.get("confirmed") is not True
                    or _time(bar["occurred"]) != end - timedelta(minutes=(2-i)*step)
                    or type(bar.get("close")) is not int or bar["close"] <= 0
                    or type(bar.get("volume")) is not int or bar["volume"] < 0):
                return None
            evidence.append({k: bar.get(k) for k in ("occurred", "collected", "available", "ingest_seq",
                                                      "version", "close", "volume")})
    return _digest(evidence)


def _receipts(frame, synthetic):
    """A later in-window print establishes reception only. Never use its price for selection."""
    cutoff, end = _time(frame["input_cutoff"]), _time(frame["at"]) + _STEP
    received = set()
    _check(type(frame["ticks"]) is list)
    for tick in frame["ticks"]:
        _check(type(tick) is dict)
        if (tick.get("kind") == "tick" and tick.get("market") == "KRX"
                and tick.get("day") == frame["at"][:10] and not tick.get("duplicate")
                and tick.get("version", 1) == 1
                and cutoff < _time(tick.get("occurred")) <= _time(tick.get("collected"))
                <= _time(tick.get("available")) < end
                and (synthetic or _number(tick.get("ingest_seq")) > frame["cutoff_seq"])
                and type(tick.get("price")) is int and tick["price"] > 0
                and type(tick.get("volume")) is int and tick["volume"] > 0):
            received.add(_symbol(tick.get("symbol")))
    return received


def _frame(frame, seed, capacity, synthetic):
    at, cutoff = frame["at"], frame["input_cutoff"]
    views, candidates = frame["views"], frame["candidates"]
    _check(type(views) is dict and views and type(candidates) is list)
    _check(_time(at) <= _time(cutoff) < _time(at) + _STEP)
    _check(set(_codes(candidates)) <= views.keys())
    if synthetic:
        _check(views.keys() <= _DEMO.keys() and frame["cutoff_seq"] is None)
        _check(at[:10] > "2026-12-01")
        seq = _time(at).hour * 60 + _time(at).minute
    else:
        seq = _number(frame["cutoff_seq"])
    evidence = {code: _read_view(views.get(code), _symbol(code), frame, seq, synthetic)
                for code in (_DEMO if synthetic else views)}
    deferred = [code for code, digest in evidence.items() if digest is None]
    restart = set(_codes(frame.get("restarted", ())))
    _check(restart <= evidence.keys())
    if synthetic:
        watches = {key: frame[key] for key in (*_PRIORITY, "designated") if key in frame}
        _check(all(set(_codes(codes)) <= _DEMO.keys() for codes in watches.values()))
        plan = sample(_demo_members(), at=at, input_cutoff=cutoff, cutoff_seq=seq, candidates=candidates,
                      seed=seed, capacity=capacity, deferred=deferred, **watches)
        allocated = set(plan["allocated"])
        seen = _receipts(frame, True)
        result = observe(plan, requested=allocated, approved=allocated, received=allocated & seen,
                         restarted=allocated & restart)
    else:
        # Studio's historical frames only describe observed securities. Subscription
        # approvals, prior liquidity, and the pre-selection roster are not recoverable.
        seen = _receipts(frame, False)
        rows = []
        for code in sorted(views):
            rank = candidates.index(code)+1 if code in candidates else None
            role = "deferred" if code in deferred else "candidate" if rank else "observed"
            missing = "restart" if code in restart else "no_receipt" if code not in seen else None
            rows.append(dict(day=at[:10], at=at, market="KRX", session="regular", input_cutoff=cutoff,
                             cutoff_seq=seq, seed=seed, symbol=code, role=role, selection=role, rank=rank,
                             eligible=None, member=None, sector=None, liquidity=None, exclusion=None,
                             probability=None, population=None, sample=None, pool=[], reasons=[role],
                             sampling_reason="unknown_population",
                             allocated=None, requested=None, approved=None, received=code in seen,
                             missing_reason=missing, order_enabled=False))
        result = dict(rows=rows, zero_probability_strata=0)
    for row in result["rows"]:
        row.update(input_digest=evidence[row["symbol"]],
                   sequence_source="demo_minute" if synthetic else "archive",
                   input_reason="unavailable_window" if row["symbol"] in deferred else None)
    return result


def analyze(groups, seed=7, capacity=4, *, source=None):
    """Audit Studio decision frames only, excluding each day's final valuation frame."""
    _number(seed)
    _number(capacity)
    _check(source in (None, "synthetic", "archive"))
    _check(type(groups) is dict and set(groups) == set(_PHASES))
    rows, frames, zero, shortage, previous = [], 0, 0, 0, None
    for period in _PHASES:
        _check(type(groups[period]) is list and groups[period])
        for day in groups[period]:
            _check(type(day) is list and len(day) >= 2)
            _check(all(type(f) is dict and {"at", "input_cutoff", "cutoff_seq", "ticks",
                                            "candidates", "views"} <= f.keys() for f in day))
            stamps = [_time(f["at"]) for f in day]
            _check(stamps[0].date() == stamps[-1].date()
                   and (previous is None or previous < stamps[0].date()))
            previous = stamps[-1].date()
            if source is None:
                source = "synthetic" if _demo_frame(day[0]) else "archive"
            for i, frame in enumerate(day[:-1]):
                _check(stamps[i+1] - stamps[i] == _STEP)
                result = _frame(frame, seed, capacity, source == "synthetic")
                rows.extend(dict(row, period=period) for row in result["rows"])
                zero += result["zero_probability_strata"]
                shortage += result.get("shortage", 0)
                frames += 1
    synthetic = source == "synthetic"
    by_role = {}
    for row in rows:
        if row["reasons"]:
            stats = by_role.setdefault(row["role"], dict(count=0, missing=0))
            stats["count"] += 1
            stats["missing"] += int(bool(row["missing_reason"]))
    for stats in by_role.values():
        stats["missing_pct"] = 100 * stats["missing"] / stats["count"]
    count = sum(s["count"] for s in by_role.values())
    missing = sum(s["missing"] for s in by_role.values())
    deferred = sum(r["selection"] == "deferred" for r in rows)
    controls = sum(r["role"] == "control" for r in rows)
    reason = (_UNKNOWN if not synthetic else "필수 감시 구독 용량이 부족합니다." if shortage
              else "마감 당시 이용 가능한 입력이 부족합니다." if deferred
              else "추출 확률이 0인 층이 있습니다." if zero else "관측 공백이 있습니다." if missing
              else "대조 표본이 없습니다." if not controls else "")
    summary = dict(source=source, seed=seed, capacity=capacity, frames=frames,
                   population_known=synthetic, eligible=sum(r["eligible"] for r in rows) if synthetic else None,
                   candidates=sum(r["selection"] == "candidate" for r in rows), deferred=deferred,
                   controls=controls, mandatory_shortage=shortage if synthetic else None,
                   requested=sum(r["requested"] for r in rows) if synthetic else None,
                   approved=sum(r["approved"] for r in rows) if synthetic else None,
                   received=sum(r["received"] for r in rows), missing=missing, by_role=by_role,
                   missing_pct=100 * missing / count if count else None, zero_probability_strata=zero,
                   comparable=not reason, reason=reason, external_requests=0, order_enabled=False)
    summary["digest"] = _digest([VERSION, summary, rows])
    return dict(version=VERSION, summary=summary, rows=rows)
