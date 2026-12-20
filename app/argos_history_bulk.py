"""Explicit, resumable mock-history reads in the Studio's profile database.

Only completed jobs publish a snapshot. Each page and its resume position commit
together, including the final page, dataset and cleanup. An interrupted chain
restarts on its oldest unfinished calendar date with fresh provider headers.
"""
from datetime import date, datetime, timedelta
from hashlib import sha256
from itertools import groupby
import json
from operator import itemgetter
from threading import Event
from uuid import uuid4
import zlib

from app import argos_history_kiwoom as api, argos_history_store as storage


WINDOW_DAYS = 31
_INVALID = "수집 요청과 중단 지점 또는 시세 자료의 무결성을 확인하세요."
_PAUSED = "마지막 저장 지점부터 조회하려면 다시 동의하세요."
_LIMIT = "전체 페이지 한도에 도달했습니다. 같은 날에 계속 멈추면 페이지 한도를 늘리세요."
_CONFLICT = "같은 종목과 시각의 가격 또는 거래량이 달라 수집을 중지했습니다."
_TABLES = {"history_bulk_jobs", "history_bulk_rows"}
_DAY_BYTES = (api._CLOSE-api._OPEN+1)*storage._ROW.size


def _require(ok, message=_INVALID):
    if not ok:
        raise ValueError(message)


def _tables(db, create=False):
    names = set() if db is None else {t[0] for t in db.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")} & _TABLES
    _require(not names or names == _TABLES)
    if not names and create:
        db.execute("CREATE TABLE history_bulk_jobs (id TEXT PRIMARY KEY, body TEXT NOT NULL, seal BLOB NOT NULL)")
        db.execute("CREATE TABLE history_bulk_rows (job TEXT NOT NULL REFERENCES history_bulk_jobs(id),"
                   " stamp TEXT NOT NULL, value BLOB NOT NULL, seal BLOB NOT NULL,"
                   " PRIMARY KEY(job,stamp)) WITHOUT ROWID")
    return bool(names) or create


def _window(job, end):
    """Fixed lower bound until this entire window's continuation chain ends."""
    job["through"] = end.isoformat()
    first = api._date(job["start"]).toordinal()
    job["since"] = date.fromordinal(max(first, end.toordinal()-WINDOW_DAYS+1)).isoformat()


def _advance(job, page):
    if not page["finished"]:
        # base_dt has day precision. Re-read a partial day and compare every overlap.
        stamp = page["oldest"]
        closed = stamp.hour*60+stamp.minute <= api._OPEN
        through = stamp.date()-timedelta(days=int(closed))
        job["through"] = min(job["through"], through.isoformat())
    elif job["since"] > job["start"]:
        _window(job, api._date(job["since"])-timedelta(days=1))
    else:
        index = job["symbols"].index(job["symbol"])+1
        if index == len(job["symbols"]):
            job.update(status="complete", symbol=None, since=None, through=None)
        else:
            job["symbol"] = job["symbols"][index]
            _window(job, api._date(job["end"]))


class Bulk:
    def __init__(self, store):
        self.store = store

    def _seal(self, rid, value):
        return sha256(b"history.bulk.v1\0"+self.store.owner.binding.encode()+rid.encode()+value).digest()

    def _load(self, row):
        _require(row)
        rid, body, seal = row
        _require(storage._identity(rid) and type(body) is str and seal == self._seal(rid, body.encode()))
        job = json.loads(body)
        _require(job["id"] == rid)
        return job

    def list(self):
        """Reading checkpoints never instantiates a client or initiates a request."""
        with self.store._open() as (db, _, _):
            if not _tables(db):
                return []
            query = "SELECT id,body,seal FROM history_bulk_jobs ORDER BY rowid DESC"
            jobs = (self._load(row) for row in db.execute(query))
            return [job for index, job in enumerate(jobs) if index < 100 or job["status"] == "paused"]

    def _paused(self, db, rid):
        _require(storage._identity(rid) and _tables(db))
        row = db.execute("SELECT id,body,seal FROM history_bulk_jobs WHERE id=?", (rid,)).fetchone()
        job = self._load(row)
        _require(job["status"] == "paused")
        return job

    def validate(self, args):
        """Validate each new approval. A resume cannot override the frozen request."""
        _require(type(args) is dict and args.get("confirmed") is True,
                 "키움 모의 분봉 조회 동의가 필요합니다.")
        maximum = args.get("max_pages")
        _require(type(maximum) is int and 1 <= maximum <= api.MAX_PAGES)
        if "job_id" in args:
            _require(set(args) == {"job_id", "confirmed", "max_pages"})
            with self.store._open() as (db, _, _):
                self._paused(db, args["job_id"])
        else:
            fields = {"symbols", "start", "end", "interval", "max_pages", "confirmed"}
            _require(set(args) in (fields, fields | {"parent"}))
            api.validate(**{k:args[k] for k in fields-{"confirmed"}})
            parent = args.get("parent")
            if parent is not None:
                _require(storage._identity(parent))
                with self.store._open() as (_, catalog, _):
                    base = catalog.get(parent)
                    _require(base and base["source"] == "kiwoom_mock" and base["basis"] == "raw"
                             and base["interval"] == args["interval"],
                             "같은 간격의 키움 모의 원주가 버전만 이어 받을 수 있습니다.")
            args = dict(args, symbols=list(args["symbols"]))
        return args

    def _write(self, db, job, create=False):
        rid, body = job["id"], storage._encode(job)
        seal = self._seal(rid, body.encode())
        if create:
            db.execute("INSERT INTO history_bulk_jobs VALUES(?,?,?)", (rid, body, seal))
        else:
            db.execute("UPDATE history_bulk_jobs SET body=?,seal=? WHERE id=?", (body, seal, rid))

    def _day(self, rid, stamp, value, seal):
        """A chunk holds up to 390 ordinary minutes and one optional closing print."""
        _require(type(stamp) is str and len(stamp) == 16 and type(value) is bytes
                 and self._seal(rid, stamp.encode()+value) == seal)
        inflater = zlib.decompressobj()
        raw = inflater.decompress(value, _DAY_BYTES+1)
        size = storage._ROW.size
        _require(inflater.eof and not inflater.unused_data and 0 < len(raw) <= _DAY_BYTES
                 and len(raw) % size == 0)
        day, code = storage._date(stamp[:10]), storage._symbol(stamp[10:])
        prior = -1
        for offset in range(0, len(raw), size):
            actual_day, minute, symbol = storage._HEAD.unpack_from(raw, offset)
            _require(actual_day == day and symbol == code and minute > prior)
            prior = minute
            yield raw[offset:offset+size]

    def _rows(self, db, job):
        rid = job["id"]
        count = 0
        query = "SELECT stamp,value,seal FROM history_bulk_rows WHERE job=? ORDER BY stamp"
        # Reorder at most one day across all symbols into the Store's time-major format.
        for _, blocks in groupby(db.execute(query, (rid,)), key=lambda row:row[0][:10]):
            rows = []
            for block in blocks:
                _require(block[0][10:] in job["symbols"])
                rows.extend(self._day(rid, *block))
            count += len(rows)
            yield from sorted(rows)
        _require(count == job["rows"])

    def _begin(self, args):
        if "job_id" in args:
            with self.store._open() as (db, _, _):
                job = self._paused(db, args["job_id"])
                for _ in self._rows(db, job):
                    pass  # verify the entire checkpoint before the first external read
                return job
        first, end = api._date(args["start"]), api._date(args["end"])
        symbols = args["symbols"]
        expected = len(symbols)*api._expected(first, end, api._INTERVAL[args["interval"]])
        job = dict(id=uuid4().hex, status="paused", cutoff=api._now().isoformat(),
                   symbols=symbols, start=args["start"], end=args["end"], interval=args["interval"],
                   parent=args.get("parent"), pages=0, rows=0, closing_marks=0, duplicates=0, skipped=0,
                   symbol=symbols[0], dataset_id=None, reason=_PAUSED, missing=expected)
        _window(job, end)
        with self.store._open(write=True) as (db, _, _):
            _tables(db, create=True)
            self._write(db, job, create=True)
        return job

    def _stage(self, db, job, rows, cutoff):
        rid = job["id"]
        today, clock = cutoff.date().toordinal(), cutoff.hour*60+cutoff.minute
        for (day, symbol), bars in groupby(rows, key=itemgetter("date","symbol")):
            stamp = day+symbol
            old = db.execute("SELECT value,seal FROM history_bulk_rows WHERE job=? AND stamp=?",
                             (rid, stamp)).fetchone()
            block = {storage._key(v):v for v in self._day(rid, stamp, *old)} if old else {}
            before = len(block)
            for bar in bars:
                value = storage._pack(bar, today, clock)
                key = storage._key(value)
                if key in block:
                    _require(value == block[key], _CONFLICT)
                    job["duplicates"] += 1
                else:
                    block[key] = value
                    if bar["time"] == "15:30":
                        job["closing_marks"] = job.get("closing_marks", 0)+1
                    else:
                        job["missing"] -= 1
            added = len(block)-before
            if not added:
                continue
            job["rows"] += added
            _require(job["rows"] <= min(storage.MAX_ROWS, api.MAX_ROWS),
                     "수집 한도 100만 행을 초과했습니다. 기간이나 종목 수를 줄이세요.")
            packed = zlib.compress(b"".join(sorted(block.values())), 3)
            db.execute("INSERT INTO history_bulk_rows VALUES(?,?,?,?) ON CONFLICT(job,stamp) "
                       "DO UPDATE SET value=excluded.value,seal=excluded.seal",
                       (rid, stamp, packed, self._seal(rid, stamp.encode()+packed)))

    def _finish(self, transaction, job):
        db = transaction[0]
        if not job["rows"]:
            job["reason"] = "요청 범위에 확정된 정규장 분봉이 없습니다."
            return None
        job["reason"] = "평일 정규장에 확인되지 않은 구간이 있습니다." if job["missing"] else ""
        coverage = {k:job[k] for k in ("start", "end", "symbols", "pages", "missing")}
        coverage["complete"] = not job["missing"]
        info = self.store._publish(transaction, self._rows(db, job), job["interval"], storage._now(),
                                   "kiwoom_mock", "raw", job["parent"], False, coverage, bulk=True)
        job["dataset_id"] = info["id"]
        job["duplicates"] += info["duplicates"]
        db.execute("DELETE FROM history_bulk_rows WHERE job=?", (job["id"],))
        return info

    def run(self, client, *, cancel, progress, **args):
        _require(isinstance(client, api.kiwoom.KiwoomMock) and isinstance(cancel, Event) and callable(progress))
        job = self._begin(self.validate(args))
        cutoff = datetime.fromisoformat(job["cutoff"])
        budget, summary = args["max_pages"], None
        while budget and not cancel.is_set() and job["status"] == "paused":
            chain = api.pages_for(client, job["symbol"], job["since"], job["through"],
                                  job["interval"], budget, cancel, cutoff, include_close=True)
            before = budget
            for page in chain:
                budget -= 1
                current = dict(job, pages=job["pages"]+1, reason=_PAUSED if budget else _LIMIT)
                current["duplicates"] += page["duplicates"]
                current["skipped"] += sum(page[k] for k in ("outside_dates", "outside_session", "unfinished"))
                _advance(current, page)
                if current["status"] == "complete":
                    progress(95, "최종 분봉과 중단 지점 확인 후 버전 저장 중")
                if cancel.is_set():
                    break
                with self.store._open(write=True) as transaction:
                    db = transaction[0]
                    _require(self._paused(db, job["id"]) == job)
                    self._stage(db, current, page["rows"], cutoff)
                    if current["status"] == "complete":
                        summary = self._finish(transaction, current)
                    self._write(db, current)
                job = current
                if job["status"] == "paused":
                    percent = max(1, int(90*(1-budget/args["max_pages"])))
                    progress(percent, f'{job["symbol"]} · 누적 {job["pages"]}페이지 · {job["rows"]:,}개 저장')
            if budget == before:
                break
        return dict(job=job, summary=summary)
