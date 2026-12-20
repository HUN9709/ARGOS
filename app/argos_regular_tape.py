"""Regular and special sessions for offline, point-in-time minute research.

Day identifiers commit to the raw OHLCV panel, calendar window, cadence and
execution policy. Derived bars, candidates and proxies are rebuilt on replay.
The compact form keeps only raw panels until a sealed span is requested.
"""
from datetime import datetime, timedelta
from functools import lru_cache

from app import argos_calendar as cal
from app import argos_history_tape as history
from app import argos_liquidity as liquidity
from app.argos_history_tape import DEMO_SYMBOLS, _check
from app.argos_timing import KST


VERSION = "argos.regular_tape.v1"
EXECUTION = liquidity.EXECUTION
INTERVALS = (1, 5, 15, 30)
ASSUMPTIONS = (
    "한국 시각 기준 모든 종목의 원주가 1분봉을 사용합니다. 390분이 완전한 날은 별도 15:30 행을 사용하지 않습니다.",
    "전 종목이 09:00~15:19 분봉과 15:30 단일 종가만 제공하면 15:20부터 주문·체결 없이 직전 가격을 유지하고 15:30에 종가로 평가합니다.",
    "마감 시점부터 판단 주기를 역산합니다. 최초 15분 이상은 관측하고 마지막 시점은 평가에 씁니다.",
    "각 판단 시점에 마감한 최근 15분을 5분씩 집계합니다. 분봉의 수신 시각은 봉 마감으로 가정합니다.",
    "판단 뒤 매 분봉 마감 시 종가와 거래량으로 분할 체결을 추정합니다. 실제 틱·호가·수신 지연은 미확인입니다.",
)
_DAMAGED = "정규장 분봉·운영 시간·주기·체결 가정 또는 날짜별 지문이 일치하지 않습니다."
_STANDARD = ("09:00", "15:30")
_CONTINUOUS = 380
_AUCTION = 10


def _interval(value):
    _check(type(value) is int and value in INTERVALS, "판단 간격은 1·5·15·30분 중 선택하세요.")
    return value


@lru_cache(maxsize=128)
def _times(start, end):
    first, last = cal._minute(start), cal._minute(end)
    _check(540 <= first < last <= 930 and last-first >= 55 and first % 5 == last % 5 == 0, _DAMAGED)
    return tuple(f"{i//60:02d}:{i%60:02d}" for i in range(first, last))


@lru_cache(maxsize=128)
def _window(start, end):
    slots = frozenset(_times(start, end))
    return slots | {end} if (start, end) == _STANDARD else slots


def _auction_shape(window, panel, codes):
    """Recognize only a common, complete continuous panel and one closing print."""
    if (window["start"], window["end"]) != _STANDARD:
        return False
    expected = _window("09:00", "15:20") | {"15:30"}
    return all(code in panel and panel[code].keys() == expected
               and panel[code]["15:30"][1] == panel[code]["15:30"][2] for code in codes)


def _marks(rows):
    """Retain a closing print at its actual availability, never in an earlier bar."""
    _check(len(rows) == _CONTINUOUS+1 and rows[-1][1] == rows[-1][2], _DAMAGED)
    prior = rows[-2][3]
    carry = [(prior, prior, prior, prior, 0)]*(_AUCTION-1)
    return [*rows[:-1], *carry, rows[-1]]


def demo_rows(days=24, seed=46):
    """A deterministic weekday-only example with 390 one-minute bars per symbol."""
    return history._demo_rows(days, seed, VERSION, _times("09:00", "15:30"))


def _offsets(length, interval):
    # Anchoring at the close avoids a short, mislabeled final observation.
    first = 15 + (length-15) % interval
    return range(first, length+1, interval)


def _aggregate(code, rank, day, stamps, rows, end):
    block = rows[end-5:end]
    volume = sum(r[4] for r in block)
    _check(volume <= history._MAX)
    values = (block[0][0], max(r[1] for r in block), min(r[2] for r in block), block[-1][3], volume)
    return history._bar(code, day, stamps[end], end*100+20+rank, "5m", values)


def _check_volumes(rows, interval):
    # Compact registration must reject the same overflowing 5m volume as replay.
    if any(row[4] > history._MAX//5 for row in rows):
        for offset in _offsets(len(rows), interval):
            for end in (offset-10, offset-5, offset):
                _check(sum(row[4] for row in rows[end-5:end]) <= history._MAX)


def _session(window, panel, interval, settings):
    day = window["date"]
    length = len(_times(window["start"], window["end"]))
    start = datetime.fromisoformat(day+"T"+window["start"]).replace(tzinfo=KST)
    stamps = [(start + timedelta(minutes=i)).isoformat() for i in range(length+1)]
    codes = sorted(panel)
    auction = (window["start"], window["end"]) == _STANDARD and len(panel[codes[0]]) == _CONTINUOUS+1
    if auction:
        panel = {code: _marks(rows) for code, rows in panel.items()}
    _check(all(len(rows) == length for rows in panel.values()), _DAMAGED)
    offsets = _offsets(length, interval)
    # At a shared timestamp, settle slices first, then 1m bars, then 5m bars.
    minutes = {code: [history._bar(code, day, stamps[i], i*100+10+rank, "1m", values)
                      for i, values in enumerate(panel[code], 1)] for rank, code in enumerate(codes, 1)}
    if auction:
        for series in minutes.values():
            for bar in series[_CONTINUOUS:-1]:
                bar.update(observed=False, price_basis="carry", time_basis="valuation_only")
            series[-1].update(observed=True, price_basis="closing_auction", time_basis="closing_auction")
    frames = []
    for offset in offsets:
        at, seq = stamps[offset], offset*100+20+len(codes)
        marking = auction and offset >= _CONTINUOUS
        views = {}
        for rank, code in enumerate(codes, 1):
            bars = [_aggregate(code, rank, day, stamps, panel[code], i)
                    for i in (offset-10, offset-5, offset)]
            # Retain every source minute for independent replay. The model needs
            # at least three consecutive closes even for a one-minute cadence.
            begin = 0 if not frames else offset-max(interval, 3)
            views[code] = dict(symbol=code, at=at, input_cutoff=at, cutoff_seq=seq,
                               data_version=VERSION, interval_minutes=interval,
                               ready=True, reason="", bars=bars, minutes=minutes[code][begin:offset])
            if marking:
                views[code]["auction"] = True
                for bar in bars:
                    if bar["occurred"] > stamps[_CONTINUOUS]:
                        bar.update(observed=False, time_basis="valuation_only",
                                   price_basis="closing_auction" if bar["occurred"] == stamps[-1] else "carry")
        frames.append(dict(at=at, input_cutoff=at, cutoff_seq=seq, decision_at=at, order_at=at,
                           views=views, candidates=[] if marking else history._baseline.rank(views, 2),
                           ticks=[], data_version=VERSION,
                           interval_minutes=interval, window=window.copy(), liquidity=settings.copy(),
                           execution=EXECUTION, live=False))
        if marking:
            frames[-1]["auction"] = True
    # Only the execution adapter sees future minutes. Never pass its output to
    # the ranking function or include its volume in a decision's feature window.
    for offset, frame in zip(offsets, frames[:-1]):
        until = min(offset+interval, _CONTINUOUS) if auction else offset+interval
        if offset >= until:
            break
        for rank, code in enumerate(codes, 1):
            frame["ticks"].extend(liquidity.proxies(code, day, stamps, offset, until,
                                                    rank, panel[code], settings))
    return frames


def _bundle(ids):
    return history._id([VERSION, ids])


def _daily(window, panel, interval, settings):
    return history._id([VERSION, EXECUTION, window, interval, settings, panel])


def prepare(rows, *, symbols, start, end, interval_minutes=5, calendar=None, execution=None, compact=False):
    """Inspect common exchange sessions without filling gaps or replacing source prices."""
    codes = history._symbols(symbols)
    interval = _interval(interval_minutes)
    settings = liquidity.settings(execution)
    _check(type(compact) is bool and 0 <= (history._date(end)-history._date(start)).days <= 3660)
    if calendar is None:
        calendar = cal.parse_csv("")
    schedule = cal.plan(calendar, symbols=codes, start=start, end=end)
    _check(not schedule["blocked"], schedule["reason"])
    slots = {s["date"]: _window(s["start"], s["end"]) for s in schedule["sessions"]}
    panels = history._collect(rows, codes, start, end, windows=slots)
    info = {key: value for key, value in schedule.items() if key != "sessions"}
    info.update(missing_dates=[], incomplete_dates=[], missing=[], missing_minutes=0,
                absent_minutes=0, zero_volume_minutes=0, decisions=0, auction_dates=[], valuation_only_steps=0)
    sessions, dates, windows, ids = [], [], [], []
    for window in schedule["sessions"]:
        day = window["date"]
        times = _times(window["start"], window["end"])
        if day not in panels:
            info["missing_dates"].append(day)
            info["absent_minutes"] += len(times)*len(codes)
            continue
        panel = panels.pop(day)
        length = len(times)
        auction = _auction_shape(window, panel, codes)
        if auction:
            times = times[:_CONTINUOUS]+("15:30",)
            info["auction_dates"].append(day)
            info["valuation_only_steps"] += _AUCTION//interval
        missing = []
        for code in codes:
            minutes = panel.get(code, {})
            absent = [stamp for stamp in times if stamp not in minutes]
            if absent:
                missing.append(dict(date=day, symbol=code, minutes=absent))
                info["missing_minutes"] += len(absent)
        if missing:
            info["incomplete_dates"].append(day)
            info["missing"].extend(missing)
            continue
        _check(len(dates) < history.walk.MAX_DAYS, "공통 관측일은 최대 1,260일입니다.")
        ordered = {code: [panel[code][stamp] for stamp in times] for code in codes}
        for values in ordered.values():
            if compact:
                _check_volumes(_marks(values) if auction else values, interval)
            info["zero_volume_minutes"] += sum(row[4] == 0 for row in values)
        info["decisions"] += len(_offsets(length, interval))-1-(_AUCTION//interval if auction else 0)
        dates.append(day)
        windows.append(window)
        ids.append(_daily(window, ordered, interval, settings))
        sessions.append(ordered if compact else _session(window, ordered, interval, settings))
    info["usable_days"] = len(dates)
    if not dates:
        info["reason"] = "모든 종목에 개장부터 마감 직전까지 원주가 1분봉이 있는 날이 없습니다."
    return dict(version=VERSION, symbols=codes, start=start, end=end, sessions=sessions, dates=dates,
                interval_minutes=interval, windows=windows, calendar=calendar, liquidity=settings,
                day_digests=ids, digest=_bundle(ids), diagnostics=info, execution=EXECUTION,
                assumptions=list(ASSUMPTIONS), compact=compact, order_enabled=False, external_requests=0)


def _unpack(frames):
    first = frames[0]
    window = first["window"]
    day = window["date"]
    _check(window.keys() == {"date", "start", "end", "known"} and type(window["known"]) is bool
           and (window["known"] or (window["start"], window["end"]) == ("09:00", "15:30"))
           and history._date(day).weekday() < 5)
    interval = _interval(first["interval_minutes"])
    settings = liquidity.settings(first["liquidity"])
    length = len(_times(window["start"], window["end"]))
    _check(len(frames) == len(_offsets(length, interval)))
    codes = history._symbols(list(first["views"]))
    panel = {}
    for code in codes:
        # Consecutive 1m decisions share the previous two 1m bars.
        values = [history._values(r) for r in first["views"][code]["minutes"]]
        for frame in frames[1:]:
            values.extend(history._values(r) for r in frame["views"][code]["minutes"][-interval:])
        _check(len(values) == length)
        if frames[-1].get("auction"):
            _check((window["start"], window["end"]) == _STANDARD)
            raw = values[:_CONTINUOUS]+values[-1:]
            _check(_marks(raw) == values)
            values = raw
        panel[code] = values
    return window, panel, interval, settings


def _inspect(days, replay):
    _check(isinstance(days, (tuple, list)) and len(days) <= history.walk.MAX_DAYS
           and (days or not replay), _DAMAGED)
    try:
        ids, previous, policy = [], "", None
        for frames in days:
            window, panel, interval, settings = _unpack(frames)
            current = (list(panel), interval, settings)
            _check(previous < window["date"] and (policy is None or current == policy))
            previous, policy = window["date"], current
            if replay:
                rebuilt = _session(window, panel, interval, settings)
                _check(history._encode(frames) == history._encode(rebuilt))
            ids.append(_daily(window, panel, interval, settings))
        return _bundle(ids)
    except (KeyError, IndexError, AttributeError, TypeError, ValueError, OverflowError) as exc:
        raise ValueError(_DAMAGED) from exc


def fingerprint(days):
    """Identify the raw daily inputs and settings of an expanded span."""
    return _inspect(days, False)


def verify_sessions(days, expected_id=None):
    """Rebuild features, ranking, execution and timestamps from raw minutes."""
    actual = _inspect(days, True)
    _check(expected_id is None or expected_id == actual, _DAMAGED)
    return True


class Sealed(history.Sealed):
    """Use G's holdout rules. A compact worker materializes only the requested span."""
    _version = VERSION
    _execution = EXECUTION
    _bundle = staticmethod(_bundle)
    _verify = staticmethod(verify_sessions)
    _batch = 2

    def __init__(self, plan, tape):
        super().__init__(plan, tape)
        try:
            self._compact = tape["compact"]
            self._interval = _interval(tape["interval_minutes"])
            self._settings = liquidity.settings(tape["liquidity"])
            schedule = cal.plan(tape["calendar"], symbols=self._symbols, start=tape["start"], end=tape["end"])
            by_day = {s["date"]:s for s in schedule["sessions"]}
            self._windows = tuple(by_day[day] for day in self._dates)
            _check(type(self._compact) is bool and not schedule["blocked"]
                   and history._encode(self._windows) == history._encode(tape["windows"]))
        except (KeyError, ValueError, TypeError) as exc:
            raise ValueError(_DAMAGED) from exc

    def _copy(self, lo, hi):
        result = []
        for i in range(lo, hi):
            window, data = self._windows[i], self._sessions[i]
            if self._compact:
                panel = data
            else:
                verify_sessions([data], _bundle([self._ids[i]]))
                panel = _unpack(data)[1]
            _check(type(panel) is dict and panel.keys() == set(self._symbols)
                   and _daily(window, panel, self._interval, self._settings) == self._ids[i], _DAMAGED)
            result.append(_session(window, panel, self._interval, self._settings))
        return result
