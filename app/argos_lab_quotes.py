"""Optional quote-only host adapter for ARGOS Lab.

No credentials or network on import, planning or fixture playback. A trusted
host can enter approved(plan, confirmed=True, fingerprint=reviewed_hash,
feed=app.feed, us=app.us) once after explicit user approval. Hand only the
yielded bridge to feeds.collect, never to an algorithm or training worker.
"""

from contextlib import contextmanager
from datetime import datetime, time
from hashlib import sha256
import json
import re
from threading import Event, Lock
from typing import Callable, NamedTuple

from app import argos_history_kiwoom as kr
from app.argos_modules import load


ku = load("data.kiwoom_us")
ap = load("data.alpaca_us")
_PROVIDERS = ("kiwoom_kr", "kiwoom_us", "alpaca")
_ERRORS = {"limit", "rate", "auth", "response", "pagination", "network", "guard", "exchange",
           "timeout", "calendar", "tls", "symbol", "range", "permission", "timestamp"}


class QuoteBridge(NamedTuple):
    """Expose only the quote operation, never a client/vault/account interface."""

    provider: str
    fetch: Callable
    fingerprint: str | None = None


class _Stop(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _require(value, code="response"):
    if not value:
        raise _Stop(code)


class _Request:
    """Use the existing US bars methods, constraining their transport to quote reads."""

    def __init__(self, bridge, exchange, start, end, limit):
        self.bridge = bridge
        self.exchange, self.start, self.end = exchange, start, end
        self.limit, self.pages, self.duplicates = limit, 0, 0
        self.seen = set()
        self._rest = bridge.client._rest if bridge.provider == "kiwoom_us" and bridge.client else Lock()

    def _check(self):
        _require(self.bridge.allowed(), "guard")

    def _available(self):
        self._check()
        _require(self.pages < self.limit and self.bridge.remaining > 0, "limit")

    def _take(self):
        self._available()
        self.pages += 1
        self.bridge.remaining -= 1

    def _example(self):
        item = next(self.bridge.examples)
        _require(type(item) is dict and set(item) <= {"status", "body", "next"})
        status = item.get("status", 200)
        if status != 200:
            raise _Stop({401: "auth", 403: "permission", 429: "rate"}.get(status, "network"))
        body = item["body"]
        if self.bridge.provider == "alpaca":
            return ap._decode(json.dumps(body, allow_nan=False)), ""
        _require(type(body) is dict)
        if "return_code" in body:
            kr.kiwoom._success(body, "response")
        cursor = item.get("next", "")
        _require(type(cursor) is str and re.fullmatch("[!-~]{0,50}", cursor) and "," not in cursor)
        return body, cursor

    def _authorize(self):
        self._available()
        if self.bridge.client is not None:
            self.bridge.client._authorize()

    def _post(self, tr, payload, cursor):
        _require(tr in ("usa10098", "usa06011"))
        self._take()
        if self.bridge.client is not None:
            body, cursor = self.bridge.client._post(tr, payload, cursor)
        else:
            body, cursor = self._example()
        if tr == "usa06011":
            # KiwoomUS.bars validates conflicts and coalesces matching timestamps.
            for row in ku._rows(body):
                at = row["cntr_tm"]
                if at in self.seen:
                    self.duplicates += 1
                self.seen.add(at)
        return body, cursor

    def _pages(self, tr, payload):
        return ku.KiwoomUS._pages(self, tr, payload)

    def _exchange(self, symbol):
        result = ku.KiwoomUS._exchange(self, symbol)
        _require(result == {"NASDAQ": "ND", "NYSE": "NY", "AMEX": "NA"}[self.exchange], "exchange")
        return result

    def _hours(self, day):
        hours = ap.AlpacaUS._hours(self, day)
        if hours:
            _require(tuple(int(d.timestamp()) for d in hours) == (self.start, self.end), "calendar")
        return hours

    def _get(self, resource, query, *, symbol=None):
        _require(resource in ("calendar", "bars"))
        self._take()
        if self.bridge.client is not None:
            return self.bridge.client._get(resource, query, symbol=symbol)
        return self._example()[0]

    def domestic(self, symbol, date, interval):
        size = kr._INTERVAL[interval]
        cursor, previous, prior, seen = "", None, None, set()
        rows = []
        while True:
            self._take()
            if self.bridge.client is not None:
                result = kr._page(self.bridge.client, symbol, date, size, cursor, self.bridge.cancel)
                _require(result is not None, "guard")
                raw, cursor = result
            else:
                body, cursor = self._example()
                raw = body["stk_min_pole_chart_qry"]
                _require(isinstance(raw, list) and (kr.kiwoom._matches(body.get("stk_cd"), symbol)
                         or (not raw and body.get("stk_cd") in (None, ""))))
            _require(not cursor or (raw and cursor not in seen), "pagination")
            seen.add(cursor)
            before = previous
            for item in raw:
                stamp, bar = kr._bar(item, symbol, interval)
                _require(previous is None or stamp <= previous)
                if stamp == previous:
                    _require(bar == prior, "pagination")
                    self.duplicates += 1
                    continue
                previous, prior = stamp, bar
                ts = int(stamp.timestamp())
                if self.start <= ts < self.end and ts + size * 60 <= self.bridge.cutoff:
                    rows.append(dict(bar, start_ts=ts))
            _require(not cursor or before != previous, "pagination")
            if not cursor or previous.timestamp() <= self.start:
                return rows


class _Bridge:
    def __init__(self, provider, *, examples=None, client=None, scope=None, guard=None, cancel=None):
        _require(provider in _PROVIDERS)
        self.provider, self.examples, self.client = provider, examples, client
        self.allowed = guard or (lambda: examples is not None and client is None)
        self.cancel = cancel
        self.scope = scope
        self.cutoff = kr._now().timestamp()
        self.remaining = scope["max_pages"] if scope is not None else 1000
        self.lock = Lock()

    def fetch(self, symbol, day, interval, exchange, start, end, limit):
        with self.lock:
            request = _Request(self, exchange, start, end, limit)
            try:
                request._check()
                if self.scope is not None:
                    p = self.scope
                    _require(symbol in p["symbols"] and day in p["days"] and p["interval"] == interval
                             and exchange == p["exchange"], "guard")
                    _require(_bounds(p, day) == (start, end), "guard")
                if self.provider == "kiwoom_kr":
                    rows = request.domestic(symbol, day, interval)
                else:
                    _require(interval == "1m")
                    cls = ku.KiwoomUS if self.provider == "kiwoom_us" else ap.AlpacaUS
                    rows = []
                    for bar in cls.bars(request, symbol, day):
                        ts = int(datetime.fromisoformat(bar["at"]).timestamp())
                        if start <= ts < end and ts + 60 <= self.cutoff:
                            rows.append(dict(bar, start_ts=ts))
                request._check()
                return dict(state="ok", pages=request.pages, rows=rows, duplicates=request.duplicates)
            except Exception as error:
                code = getattr(error, "code", "response")
                if not self.allowed() or code == "cancelled":
                    code = "guard"
                return dict(state=code if type(code) is str and code in _ERRORS else "response", pages=request.pages,
                            rows=[], duplicates=0)


def fixture(provider, pages):
    """Offline pages are {body, status?: 200, next?: Kiwoom continuation}."""
    if type(pages) is not list:
        raise ValueError("저장 응답 목록이 필요합니다.")
    return QuoteBridge(provider, _Bridge(provider, examples=iter(pages)).fetch)


def _bounds(scope, date):
    domestic = scope["provider"] == "kiwoom_kr"
    zone = kr.kiwoom._KST if domestic else ku._ny()
    regular = ["09:00", "15:30"] if domestic else ["09:30", "16:00"]
    hours = scope["calendar"].get(date, regular)
    d = kr._date(date)
    _require(d.weekday() < 5 and scope["start"] <= date <= scope["end"]
             and d <= datetime.now(zone).date() and isinstance(hours, list) and len(hours) == 2
             and regular[0] <= hours[0] < hours[1] <= regular[1], "guard")
    return tuple(int(datetime.combine(d, time.fromisoformat(t), zone).timestamp()) for t in hours)


def _reviewed_scope(plan, confirmed, fingerprint):
    """Validate a detached copy before accessing a local owner or its credential store."""
    _require(confirmed is True and isinstance(fingerprint, str) and type(plan) is dict, "guard")
    review = json.dumps({k: v for k, v in plan.items() if k != "fingerprint"},
                        sort_keys=True, allow_nan=False, separators=(",", ":"))
    _require(fingerprint == plan.get("fingerprint") == sha256(review.encode()).hexdigest(), "guard")
    scope = json.loads(review)
    provider = scope["provider"]
    _require(provider in _PROVIDERS and type(scope["max_pages"]) is int
             and 1 <= scope["max_pages"] <= 1000 and scope["adjustment"] == "raw"
             and scope["days"] and scope["symbols"] and scope["missing_rows"] > 0, "guard")
    domestic = provider == "kiwoom_kr"
    _require(isinstance(scope["symbols"], list) and isinstance(scope["days"], list), "guard")
    if domestic:
        _require(scope["interval"] in ("1m", "5m") and scope["market"] == "KR"
                 and scope["exchange"] == "KRX" and all(kr.kiwoom._valid_symbol(s) for s in scope["symbols"]),
                 "guard")
    else:
        _require(scope["interval"] == "1m" and scope["market"] == "US"
                 and scope["exchange"] in ("NASDAQ", "NYSE", "AMEX")
                 and all(isinstance(s, str) and re.fullmatch("[A-Z]{1,5}(?:[.-][A-Z])?", s)
                         for s in scope["symbols"]), "guard")
    for date in scope["days"]:
        _bounds(scope, date)
    return scope


@contextmanager
def approved(plan, *, confirmed=False, fingerprint=None, feed=None, us=None, cancel=None):
    """Host-only action. Neither a plan nor an unconfirmed UI event authorizes reads."""
    scope = _reviewed_scope(plan, confirmed, fingerprint)
    provider = scope["provider"]
    domestic = provider == "kiwoom_kr"
    owner, flag = (feed, "backfill") if domestic else (us, "context_busy")
    stop = cancel if cancel is not None else Event()
    _require(owner is not None and not stop.is_set(), "guard")
    vendor = "kiwoom" if provider == "kiwoom_us" else "alpaca"
    with owner.lock:
        _require(owner.active == "idle" and not owner.closed and not getattr(owner, flag), "guard")
        if domestic:
            _require(feed.factory is kr.kiwoom.KiwoomMock and feed.vault.enabled, "guard")
        else:
            cls = ku.KiwoomUS if vendor == "kiwoom" else ap.AlpacaUS
            _require(us.enabled and us.adapters[vendor] is cls and us._guard(), "guard")
        setattr(owner, flag, True)
    active, bridge = True, None

    def guard():
        return active and not stop.is_set() and not owner.closed and (domestic or us._guard())

    try:
        _require(guard(), "guard")
        if domestic:
            with feed.lock:
                if feed.client is None:
                    feed.client = feed.factory(*feed.vault.read())
                client = feed.client
                _require(type(client) is kr.kiwoom.KiwoomMock, "guard")
        else:
            client = us._client(vendor, guard=guard)
            _require(type(client) is cls, "guard")
        bridge = _Bridge(provider, client=client, scope=scope, guard=guard, cancel=stop)
        yield QuoteBridge(provider, bridge.fetch, fingerprint)
    finally:
        active = False
        if bridge is not None:
            with bridge.lock:
                bridge.client = None
                bridge.allowed = lambda: False
        with owner.lock:
            setattr(owner, flag, False)
