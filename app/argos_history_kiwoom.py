"""Explicit mock-only ka10080 collection. No credentials, storage or orders owned here.

https://openapi.kiwoom.com/m/guide/apiguide/07/ka10080
cntr_tm is the opening timestamp. Use unadjusted KRX prices and a single KST
cutoff for the entire request, even if a new bar closes between symbols.
"""
from contextlib import closing
from datetime import date, timedelta
import json
import re
import ssl
from threading import Event
import time

from app.argos_modules import load


kiwoom = load("data.kiwoom")
KiwoomError = kiwoom.KiwoomError
MAX_SYMBOLS = 20
MAX_PAGES = 1000
MAX_ROWS = 1_000_000
_OPEN, _CLOSE = 9*60, 15*60+30
_INTERVAL = {"1m":1, "5m":5}
_INVALID = "국내주식 종목코드, 시작일과 종료일, 분봉 간격, 최대 페이지 수를 확인하세요."


def _now():
    return kiwoom._now().astimezone(kiwoom._KST)


def _date(value):
    if type(value) is str and re.fullmatch("[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    raise ValueError(_INVALID)


def validate(*, symbols, start, end, interval, max_pages):
    if not (type(symbols) is list and 1 <= len(symbols) <= MAX_SYMBOLS
            and all(kiwoom._valid_symbol(s) for s in symbols) and len(set(symbols)) == len(symbols)
            and type(interval) is str and interval in _INTERVAL
            and type(max_pages) is int and 1 <= max_pages <= MAX_PAGES
            and _date(start) <= _date(end) <= _now().date()):
        raise ValueError(_INVALID)


def _require(ok):
    if not ok:
        raise KiwoomError("response")


def _chart(token, symbol, end, size, cursor):
    """The upstream single-page helper drops headers. Keep its TLS, byte and error boundaries."""
    headers = {"Content-Type":"application/json;charset=UTF-8", "api-id":"ka10080",
               "authorization":"Bearer " + token, "cont-yn":"Y" if cursor else "N", "next-key":cursor}
    payload = dict(stk_cd=symbol, tic_scope=str(size), upd_stkpc_tp="0", base_dt=end.replace("-", ""))
    try:
        with closing(kiwoom.HTTPSConnection("mockapi.kiwoom.com", timeout=kiwoom._TIMEOUT,
                                            context=kiwoom._context())) as conn:
            conn.set_debuglevel(0)
            conn.request("POST", "/api/dostk/chart", json.dumps(payload).encode("ascii"), headers)
            with conn.getresponse() as reply:
                if reply.status == 429:
                    raise KiwoomError("rate")
                if reply.status in (400, 401, 403):
                    try:
                        error = kiwoom._decode(reply.read(kiwoom._MAX_BYTES))
                    except KiwoomError:
                        error = {}
                    kiwoom._reject(error, "response" if reply.status == 400 else "auth")
                if reply.status != 200:
                    raise KiwoomError("network")
                raw = reply.read(kiwoom._MAX_BYTES+1)
                _require(len(raw) <= kiwoom._MAX_BYTES)
                data = kiwoom._decode(raw)
                kiwoom._success(data, "response")
                _require(reply.getheader("api-id") == "ka10080")
                more, key = reply.getheader("cont-yn", "N"), reply.getheader("next-key", "")
                _require((more == "N" and key == "") or
                         (more == "Y" and type(key) is str and re.fullmatch("[!-~]{1,50}", key)
                          and "," not in key))
                bars = data.get("stk_min_pole_chart_qry")
                code = data.get("stk_cd")
                _require(type(bars) is list and (kiwoom._matches(code, symbol) or
                         (not bars and code in (None, ""))) and (bars or not key))
                return bars, key
    except KiwoomError:
        raise
    except ssl.SSLError:
        raise KiwoomError("tls") from None
    except TimeoutError:
        raise KiwoomError("timeout") from None
    except Exception:
        raise KiwoomError("network") from None


def _page(client, symbol, end, size, cursor, cancel):
    """Share the official mock adapter's lock, token refresh and chart pacing."""
    deadline = time.monotonic() + kiwoom._TIMEOUT
    while not cancel.is_set():
        if time.monotonic() >= deadline:
            raise KiwoomError("timeout")
        if not client._rest.acquire(timeout=.1):
            continue
        try:
            if cancel.is_set():
                return None
            client._authorize()
            if cancel.is_set():
                return None
            client._pace("chart")
            if cancel.is_set():
                return None
            return _chart(client._token, symbol, end, size, cursor)
        except KiwoomError as exc:
            if exc.code == "auth":
                client._token = None
            raise
        finally:
            client._rest.release()
    return None


def _bar(raw, symbol, interval):
    _require(type(raw) is dict and kiwoom._matches(raw.get("stk_cd", symbol), symbol))
    stamp = kiwoom._stamp(raw.get("cntr_tm"))
    _require(not stamp.second and not stamp.minute % _INTERVAL[interval])
    op, high, low, close = (kiwoom._number(raw.get(k), positive=True)
                            for k in ("open_pric", "high_pric", "low_pric", "cur_prc"))
    _require(low <= op <= high and low <= close <= high)
    return stamp, dict(symbol=symbol, date=stamp.date().isoformat(), time=stamp.strftime("%H:%M"),
                       interval=interval, open=op, high=high, low=low, close=close,
                       volume=kiwoom._number(raw.get("trde_qty"), signed=False))


def _expected(start, end, size):
    """Conservative weekday grid. No exchange calendar or assumed zero-volume bars."""
    weeks, extra = divmod((end-start).days+1, 7)
    weekdays = weeks*5 + sum((start.weekday()+i) % 7 < 5 for i in range(extra))
    return weekdays*((_CLOSE-_OPEN)//size)


def pages_for(client, symbol, start, end, interval, max_pages, cancel, cutoff, *, include_close=False):
    """Validate one descending chain. Never expose the continuation token to storage."""
    size, first, last = _INTERVAL[interval], _date(start), _date(end)
    step = timedelta(minutes=size)
    previous, previous_bar, cursor, seen = None, None, "", set()
    for _ in range(max_pages):
        if cancel.is_set():
            return
        response = _page(client, symbol, end, size, cursor, cancel)
        if response is None:
            return
        bars, cursor = response
        if cursor:
            _require(cursor not in seen)
            seen.add(cursor)
        before = previous
        rows = []
        duplicates = outside_session = outside_dates = unfinished = 0
        for raw in bars:
            stamp, bar = _bar(raw, symbol, interval)
            _require(previous is None or stamp <= previous)
            if stamp == previous:
                _require(bar == previous_bar)
                duplicates += 1
                continue
            previous, previous_bar = stamp, bar
            minute = stamp.hour*60 + stamp.minute
            # A 15:30 print can mark the close, never another ordinary trading minute.
            # _bar has already checked that open and close fall within [low, high].
            closing = include_close and size == 1 and minute == _CLOSE and bar["low"] == bar["high"]
            if not first <= stamp.date() <= last:
                outside_dates += 1
            elif stamp.weekday() >= 5 or not (_OPEN <= minute < _CLOSE or closing):
                outside_session += 1
            elif stamp + step > cutoff:
                unfinished += 1
            else:
                rows.append(bar)
        _require(not cursor or previous != before)
        finished = not cursor or (previous.date(), previous.hour*60+previous.minute) <= (first, _OPEN)
        yield dict(rows=rows, finished=finished, oldest=previous, duplicates=duplicates,
                   outside_session=outside_session, outside_dates=outside_dates, unfinished=unfinished)
        if finished:
            return


def collect(client, *, symbols, start, end, interval, max_pages, cancel, progress):
    """Return verified rows and explicit coverage. max_pages caps all chart calls combined.

    An invalid response or transport error raises a sanitised KiwoomError. Cancellation
    and early exhaustion return partial rows with complete=False, never a new request.
    """
    validate(symbols=symbols, start=start, end=end, interval=interval, max_pages=max_pages)
    if not isinstance(client, kiwoom.KiwoomMock) or not isinstance(cancel, Event) or not callable(progress):
        raise ValueError(_INVALID)
    symbols = tuple(symbols)
    cutoff, size = _now(), _INTERVAL[interval]
    first, last = _date(start), _date(end)
    expected = _expected(first, last, size)
    rows, boundaries = [], []
    pages = duplicates = outside_session = outside_dates = unfinished = 0
    limited = False
    for index, symbol in enumerate(symbols):
        offset, start_page = len(rows), pages
        finished = False
        for page in pages_for(client, symbol, start, end, interval, max_pages-pages, cancel, cutoff):
            pages += 1
            if len(rows)+len(page["rows"]) > MAX_ROWS:
                raise ValueError("수집 한도 100만 행을 초과했습니다. 기간이나 종목 수를 줄이세요.")
            rows.extend(page["rows"])
            duplicates += page["duplicates"]
            outside_session += page["outside_session"]
            outside_dates += page["outside_dates"]
            unfinished += page["unfinished"]
            finished = page["finished"]
            # The caller still needs to validate and save the combined rows.
            fraction = 1 if finished else pages/max_pages
            progress(max(1, int(90*(index+fraction)/len(symbols))),
                     f"{symbol} · 총 {pages}페이지 · 정규장 확정 봉 {len(rows):,}개")
        limited |= not finished and pages == max_pages
        count = len(rows)-offset
        boundaries.append(dict(symbol=symbol, pages=pages-start_page, rows=count,
                               first=rows[-1]["date"]+" "+rows[-1]["time"] if count else None,
                               last=rows[offset]["date"]+" "+rows[offset]["time"] if count else None,
                               missing_slots=expected-count, complete=bool(count and count == expected)))

    rows.sort(key=lambda row:(row["date"], row["time"], row["symbol"]))
    cancelled = cancel.is_set()
    if cancelled:
        reason = "수집을 중지했습니다. 요청 범위를 모두 확인하지 못했습니다."
    elif limited:
        reason = "전체 페이지 한도에 도달해 요청 범위를 모두 확인하지 못했습니다."
    elif not rows:
        reason = "요청 범위에 확정된 정규장 분봉이 없습니다."
    elif not all(b["complete"] for b in boundaries):
        reason = "평일 정규장에 확인되지 않은 구간이 있습니다. 휴장·특별장·무거래 여부는 확인되지 않았습니다."
    else:
        reason = ""
    return dict(rows=rows, pages=pages, complete=not reason, reason=reason, cancelled=cancelled,
                boundaries=boundaries, skipped=outside_session+outside_dates+unfinished,
                outside_session=outside_session, outside_dates=outside_dates, unfinished=unfinished,
                duplicates=duplicates, source="kiwoom_mock", basis="raw", cutoff=cutoff.isoformat())
