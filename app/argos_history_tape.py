"""Offline historical minute bars for ARGOS walk-forward research.

Input times are KST interval starts. Only full 09:00–09:54 panels enter a
session. The replay has no original tick times, receipt sequence or order book.
The fixed one-share execution proxy is not evidence of any live transaction.
"""
from datetime import date, datetime, timedelta
from hashlib import sha256
import json
from random import Random
import re
from threading import Lock

from app import argos_walk as walk
from app.argos_modules import load
from app.argos_timing import KST


VERSION = "argos.history_tape.v1"
EXECUTION = "minute_open_proxy"
DEMO_SYMBOLS = ("980001", "980002", "980003")
MAX_ROWS = 1_000_000
ASSUMPTIONS = (
    "분봉 시각은 한국 시간 기준 시작 시각입니다. 봉 마감 시 이용 가능하다고 가정합니다.",
    "판단 1분 뒤 시작하는 봉의 시가를 해당 봉이 끝난 뒤 확인합니다. 거래량이 없으면 체결하지 않습니다.",
    "체결 수량은 판단·종목별 최대 1주로 가정합니다. 실제 틱, 호가 잔량, 수신 지연은 확인되지 않습니다.",
    "모든 대상 종목의 09시 첫 55개 분봉이 있는 날만 사용합니다. 전량 누락 평일의 휴장 여부는 미확인입니다.",
)
_VALUES = ("open", "high", "low", "close", "volume")
_FIELDS = {"symbol", "date", "time", "interval", *_VALUES}
_TIMES = tuple(f"09:{i:02}" for i in range(55))
_WINDOW = frozenset(_TIMES)
_MAX = 2**53-1
_BAD = "저장된 1분봉의 종목·날짜·시각·가격·거래량을 확인하세요."
_DAMAGED = "저장 시세의 기간·가격·마감 시점 또는 지문이 일치하지 않습니다."
_BLOCKED = "최종 기간은 설정을 고정한 뒤 전체 자료로 한 번만 열 수 있습니다."
_baseline = load("investment.baseline")


def _check(ok, reason=_BAD):
    if not ok:
        raise ValueError(reason)


def _encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _id(value):
    return sha256(_encode(value)).hexdigest()


def _date(text):
    _check(type(text) is str and re.fullmatch("[0-9]{4}-[0-9]{2}-[0-9]{2}", text))
    return date.fromisoformat(text)


def _symbol(code):
    _check(type(code) is str and re.fullmatch("[0-9]{6}", code))
    return code


def _symbols(codes):
    _check(isinstance(codes, (list, tuple)) and 1 <= len(codes) <= 6)
    _check(len({_symbol(c) for c in codes}) == len(codes))
    return sorted(codes)


def _values(row):
    values = tuple(row[k] for k in _VALUES)
    opening, high, low, close, volume = values
    _check(all(type(n) is int and 0 <= n <= _MAX for n in values)
           and 0 < low <= min(opening, close) <= max(opening, close) <= high)
    return values


def _collect(rows, symbols, start, end, *, windows=None):
    """Ignore other valid intervals/symbols, never backfill or silently replace duplicates."""
    panels, valid_dates = {}, {}
    _check(hasattr(rows, "__iter__") and not isinstance(rows, (dict, str, bytes)))
    for n, row in enumerate(rows, 1):
        _check(n <= MAX_ROWS and type(row) is dict and row.keys() == _FIELDS)
        code, day, at, interval = _symbol(row["symbol"]), row["date"], row["time"], row["interval"]
        _check(type(day) is str and type(at) is str and interval in ("1m", "5m", "1d"))
        if day not in valid_dates:
            valid_dates[day] = _date(day)
        _check(re.fullmatch("[0-9]{2}:[0-5][0-9]", at)
               and (at == "00:00" if interval == "1d" else "09:00" <= at <= "15:30")
               and (interval != "5m" or int(at[-2:]) % 5 == 0))
        window = _WINDOW if windows is None else windows.get(day, ())
        if (interval != "1m" or code not in symbols or not start <= day <= end
                or at not in window or valid_dates[day].weekday() >= 5):
            continue
        minutes = panels.setdefault(day, {}).setdefault(code, {})
        _check(at not in minutes, "같은 종목과 시각의 1분봉이 중복됐습니다.")
        minutes[at] = _values(row)
    return panels


def _bar(code, day, stamp, seq, interval, prices):
    # Receipt timing is unknown. Use the *end* of the bar as an explicitly
    # assumed availability time. Synthetic ordinals only break ties in replay.
    return dict(kind="bar", symbol=code, market="KRX", day=day, confirmed=True,
                occurred=stamp, collected=stamp, available=stamp, ingest_seq=seq,
                interval=interval, time_basis="assumed_close", **dict(zip(_VALUES, prices)))


def _proxy(code, day, stamps, offset, rank, opening):
    # _frame and ledger._evidence accept only kind=tick/source=stream. These
    # are adapter tags, not provenance. Keep the proxy label even in receipt IDs.
    # The first minute overlaps the decision timestamp. Use the *next* minute,
    # and admit the proxy only at that minute's end. No OHLCV-derived depth.
    seq = (offset + 2)*100 + 30 + rank
    return dict(kind="tick", source="stream", symbol=code, market="KRX", day=day,
                id=f"minute-open-proxy/{day}/{_TIMES[offset+1]}/{code}",
                occurred=stamps[offset+1], collected=stamps[offset+2], available=stamps[offset+2],
                seq=seq, ingest_seq=seq, price=opening, volume=1, execution=EXECUTION,
                observed_tick=False, volume_basis="assumed_one_share")


def _session(day, panel):
    """Build features from closed bars first. Attach execution evidence separately."""
    start = datetime.fromisoformat(day+"T09:00:00").replace(tzinfo=KST)
    stamps = [(start + timedelta(minutes=i)).isoformat() for i in range(56)]
    frames, five, minute = [], {}, {}
    for rank, code in enumerate(sorted(panel), 1):
        rows = panel[code]
        minute[code] = [_bar(code, day, stamps[i], i*100+rank, "1m", price)
                        for i, price in enumerate(rows, 1)]
        five[code] = []
        for i in range(5, 56, 5):
            block = rows[i-5:i]
            total = sum(row[4] for row in block)
            _check(total <= _MAX)
            aggregate = (block[0][0], max(row[1] for row in block), min(row[2] for row in block),
                         block[-1][3], total)
            five[code].append(_bar(code, day, stamps[i], i*100+10+rank, "5m", aggregate))
    for end in range(15, 56, 5):
        at, seq = stamps[end], end*100 + 10 + len(panel)
        views = {}
        for code in five:
            # Preserve all 55 raw minutes exactly once for independent auditing.
            # Q consumes the final three minutes of each visible window.
            views[code] = dict(symbol=code, at=at, input_cutoff=at, cutoff_seq=seq,
                               ready=True, reason="", bars=[b.copy() for b in five[code][end//5-3:end//5]],
                               minutes=minute[code][0 if end == 15 else end-5:end])
        frames.append(dict(at=at, input_cutoff=at, cutoff_seq=seq, decision_at=at, order_at=at,
                           views=views, candidates=_baseline.rank(views, 2), ticks=[],
                           data_version=VERSION, execution=EXECUTION, live=False))
    for offset, frame in zip(range(15, 55, 5), frames[:-1]):
        for rank, code in enumerate(five, 1):
            opening, _, _, _, volume = panel[code][offset+1]
            if volume:
                frame["ticks"].append(_proxy(code, day, stamps, offset, rank, opening))
    return frames


def _bundle(ids):
    return _id([VERSION, ids])


def fingerprint(days):
    """Bind a span to its original bars and replay policy, independently of later sessions."""
    _check(isinstance(days, (list, tuple)) and len(days) <= walk.MAX_DAYS, _DAMAGED)
    return _bundle([_id(day) for day in days])


def prepare(rows, *, symbols, start, end):
    """Return complete common sessions and explicit coverage diagnostics for an inclusive range."""
    codes = _symbols(symbols)
    first, last = _date(start), _date(end)
    _check(0 <= (last-first).days <= 3660, "조회 기간은 시작일부터 10년 이내로 지정하세요.")
    panels = _collect(rows, codes, start, end)
    sessions, dates, ids = [], [], []
    info = dict(missing_dates=[], weekends=[], incomplete_dates=[], missing=[],
                missing_minutes=0, absent_minutes=0, zero_volume_minutes=0)
    for i in range((last-first).days+1):
        current = first + timedelta(days=i)
        day = current.isoformat()
        if current.weekday() >= 5:
            info["weekends"].append(day)
            continue
        if day not in panels:
            info["missing_dates"].append(day)
            info["absent_minutes"] += len(_TIMES)*len(codes)
            continue
        panel = panels.pop(day)
        missing = []
        for code in codes:
            minutes = panel.get(code, {})
            absent = [at for at in _TIMES if at not in minutes]
            if absent:
                missing.append(dict(date=day, symbol=code, minutes=absent))
                info["missing_minutes"] += len(absent)
        if missing:
            info["incomplete_dates"].append(day)
            info["missing"].extend(missing)
            continue
        _check(len(dates) < walk.MAX_DAYS, "공통 관측일은 최대 1,260일입니다.")
        ordered = {code: [panel[code][at] for at in _TIMES] for code in codes}
        info["zero_volume_minutes"] += sum(r[4] == 0 for values in ordered.values() for r in values)
        frames = _session(day, ordered)
        dates.append(day)
        sessions.append(frames)
        ids.append(_id(frames))
    info["usable_days"] = len(dates)
    info["reason"] = "" if dates else "모든 종목에 09:00~09:54의 1분봉 55개가 있는 날이 없습니다."
    return dict(version=VERSION, symbols=codes, start=start, end=end, sessions=sessions, dates=dates,
                day_digests=ids, digest=_bundle(ids), diagnostics=info, execution=EXECUTION,
                assumptions=list(ASSUMPTIONS), order_enabled=False, external_requests=0)


def verify_sessions(days, expected_id=None):
    """Rebuild every view and proxy using only the source minutes and the registered calendar."""
    _check(isinstance(days, (tuple, list)) and 1 <= len(days) <= walk.MAX_DAYS, _DAMAGED)
    try:
        previous, codes, ids = "", None, []
        for frames in days:
            _check(len(frames) == walk.DECISIONS+1)
            day = frames[0]["at"][:10]
            _check(_date(day).weekday() < 5 and previous < day)
            current = _symbols(list(frames[0]["views"]))
            _check(codes is None or codes == current)
            codes, previous = current, day
            panel = {code: [_values(row) for frame in frames for row in frame["views"][code]["minutes"]]
                     for code in codes}
            _check(all(len(values) == 55 for values in panel.values()))
            actual = _id(frames)
            _check(actual == _id(_session(day, panel)))
            ids.append(actual)
        _check(expected_id is None or _bundle(ids) == expected_id)
    except (KeyError, IndexError, AttributeError, TypeError, ValueError, OverflowError) as exc:
        raise ValueError(_DAMAGED) from exc
    return True


class Sealed:
    """Read either a pre-holdout-only worker payload or the whole registered history.

    Slice checks bind each requested span to the original daily fingerprints.
    A prefix worker has no final observations and cannot release the holdout.
    The parent owns persistent registration and approval across process restarts.
    """
    _version = VERSION
    _execution = EXECUTION
    _bundle = staticmethod(_bundle)
    _verify = staticmethod(verify_sessions)
    _batch = 32

    def __init__(self, plan, tape):
        walk.verify(plan)
        self._limit, self._days = plan["final"]["test"]
        self._required = set(range(plan["folds"][0]["test"][0], self._limit))
        for name in ("train", "validation"):
            self._required.update(range(*plan["final"][name]))
        try:
            self._sessions = tuple(tape["sessions"])
            self._ids = tuple(tape["day_digests"])
            self._dates = tuple(tape["dates"])
            self._symbols = _symbols(tape["symbols"])
            _check(tape["version"] == self._version and tape["execution"] == self._execution
                   and tape["order_enabled"] is False and tape["external_requests"] == 0
                   and len(self._sessions) == len(self._dates) == len(self._ids)
                   and len(self._sessions) in (self._limit, self._days)
                   and all(re.fullmatch("[0-9a-f]{64}", key) for key in self._ids)
                   and self._bundle(self._ids) == tape["digest"]
                   and sorted(set(self._dates)) == list(self._dates)
                   and all(_date(day).weekday() < 5 for day in self._dates), _DAMAGED)
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(_DAMAGED) from exc
        self._selection = None
        self._lock = Lock()

    @property
    def selection_id(self):
        return self._selection

    def _span(self, span):
        limit = self._days if self._selection else self._limit
        _check(isinstance(span, (tuple, list)) and len(span) == 2
               and all(type(k) is int for k in span) and 0 <= span[0] < span[1] <= limit, _BLOCKED)
        return span

    def _copy(self, lo, hi):
        result = []
        for i in range(lo, hi):
            session = self._sessions[i]
            data = _encode(session)
            _check(sha256(data).hexdigest() == self._ids[i]
                   and session[0]["at"][:10] == self._dates[i]
                   and sorted(session[0]["views"]) == self._symbols, _DAMAGED)
            result.append(json.loads(data))
        return result

    def read(self, span):
        with self._lock:
            _check(self._selection is None, _BLOCKED)
            lo, hi = self._span(span)
            days = self._copy(lo, hi)
            self._required.difference_update(range(lo, hi))
            return days

    def fingerprint(self, span):
        with self._lock:
            lo, hi = self._span(span)
            return self._bundle(self._ids[lo:hi])

    def replay_prefix(self):
        with self._lock:
            _check(self._selection is None, _BLOCKED)
            # Check the complete prefix in bounded pieces without duplicating the tape.
            for lo in range(0, self._limit, self._batch):
                hi = min(self._limit, lo+self._batch)
                self._verify(self._copy(lo, hi), self._bundle(self._ids[lo:hi]))
            self._required.clear()

    def open_final(self, selection_id):
        with self._lock:
            _check(self._selection is None and not self._required and len(self._sessions) == self._days
                   and type(selection_id) is str and re.fullmatch("[0-9a-f]{64}", selection_id), _BLOCKED)
            self._selection = selection_id
            return self._copy(self._limit, self._days)


def demo_rows(days=84, seed=46):
    """Generate artificial, unadjusted one-minute input rows, without using a provider."""
    return _demo_rows(days, seed, VERSION, _TIMES)


def _demo_rows(days, seed, version, times):
    _check(type(days) is int and 1 <= days <= walk.MAX_DAYS
           and type(seed) is int and 0 <= seed <= walk.MAX_SEED
           and days*len(times)*len(DEMO_SYMBOLS) <= MAX_ROWS)
    rows = []
    prices = dict(zip(DEMO_SYMBOLS, (48_000, 82_000, 149_000)))

    def move(price, bps):
        return max(1, (price*(10_000+bps)+5_000)//10_000)

    for index in range(days):
        week, weekday = divmod(index, 5)
        day = (date(2022, 1, 3)+timedelta(days=week*7+weekday)).isoformat()
        rng = Random(f"{version}/{seed}/{day}")
        for stamp in times:
            gap = 85 if stamp == "09:00" else 4
            common = rng.randint(-24, 24)
            for symbol, price in prices.items():
                opening = move(price, rng.randint(-gap, gap))
                change = common + rng.randint(-48, 48)
                if not rng.randrange(400):
                    change += rng.choice((-220, 220))
                close = prices[symbol] = move(opening, change)
                rows.append(dict(symbol=symbol, date=day, time=stamp, interval="1m",
                                 open=opening, high=move(max(opening, close), rng.randint(0, 8)),
                                 low=move(min(opening, close), -rng.randint(0, 8)),
                                 close=close, volume=rng.randint(40, 180)))
    return rows
