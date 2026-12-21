"""Profile-bound OHLCV snapshots. No provider access, paths or account credentials.

The durable format is sorted, fixed-width binary rows in compressed delta
chunks. A version's content ID is independent of arrival order and chunking.
Dates and bar start times are KST. A 15:30 print is a single closing mark.
"""
from contextlib import contextmanager
import csv
from datetime import date, datetime
from functools import lru_cache, wraps
from hashlib import sha256
from heapq import merge
from io import StringIO
from itertools import groupby
import json
from operator import itemgetter
import re
from struct import Struct
from uuid import uuid4
import zlib

from app.argos_timing import KST


VERSION = "argos.history.v1"
FIELDS = ("symbol", "date", "time", "interval", "open", "high", "low", "close", "volume")
MAX_ROWS = 1_000_000
_NUMERIC = FIELDS[4:]
_KEYS = frozenset(FIELDS)
_SOURCES = ("demo", "csv", "kiwoom_mock")
_INTERVALS = {"1m":1, "5m":5, "1d":0}
_TABLES = {"history_datasets", "history_chunks"}
_BATCH = 4096
_ROW = Struct(">IH6s5Q")
_HEAD = Struct(">IH6s")
_key = itemgetter(slice(0, _HEAD.size))
_FORMAT = "표준 열 이름과 종목·날짜·시각·가격·거래량 형식을 확인하세요."
_INVALID = "시세 자료의 버전·프로필·저장 무결성을 확인하세요."
_LENGTH = "입력과 합친 자료는 각각 1~100만 행이어야 합니다."
_TIME = "평일 정규장에 끝난 봉만 허용합니다. 한국 시각과 봉 간격을 확인하세요."
_CONFLICT = "같은 종목과 시각의 가격 또는 거래량이 다릅니다. 정정할 부모 버전을 명시하세요."
_MIX = "출처·가격 기준·봉 간격이 같은 자료만 병합할 수 있습니다."


class _Invalid(ValueError):
    """Never expose rejected values, exception details, SQLite paths or caller data."""


def _check(ok, error=_INVALID):
    if not ok:
        raise _Invalid(error)


def _public(func):
    @wraps(func)
    def guarded(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except _Invalid:
            raise
        except Exception:
            raise _Invalid(_FORMAT if func.__name__ == "parse_csv" else _INVALID) from None
    return guarded


def _now():
    return datetime.now(KST)


@lru_cache(maxsize=8192)
def _date(value):
    _check(re.fullmatch("[0-9]{4}-[0-9]{2}-[0-9]{2}", value), _FORMAT)
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise _Invalid(_FORMAT) from None
    _check(parsed.weekday() < 5, _TIME)
    return parsed.toordinal()


@lru_cache(maxsize=4096)
def _time(value, interval):
    _check(re.fullmatch("[0-9]{2}:[0-9]{2}", value), _FORMAT)
    hour, minute = int(value[:2]), int(value[3:])
    start = 60*hour+minute
    if not _INTERVALS[interval]:
        _check(start == 0, _TIME)
    else:
        _check(minute < 60 and 540 <= start <= 930 and start % _INTERVALS[interval] == 0, _TIME)
    return start


@lru_cache(maxsize=4096)
def _symbol(value):
    _check(re.fullmatch("[0-9]{6}", value), _FORMAT)
    return value.encode("ascii")


@lru_cache(maxsize=8192)
def _day_text(ordinal):
    return date.fromordinal(ordinal).isoformat()


@lru_cache(maxsize=1440)
def _clock_text(minute):
    return f"{minute//60:02d}:{minute%60:02d}"


@lru_cache(maxsize=4096)
def _code_text(symbol):
    return symbol.decode("ascii")


def _pack(item, today, clock):
    _check(type(item) is dict and item.keys() == _KEYS
           and all(type(item[k]) is str for k in FIELDS[:4]), _FORMAT)
    interval = item["interval"]
    _check(interval in _INTERVALS, _FORMAT)
    day, minute = _date(item["date"]), _time(item["time"], interval)
    end = 930 if interval == "1d" or minute == 930 else minute + _INTERVALS[interval]
    _check(day < today or (day == today and end <= clock), _TIME)
    o, h, low, c, volume = (item[k] for k in _NUMERIC)
    _check(all(type(v) is int for v in (o,h,low,c,volume)) and 0 <= volume < 2**53
           and 0 < low <= min(o,c) <= max(o,c) <= h < 2**53 and (minute != 930 or h == low),
           _FORMAT)
    return _ROW.pack(day, minute, _symbol(item["symbol"]), o,h,low,c,volume)


def _unpack(raw, interval):
    day, minute, symbol, o, h, low, c, volume = _ROW.unpack(raw)
    return dict(symbol=_code_text(symbol), date=_day_text(day), time=_clock_text(minute),
                interval=interval, open=o, high=h, low=low, close=c, volume=volume)


@_public
def parse_csv(text):
    """Parse UTF-8 text with optional BOM. Resolve duplicates only at save time."""
    _check(type(text) is str and 0 < len(text) <= 128*1024**2, _FORMAT)
    text = text.removeprefix("\ufeff")
    _check(text.count("\n") <= MAX_ROWS+1, _LENGTH)
    _check(text.isascii() and not re.search(r"[\x00-\x09\x0b\x0c\x0e-\x1f\x7f]|\r(?!\n)", text), _FORMAT)
    data = csv.reader(text.splitlines(keepends=True), strict=True)
    _check(next(data, None) == list(FIELDS), _FORMAT)
    now = _now()
    today, clock = now.date().toordinal(), now.hour*60+now.minute
    result = []
    for values in data:
        _check(len(result) < MAX_ROWS, _LENGTH)
        _check(len(values) == len(FIELDS) and all(
            1 <= len(n) <= 16 and n.isdecimal() and (n == "0" or n[0] != "0") for n in values[4:]
        ), _FORMAT)
        interval = values[3]
        _check(not result or interval == result[0]["interval"], _MIX)
        row = dict(zip(FIELDS, [*values[:4], *map(int, values[4:])]))
        result.append(_unpack(_pack(row, today, clock), interval))
    _check(result, _LENGTH)
    return result


def _identity(value):
    return type(value) is str and re.fullmatch("[0-9a-f]{32}", value)


def _encode(value):
    return json.dumps(value, allow_nan=False, sort_keys=True, separators=(",", ":"))


def _content(interval, basis):
    return sha256(_encode([VERSION, interval, basis]).encode())


def _prepare(rows, now):
    today, clock = now.date().toordinal(), now.hour*60+now.minute
    incoming, interval = [], None
    for row in rows:
        _check(len(incoming) < MAX_ROWS, _LENGTH)
        incoming.append(_pack(row, today, clock))
        _check(interval is None or interval == row["interval"], _MIX)
        interval = row["interval"]
    _check(incoming, _LENGTH)
    incoming.sort()
    return incoming, interval


@_public
def snapshot_digest(rows, basis="raw"):
    """Reproduce a complete exported snapshot's content hash, with no storage or duplicate tolerance."""
    _check(type(basis) is str and basis in ("raw", "adjusted"), _MIX)
    incoming, interval = _prepare(rows, _now())
    digest = _content(interval, basis)
    prior = None
    for value in incoming:
        current = _key(value)
        _check(current != prior, "검증용 시세 파일에 같은 종목과 시각의 봉이 중복됐습니다.")
        digest.update(value)
        prior = current
    return digest.hexdigest()


def _blocks(db, summary):
    """Check every selected delta including rows superseded by a later correction."""
    delta = sha256()
    count = index = 0
    previous = b""
    query = "SELECT part, body FROM history_chunks WHERE dataset_id=? ORDER BY part"
    for part, body in db.execute(query, (summary["id"],)):
        _check(part == index and type(body) is bytes)
        inflater = zlib.decompressobj()
        raw = inflater.decompress(body, _ROW.size*_BATCH+1)
        _check(inflater.eof and not inflater.unused_data and 0 < len(raw) <= _ROW.size*_BATCH
               and len(raw) % _ROW.size == 0)
        delta.update(raw)
        index += 1
        for offset in range(0, len(raw), _ROW.size):
            value = raw[offset:offset+_ROW.size]
            key = _key(value)
            _check(key > previous)
            previous = key
            count += 1
            yield value
    _check(count == summary["added"]+summary["changed"] and delta.hexdigest() == summary["delta_digest"])


def _snapshot(db, catalog, dataset_id):
    """Merge sorted generations lazily. For equal keys the newest generation wins."""
    _check(_identity(dataset_id) and dataset_id in catalog)
    summary = catalog[dataset_id]
    versions = []
    while dataset_id:
        record = catalog[dataset_id]
        versions.append(_blocks(db, record))
        dataset_id = record["parent"]
    digest = _content(summary["interval"], summary["basis"])
    count = 0
    if len(versions) == 1:
        stream = versions[0]
    else:
        # heapq.merge is stable across inputs. Newest first, then discard older copies.
        stream = (next(group) for _, group in groupby(merge(*versions, key=_key), _key))
    for value in stream:
        digest.update(value)
        count += 1
        _check(count <= summary["count"])
        yield value
    _check(count == summary["count"] and digest.hexdigest() == summary["digest"])


def _combine(previous, incoming, replace, changes, stats):
    """Merge input with the parent in a single pass, preserving every parent key."""
    old = next(previous, None)
    last = None
    for value in incoming:
        key = _key(value)
        if last is not None and key == _key(last):
            _check(value == last, "입력에 같은 종목·시각의 서로 다른 봉이 있습니다.")
            stats["duplicates"] += 1
            continue
        last = value
        while old is not None and _key(old) < key:
            yield old
            old = next(previous, None)
        if old is not None and _key(old) == key:
            if value == old:
                stats["duplicates"] += 1
            else:
                _check(replace, _CONFLICT)
                stats["changed"] += 1
                changes.append(value)
            old = next(previous, None)
        else:
            stats["added"] += 1
            changes.append(value)
        yield value
    if old is not None:
        yield old
        yield from previous


def _measure(stream, interval, basis):
    digest = _content(interval, basis)
    observed, step = {}, _INTERVALS[interval]
    first = last = None
    gaps = days = sessions = count = 0
    for count, value in enumerate(stream, 1):
        _check(count <= MAX_ROWS, _LENGTH)
        digest.update(value)
        day, minute, symbol = _HEAD.unpack_from(value)
        if day != last:
            days += 1
            first = first or day
            last = day
        prior = observed.get(symbol)
        if not prior or prior[0] != day:
            sessions += 1
        elif step:
            gaps += (minute-prior[1])//step-1
        observed[symbol] = day, minute
    return dict(digest=digest.hexdigest(), symbols=sorted(map(_code_text, observed)),
                start=_day_text(first), end=_day_text(last), days=days, count=count,
                gaps=gaps, missing_symbol_days=days*len(observed)-sessions)


class Store:
    """Append-only local assets in the Studio's scoped research transaction."""
    def __init__(self, owner):
        self.owner = owner

    def _checksum(self, previous, seq, dataset_id, body):
        return sha256(_encode([VERSION, self.owner.binding, previous, seq, dataset_id, body]).encode()).hexdigest()

    @contextmanager
    def _open(self, write=False):
        catalog, previous = {}, ""
        with self.owner.lock, self.owner._db(write=write) as db:
            _check(not getattr(self.owner, "closed", False))
            tables = set() if db is None else {t[0] for t in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")} & _TABLES
            _check(not tables or tables == _TABLES)
            if not tables and write:
                db.execute("CREATE TABLE history_datasets(seq INTEGER PRIMARY KEY, id TEXT UNIQUE NOT NULL,"
                           " summary TEXT NOT NULL, checksum TEXT NOT NULL)")
                db.execute("CREATE TABLE history_chunks(dataset_id TEXT NOT NULL, part INTEGER NOT NULL,"
                           " body BLOB NOT NULL, PRIMARY KEY(dataset_id,part),"
                           " FOREIGN KEY(dataset_id) REFERENCES history_datasets(id)) WITHOUT ROWID")
            if tables:
                sql = "SELECT seq,id,summary,checksum FROM history_datasets ORDER BY seq"
                for seq, key, body, checksum in db.execute(sql):
                    _check(seq == len(catalog)+1 and _identity(key) and key not in catalog
                           and checksum == self._checksum(previous, seq, key, body))
                    info = json.loads(body)
                    _check(info["id"] == key and info["version"] == VERSION and
                           (info["parent"] is None or info["parent"] in catalog))
                    catalog[key] = info
                    previous = checksum
                parts = dict(db.execute("SELECT dataset_id,count(*) FROM history_chunks GROUP BY dataset_id"))
                _check(parts == {key:(s["added"]+s["changed"]+_BATCH-1)//_BATCH
                                 for key,s in catalog.items()})
            yield db, catalog, previous

    @_public
    def list(self):
        with self._open() as (_, catalog, _):
            return list(reversed(catalog.values()))

    @_public
    def read(self, dataset_id):
        with self._open() as (db, catalog, _):
            _check(_identity(dataset_id) and dataset_id in catalog)
            summary = catalog[dataset_id]
            rows = [_unpack(value, summary["interval"]) for value in _snapshot(db, catalog, dataset_id)]
            return dict(summary=summary, rows=rows)

    @_public
    def latest_minutes(self, dataset_id, symbols):
        """Check the complete input digest but retain only the last session for chosen symbols."""
        with self._open() as (db, catalog, _):
            _check(_identity(dataset_id) and dataset_id in catalog)
            summary = catalog[dataset_id]
            _check(summary["interval"] == "1m" and summary["basis"] == "raw")
            wanted = {_symbol(code) for code in symbols}
            latest = {}
            for value in _snapshot(db, catalog, dataset_id):
                day, minute, code = _HEAD.unpack_from(value)
                if code not in wanted or minute >= 930:
                    continue
                if code not in latest or latest[code][0] != day:
                    latest[code] = day, []
                latest[code][1].append(_unpack(value, "1m"))
            return [item for _, rows in latest.values() for item in rows]

    @_public
    def export(self, dataset_id):
        with self._open() as (db, catalog, _):
            _check(_identity(dataset_id) and dataset_id in catalog)
            interval = catalog[dataset_id]["interval"]
            out = StringIO(newline="")
            writer = csv.writer(out)
            writer.writerow(FIELDS)
            for value in _snapshot(db, catalog, dataset_id):
                day, minute, symbol, *numbers = _ROW.unpack(value)
                writer.writerow((_code_text(symbol), _day_text(day), _clock_text(minute), interval, *numbers))
            return out.getvalue()

    @_public
    def save(self, rows, *, source, basis="raw", parent=None, replace=False, coverage=None):
        _check(type(source) is str and source in _SOURCES and type(basis) is str and basis in ("raw","adjusted")
               and type(replace) is bool and (parent is None or _identity(parent))
               and (not replace or parent is not None), _MIX)
        now = _now()
        incoming, interval = _prepare(rows, now)
        with self._open(write=True) as transaction:
            return self._publish(transaction, incoming, interval, now, source, basis, parent, replace, coverage)

    def _publish(self, transaction, incoming, interval, now, source, basis, parent, replace, coverage, *, bulk=False):
        """Publish sorted, validated packed rows inside a caller's atomic write."""
        db, catalog, previous = transaction
        if parent is not None:
            _check(parent in catalog)
            base = catalog[parent]
            _check((base["source"],base["basis"],base["interval"]) == (source,basis,interval), _MIX)
        old = _snapshot(db, catalog, parent) if parent else iter(())
        changes, stats = [], dict(duplicates=0, changed=0, added=0)
        quality = _measure(_combine(old, incoming, replace, changes, stats), interval, basis)
        if not changes:
            return dict(base, **stats, unchanged=True)
        # Retrying the same batch against the original parent must not
        # manufacture another identical branch. Check its chunks before reuse.
        for item in catalog.values():
            if (item["source"] == source and item["parent"] == parent
                    and item["digest"] == quality["digest"]):
                for _ in _snapshot(db, catalog, item["id"]):
                    pass
                return dict(item, added=0, changed=0, duplicates=sum(stats.values()), unchanged=True)
        dataset_id = uuid4().hex
        delta = sha256()
        for change in changes:
            delta.update(change)
        info = dict(version=VERSION, id=dataset_id, parent=parent, source=source, basis=basis,
                    interval=interval, created=now.isoformat(), delta_digest=delta.hexdigest(),
                    unchanged=False, **quality, **stats)
        if coverage is not None:
            # Retain only the bounded query envelope, never transport headers or raw replies.
            _check(source=="kiwoom_mock" and set(coverage)=={"start","end","symbols","pages","complete","missing"})
            _check(all(type(coverage[k]) is str and date.fromisoformat(coverage[k]).isoformat()==coverage[k]
                       for k in ("start","end")) and coverage["start"]<=coverage["end"])
            _check(type(coverage["symbols"]) is list and 1<=len(coverage["symbols"])<=20
                   and all(_symbol(code) for code in coverage["symbols"]))
            _check(type(coverage["complete"]) is bool and type(coverage["pages"]) is int
                   and 1<=coverage["pages"] and (bulk or coverage["pages"]<=1000)
                   and type(coverage["missing"]) is int and coverage["missing"]>=0)
            info["coverage"] = coverage
        body, seq = _encode(info), len(catalog)+1
        db.execute("INSERT INTO history_datasets VALUES(?,?,?,?)",
                   (seq, dataset_id, body, self._checksum(previous, seq, dataset_id, body)))
        for part, offset in enumerate(range(0, len(changes), _BATCH)):
            chunk = zlib.compress(b"".join(changes[offset:offset+_BATCH]), 3)
            db.execute("INSERT INTO history_chunks VALUES(?,?,?)", (dataset_id, part, chunk))
        return info
