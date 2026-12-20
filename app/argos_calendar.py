"""Local KST market and issuer events for historical research only.

Dates denote effective dates, including the ex-date for a dividend. known_at
is the first minute information may be used, in KST. A source is an inert
notice ID supplied by the user. No credentials, paths or live provider calls.
"""
import csv
from datetime import date
from hashlib import sha256
import json
from operator import itemgetter
import re


VERSION = "argos.calendar.v1"
HEADER = "date,symbol,event,start,end,known_at,source"
FIELDS = tuple(HEADER.split(","))
MAX_EVENTS = 8192
_MARKET = {"open", "closed", "special"}
_ACTIONS = {"split", "reverse_split", "dividend", "rights"}
_OPEN, _CLOSE = "09:00", "15:30"
_FORMAT = "달력 열 이름, 종목, 행사, 한국 시각과 출처 식별자를 확인하세요."
_CONFLICT = "달력의 중복·상충 일정 또는 거래정지 시간 범위를 확인하세요."
_DAMAGED = "등록된 거래일 달력의 버전과 지문을 확인하세요."

# KRX final 2024 trading day, year-end closure and first 2025 session.
# https://kind.krx.co.kr/external/2024/12/17/000106/20241217000237/99303.htm
# https://kind.krx.co.kr/external/2024/12/17/000102/20241216000236/70780.htm
# Research availability is conservatively set to midnight *after* notice day.
# This example is never auto-applied and says nothing about any issuer.
EXAMPLE_CSV = HEADER + """
2024-12-30,*,open,,,2024-12-18T00:00,KIND-20241217000237-20241216000236
2024-12-31,*,closed,,,2024-12-18T00:00,KIND-20241217000237-20241216000236
2025-01-01,*,closed,,,2024-12-18T00:00,KIND-20241217000237-20241216000236
2025-01-02,*,special,10:00,15:30,2024-12-18T00:00,KIND-20241217000237-20241216000236
"""


def _require(ok, message=_FORMAT):
    if not ok:
        raise ValueError(message)


def _day(value):
    _require(type(value) is str and re.fullmatch("[0-9]{4}-[0-9]{2}-[0-9]{2}", value))
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ValueError(_FORMAT) from None


def _minute(value):
    _require(re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value))
    return int(value[:2]) * 60 + int(value[3:])


def _symbol(value):
    return type(value) is str and re.fullmatch("[0-9]{6}", value)


def _hours(event):
    if event and event["event"] == "special":
        return event["start"], event["end"]
    return _OPEN, _CLOSE


def _seal(events):
    """Validate the entire file, even rows outside the selected universe."""
    _require(type(events) is list and len(events) <= MAX_EVENTS)
    market, actions = {}, set()
    for row in events:
        _require(type(row) is dict and row.keys() == set(FIELDS)
                 and all(type(value) is str for value in row.values()))
        day, code, kind, start, end, at, source = (row[k] for k in FIELDS)
        weekday = _day(day).weekday() < 5
        _require(len(at) == 16 and at[10] == "T")
        _day(at[:10])
        _minute(at[11:])
        _require(re.fullmatch(r"[A-Za-z0-9가-힣][A-Za-z0-9가-힣._-]{0,63}", source))
        if kind in _MARKET:
            _require(code == "*" and (weekday or kind == "closed"))
            _require(day not in market, _CONFLICT)
            market[day] = row
        elif kind == "halt":
            _require(_symbol(code) and weekday)
        else:
            _require(_symbol(code) and kind in _ACTIONS)
            key = (day, code, kind)
            _require(key not in actions, _CONFLICT)
            actions.add(key)
        if kind == "special" or (kind == "halt" and (start or end)):
            _require(_minute(start) < _minute(end))
        else:
            _require(not start and not end)

    ordered = sorted(events, key=itemgetter(*FIELDS))
    last_end = {}
    for row in ordered:
        if row["event"] != "halt":
            continue
        key = row["date"], row["symbol"]
        session = market.get(row["date"])
        _require(not session or session["event"] != "closed", _CONFLICT)
        start, end = _hours(session)
        _require(last_end.get(key, start) <= (row["start"] or start)
                 and (row["end"] or end) <= end, _CONFLICT)
        last_end[key] = row["end"] or end

    result = dict(version=VERSION, events=ordered)
    data = json.dumps(result, sort_keys=True, separators=(",", ":")).encode()
    return dict(result, digest=sha256(data).hexdigest())


def parse_csv(text):
    """UTF-8 text with optional BOM. Only an explicit empty string means no file."""
    _require(type(text) is str and len(text) <= 2 * 1024**2)
    if text == "":
        return _seal([])
    text = text.removeprefix("\ufeff")
    _require(text.count("\n") <= MAX_EVENTS + 1 and not re.search(
        r"[\x00-\x09\x0b\x0c\x0e-\x1f\x7f-\x9f\u2028\u2029]|\r(?!\n)", text))
    records = csv.reader(text.splitlines(keepends=True), strict=True)
    events = []
    try:
        _require(next(records, None) == list(FIELDS))
        for values in records:
            _require(len(values) == len(FIELDS) and len(events) < MAX_EVENTS)
            events.append(dict(zip(FIELDS, values)))
    except csv.Error:
        raise ValueError(_FORMAT) from None
    _require(events)
    return _seal(events)


def check(calendar):
    """Require canonical order and revalidate data, not just its digest."""
    _require(type(calendar) is dict and set(calendar) == {"version", "events", "digest"}
             and calendar == _seal(calendar["events"]), _DAMAGED)


def plan(calendar, *, symbols, start, end):
    """Select common sessions. Exclusions and uncertainty remain visible.

    Callers must reject blocked plans before using sessions. Market coverage
    is not a claim that the supplied issuer event history is exhaustive.
    """
    if calendar is None:
        calendar = parse_csv("")
    check(calendar)
    first, last = _day(start), _day(end)
    _require(0 <= (last - first).days < 8192 and type(symbols) in (tuple, list)
             and 1 <= len(symbols) <= 6 and all(_symbol(s) for s in symbols)
             and len(set(symbols)) == len(symbols))
    by_date = {}
    for row in calendar["events"]:
        if start <= row["date"] <= end and (row["symbol"] == "*" or row["symbol"] in symbols):
            by_date.setdefault(row["date"], []).append(row)

    result = dict(sessions=[], closed_dates=[], special_dates=[], halt_dates=[],
                  action_dates=[], unknown_dates=[], weekends=[], unsupported_dates=[],
                  late_dates=[], details=[], blocked=False, reason="")
    for ordinal in range(first.toordinal(), last.toordinal() + 1):
        current = date.fromordinal(ordinal)
        day = current.isoformat()
        events = by_date.get(day, ())
        market = next((r for r in events if r["symbol"] == "*"), None)
        opening, closing = _hours(market)
        # A delayed opening cannot give the researcher an extra hour of hindsight.
        cutoff = day + "T" + min(opening, _OPEN)
        for row in events:
            result["details"].append(dict(row, pre_open=row["known_at"] < cutoff))
        late = any(r["known_at"] >= cutoff for r in events)
        action = any(r["event"] in _ACTIONS for r in events)
        halt = any(r["event"] == "halt" for r in events)
        if late:
            result["late_dates"].append(day)
        if action:
            result["action_dates"].append(day)
        if halt:
            result["halt_dates"].append(day)
        if current.weekday() >= 5:
            result["weekends"].append(day)
            continue
        known = bool(market and market["known_at"] < cutoff)
        if not known:
            result["unknown_dates"].append(day)
        if market and market["event"] == "closed":
            result["closed_dates"].append(day)
            continue
        if market and market["event"] == "special":
            result["special_dates"].append(day)
            a, b = _minute(opening), _minute(closing)
            # The G store cannot represent an extended session. Never truncate it.
            if opening < _OPEN or closing > _CLOSE or a % 5 or b % 5 or b - a < 55:
                result["unsupported_dates"].append(day)
                continue
        if not (halt or action or late):
            result["sessions"].append(dict(date=day, start=opening, end=closing, known=known))

    reasons = []
    if result["action_dates"]:
        reasons.append(f'권리변동일({result["action_dates"][0]} 등)을 제외하고 원주가 평가 기간을 전후로 나누세요.')
    if result["late_dates"]:
        reasons.append(f'개장 전에 알 수 없던 일정({result["late_dates"][0]} 등)이 있어 해당 기간을 평가할 수 없습니다.')
    result.update(blocked=bool(reasons), reason=" ".join(reasons))
    return result
