"""Offline synthetic sessions and chronological walk-forward splits.

Indices are half-open trading-day offsets. The artificial calendar skips weekends
only. Each short session has 15 minutes of warm-up, eight decisions and one last
valuation frame. There is no exchange calendar, external data or order endpoint.
"""
from datetime import datetime, timedelta
from hashlib import sha256
import json
from random import Random
import re
from threading import Lock

from app.argos_modules import load
from app.argos_timing import KST, moment, schedule


VERSION = "argos.walk.v1"
MAX_DAYS = 1260
MAX_SEED = 2**31-1
DECISIONS = 8
_START = datetime(2022, 1, 3, 9, tzinfo=KST)
_INITIAL = {"980001": 48_000, "980002": 82_000, "980003": 149_000}
_PERIOD = timedelta(minutes=5)
_MINUTE = timedelta(minutes=1)
_CLOCK = dict(wait_ms=100, compute_ms=80, submit_ms=70)
_SPLIT = "학습·검증·평가·공백·최종 기간을 확인하세요."
_SEALED = "최종 구간은 이전 평가와 설정 확정 후 한 번만 열 수 있습니다."
_TAPE = "합성 시세의 거래일·마감·가격·수신 순번을 확인하세요."
_baseline = load("investment.baseline")


def _check(ok, reason=_TAPE):
    if not ok:
        raise ValueError(reason)


def _encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _id(value):
    return sha256(_encode(value)).hexdigest()


def _days(n, minimum=1):
    return type(n) is int and minimum <= n <= MAX_DAYS


def folds(*, days, train_days, validation_days, test_days, gap_days, holdout_days, window):
    """Create non-overlapping OOS tests. Gaps precede validation and each test.

    A rolling training span stays fixed, an expanding one starts at offset 0.
    Later folds may learn from *past* tests. A last short test is retained so
    every pre-holdout OOS day contributes once, including a partial last month.
    """
    _check(all(_days(n) for n in (days, train_days, validation_days, test_days, holdout_days))
           and _days(gap_days, 0) and window in ("rolling", "expanding"), _SPLIT)
    first = train_days + validation_days + 2*gap_days
    stop = days - holdout_days
    _check(first + test_days <= stop, _SPLIT)

    def split(start, end):
        validation_end = start - gap_days
        validation_start = validation_end - validation_days
        train_end = validation_start - gap_days
        train_start = 0 if window == "expanding" else train_end - train_days
        return dict(train=[train_start, train_end], validation=[validation_start, validation_end],
                    test=[start, end])

    config = dict(days=days, train_days=train_days, validation_days=validation_days,
                  test_days=test_days, gap_days=gap_days, holdout_days=holdout_days, window=window)
    periods = [split(i, min(i+test_days, stop)) for i in range(first, stop, test_days)]
    plan = dict(version=VERSION, config=config, folds=periods, final=split(stop, days),
                oos_days=stop-first)
    return dict(plan, plan_id=_id(plan))


def verify(plan):
    """Reconstruct all boundaries from the registration, including both purge gaps."""
    try:
        _check(_encode(plan) == _encode(folds(**plan["config"])), _SPLIT)
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(_SPLIT) from exc
    return True


def _move(price, bps):
    return max(1, (price*(10_000+bps)+5_000)//10_000)


def _stamp(when):
    return dict(occurred=when.isoformat(),
                collected=(when+timedelta(milliseconds=20)).isoformat(),
                available=(when+timedelta(milliseconds=50)).isoformat())


def _bar(code, day, clock, seq, opening, high, low, close, volume):
    return dict(id=f"{day}-{seq}", symbol=code, day=day, kind="bar", confirmed=True,
                market="KRX", ingest_seq=seq, open=opening, high=high, low=low,
                close=close, volume=volume, **clock)


def session_start(index):
    """Map a synthetic split index to its date without generating any prices."""
    week, weekday = divmod(index, 5)
    return _START + timedelta(days=week*7 + weekday)


def _session(index, prices, seed):
    """Advance the tape in receipt order. A print belongs to the next minute's open."""
    start = session_start(index)
    date = start.date().isoformat()
    rng = Random(f"{VERSION}/{seed}/{date}")
    common_gap = rng.randint(-60, 60)
    for code in prices:
        prices[code] = _move(prices[code], common_gap + rng.randint(-85, 85))
    frames, bars = [], {code: [] for code in prices}
    for block in range(3 + DECISIONS):
        begin = start + block*_PERIOD
        seq = index*10_000 + block*100
        minutes = {code: [] for code in prices}
        drift = rng.randint(-12, 12)
        volatility = rng.choice((16, 22, 34, 48, 66))
        for minute in range(1, 6):
            close_clock = _stamp(begin + minute*_MINUTE)
            shock = drift + rng.randint(-16, 16)
            for offset, code in enumerate(prices, 1):
                opening = _move(prices[code], rng.randint(-4, 4))
                volume = rng.randint(40, 180)
                if minute == 1 and frames:
                    when = begin + timedelta(seconds=offset)
                    frames[-1]["ticks"].append(dict(
                        id=f"{date}-{seq+offset}", symbol=code, market="KRX", day=date, kind="tick",
                        source="stream", seq=seq+offset, ingest_seq=seq+offset, price=opening,
                        volume=rng.randint(12, 30), **_stamp(when)))
                change = shock + rng.randint(-volatility, volatility)
                if rng.randrange(500) == 0:
                    change += rng.choice((-220, 220))
                price = prices[code] = _move(opening, change)
                high = _move(max(opening, price), rng.randint(0, 12))
                low = _move(min(opening, price), -rng.randint(0, 12))
                minutes[code].append(_bar(code, date, close_clock, seq+minute*10+offset,
                                          opening, high, low, price, volume))
        for offset, (code, block_minutes) in enumerate(minutes.items(), 1):
            bars[code].append(_bar(code, date, close_clock, seq+60+offset,
                                   block_minutes[0]["open"], max(m["high"] for m in block_minutes),
                                   min(m["low"] for m in block_minutes), prices[code],
                                   sum(m["volume"] for m in block_minutes)))
        if block < 2:
            continue
        at = (begin + _PERIOD).isoformat()
        clocks = schedule(at, dict(_CLOCK, cutoff_seq=seq+60+len(prices)))
        views = {code: dict(symbol=code, ready=True, reason="", at=at,
                            input_cutoff=clocks["input_cutoff"], cutoff_seq=clocks["cutoff_seq"],
                            bars=[b.copy() for b in bars[code][-3:]], minutes=minutes[code][-3:])
                 for code in prices}
        # No tick in the following five minutes has been generated at this point.
        frames.append(dict(at=at, **clocks, views=views, candidates=_baseline.rank(views, 2), ticks=[]))
    return frames


def _stream(seed):
    prices = _INITIAL.copy()
    for index in range(MAX_DAYS):
        yield _session(index, prices, seed)


def dataset(days, seed):
    """Materialize a synthetic prefix. Use Sealed for a registered final evaluation."""
    _check(_days(days) and type(seed) is int and 0 <= seed <= MAX_SEED)
    stream = _stream(seed)
    return [next(stream) for _ in range(days)]


def fingerprint(sessions):
    """Hash only this chronological span. Neither later prices nor run length enter it."""
    _check(isinstance(sessions, (list, tuple)) and _days(len(sessions)))
    return _id([VERSION, [_id(day) for day in sessions]])


def _verify_frame(frame, previous, at):
    """Audit decision inputs independently of subsequent prices and session returns."""
    _check(frame.keys() == {"at", "input_cutoff", "decision_at", "order_at", "cutoff_seq",
                            "views", "candidates", "ticks"})
    cutoff = moment(frame["input_cutoff"])
    seq = frame["cutoff_seq"]
    _check(frame["at"] == at.isoformat() and type(seq) is int
           and at <= cutoff <= moment(frame["decision_at"]) <= moment(frame["order_at"]) < at+_PERIOD)
    views = frame["views"]
    _check(views.keys() == _INITIAL.keys() and _baseline.rank(views, 2) == frame["candidates"])
    for code, view in views.items():
        _check(view.keys() == {"symbol", "ready", "reason", "at", "input_cutoff", "cutoff_seq",
                               "bars", "minutes"} and view["symbol"] == code and view["ready"] is True
               and all(frame[k] == view[k] for k in ("at", "input_cutoff", "cutoff_seq")))
        for name, step in (("bars", _PERIOD), ("minutes", _MINUTE)):
            _check(len(view[name]) == 3)
            for n, bar in enumerate(view[name]):
                _check(bar.keys() == {"id", "symbol", "day", "kind", "confirmed", "market", "ingest_seq",
                                      "open", "high", "low", "close", "volume",
                                      "occurred", "collected", "available"}
                       and bar["symbol"] == code and bar["kind"] == "bar" and bar["confirmed"] is True
                       and bar["market"] == "KRX" and bar["day"] == frame["at"][:10]
                       and type(bar["ingest_seq"]) is int and 0 < bar["ingest_seq"] <= seq
                       and at - step*(2-n) == moment(bar["occurred"]) <= moment(bar["collected"])
                       <= moment(bar["available"]) <= cutoff
                       and all(type(bar[k]) is int and bar[k] > 0
                               for k in ("open", "high", "low", "close", "volume"))
                       and bar["low"] <= min(bar["open"], bar["close"])
                       <= max(bar["open"], bar["close"]) <= bar["high"])
        current, minutes = view["bars"][-1], view["minutes"]
        _check(current["close"] == minutes[-1]["close"] and current["low"] <= min(b["low"] for b in minutes)
               and current["high"] >= max(b["high"] for b in minutes)
               and current["volume"] >= sum(b["volume"] for b in minutes))
        if previous:
            _check(view["bars"][:2] == previous["views"][code]["bars"][1:])
    if previous:
        ticks = previous["ticks"]
        _check(len(ticks) == len(views) and {t["symbol"] for t in ticks} == views.keys())
        received = previous["cutoff_seq"]
        for tick in ticks:
            bar = views[tick["symbol"]]["bars"][-1]
            _check(tick["kind"] == "tick" and tick["market"] == "KRX" and tick["source"] == "stream"
                   and tick["day"] == frame["at"][:10] and tick["price"] == bar["open"]
                   and 0 < tick["volume"] <= bar["volume"]
                   and moment(previous["order_at"]) < moment(tick["occurred"]) <= moment(tick["collected"])
                   <= moment(tick["available"]) < at
                   and received < tick["ingest_seq"] == tick["seq"] <= seq)
            received = tick["ingest_seq"]


def verify_sessions(sessions, expected_id=None):
    """Check a continuous synthetic span. Optionally compare its registered fingerprint."""
    _check(isinstance(sessions, (list, tuple)) and _days(len(sessions)))
    try:
        previous = None
        for day in sessions:
            start = moment(day[0]["at"])
            _check(len(day) == DECISIONS+1 and not day[-1]["ticks"] and start.weekday() < 5
                   and start >= _START and start.time().isoformat() == "09:15:00")
            if previous:
                _check(start == previous + timedelta(days=3 if previous.weekday() == 4 else 1))
            for i, frame in enumerate(day):
                _verify_frame(frame, day[i-1] if i else None, start+i*_PERIOD)
            previous = start
        _check(expected_id is None or fingerprint(sessions) == expected_id)
    except (KeyError, IndexError, AttributeError, TypeError, ValueError, OverflowError) as exc:
        raise ValueError(_TAPE) from exc
    return True


class Sealed:
    """Generate only the requested prefix and open the final span once per registered run.

    This guards the offline workflow against accidental look-ahead. The caller
    owns persistent registration, model selection and audit across process restarts.
    """
    def __init__(self, plan, seed):
        verify(plan)
        _check(type(seed) is int and 0 <= seed <= MAX_SEED)
        self._limit, self._days = plan["final"]["test"]
        self._required = set(range(plan["folds"][0]["test"][0], self._limit))
        for name in ("train", "validation"):
            self._required.update(range(*plan["final"][name]))
        self._stream = _stream(seed)
        self._encoded, self._hashes = [], []
        self._selection = None
        self._lock = Lock()

    @property
    def selection_id(self):
        return self._selection

    def _check_span(self, span, limit):
        _check(isinstance(span, (tuple, list)) and len(span) == 2
               and all(type(n) is int for n in span) and 0 <= span[0] < span[1] <= limit, _SEALED)
        return span

    def _ensure(self, end):
        while len(self._hashes) < end:
            data = _encode(next(self._stream))
            self._encoded.append(data)
            self._hashes.append(sha256(data).hexdigest())

    def replay_prefix(self):
        """Rebuild the complete pre-holdout tape for checking a saved selection in a fresh worker."""
        with self._lock:
            _check(self._selection is None, _SEALED)
            self._ensure(self._limit)
            self._required.clear()

    def read(self, span):
        """Return detached sessions. Mutating a training view never changes a later fold."""
        with self._lock:
            _check(self._selection is None, _SEALED)
            lo, hi = self._check_span(span, self._limit)
            self._ensure(hi)
            self._required.difference_update(range(lo, hi))
            return [json.loads(data) for data in self._encoded[lo:hi]]

    def fingerprint(self, span):
        with self._lock:
            lo, hi = self._check_span(span, self._days if self._selection else self._limit)
            self._ensure(hi)
            return _id([VERSION, self._hashes[lo:hi]])

    def open_final(self, selection_id):
        """Bind the selected configuration and return the holdout to the evaluator exactly once."""
        with self._lock:
            _check(self._selection is None and not self._required and type(selection_id) is str
                   and re.fullmatch("[0-9a-f]{64}", selection_id), _SEALED)
            self._selection = selection_id
            self._ensure(self._days)
            days = [json.loads(data) for data in self._encoded[self._limit:]]
            self._encoded.clear()
            self._stream.close()
            return days
