"""Scoped KRX checkpoints. A segment is a storage boundary, never a replay boundary."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import threading
import zlib

from app.argos_modules import load
from app.argos_scope import guard_archive


tape = load("data.quote_tape")
BAD = "시세 원본과 저장된 요약을 대조할 수 없습니다."
SEGMENT_SIZE = 100_000
LIMIT_BYTES = 2 * 1024**3
REVIEW_DAYS = 90
_KST = timezone(timedelta(hours=9))
_V2 = "feed.v2"
_META = ("run_id", "source", "started", "wait_ms")
_V2_META = (*_META, "format", "last_saved_at")
_INTERVALS = {"1m": 1, "5m": 5, "15m": 15, "1d": 1440}
_COMMON = {"seq", "kind", "market", "day", "symbol", "reasons", "occurred", "collected",
           "available", "historical", "version", "duplicate"}
_FIELDS = {control: _COMMON for control in ("subscribed", "reconnect", "disconnect", "stop", "clock")}
_FIELDS["tick"] = _COMMON | {"price", "volume", "cumulative"}
_FIELDS["bar"] = _COMMON | {"open", "high", "low", "close", "volume"}


def pack(value):
    return json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()


def _checksum(binding, summary, chain):
    return hashlib.sha256(binding.encode() + summary + chain).digest()


def result(meta, projection, last_tick, complete):
    report = dict(meta, **{k: projection[k] for k in ("gaps", "stats", "bars")},
                  plan=projection["subscriptions"], last_tick=last_tick,
                  complete=complete, verified=False)
    if "format" in meta:
        if meta["format"] != _V2 or set(meta) != set(_V2_META):
            raise ValueError(BAD)
        seq = projection["stats"]["events"]
        report.update(last_seq=seq, segments=(seq + SEGMENT_SIZE - 1) // SEGMENT_SIZE)
        report.update({k: projection[k] for k in ("decisions", "quality", "revisions", "interruptions")})
    return report


def last_trade(event):
    return {name: event[name] for name in ("symbol", "price", "occurred")}


def _checked(row, rid, binding):
    if not row or _checksum(binding, row[0], row[1]) != row[2]:
        raise ValueError(BAD)
    saved = json.loads(row[0])
    if ((saved["run_id"], saved["source"], saved["started"]) != (rid, *row[3:])
            or ("format" in saved and saved["format"] != _V2)):
        raise ValueError(BAD)
    return saved


def _batch(report, events):
    """Only normalized, contiguous v2 batches can advance the durable prefix."""
    if not events or report.get("format") != _V2 or report["verified"] is not False:
        raise sqlite3.DatabaseError(BAD)
    first, last = events[0]["seq"], events[-1]["seq"]
    segment = (first - 1) // SEGMENT_SIZE + 1
    if (first < 1 or last > segment * SEGMENT_SIZE or report["segments"] != segment
            or report["last_seq"] != last or report["stats"]["events"] != last
            or type(report["complete"]) is not bool):
        raise sqlite3.DatabaseError(BAD)
    for i, e in enumerate(events, first):
        if (e.keys() != _FIELDS.get(e.get("kind")) or type(e["seq"]) is not int
                or e["seq"] != i or (e["kind"] == "stop" and i != last)):
            raise sqlite3.DatabaseError(BAD)
    for key in ("started", "last_saved_at"):
        if datetime.fromisoformat(report[key]).tzinfo != _KST:
            raise sqlite3.DatabaseError(BAD)
    return segment, first, last


class Archive:
    """Write batches atomically with their projection. Verify outside the SQLite lock."""

    def __init__(self, db, binding, *, readonly=False):
        self.binding = binding
        self.path = ":memory:" if str(db) == ":memory:" else str(db) + ".feed.sqlite3"
        self.readonly = readonly
        if readonly and self.path == ":memory:":
            raise ValueError("디스크에 저장된 시세 기록을 지정하세요.")
        self.lock = threading.RLock()
        self.conn = None

    def close(self):
        with self.lock:
            if self.conn:
                self.conn.close()
                self.conn = None

    def _open(self):
        if self.conn is not None:
            return self.conn
        if self.path != ":memory:":
            path = Path(self.path)
            if path.is_symlink() or path.resolve() != path or (path.exists() and path.stat().st_nlink != 1):
                raise sqlite3.DatabaseError(BAD)
        target = Path(self.path).as_uri() + "?mode=ro" if self.readonly else self.path
        db = sqlite3.connect(target, uri=self.readonly, check_same_thread=False, timeout=.4)
        try:
            guard_archive(db, self.path, create=not self.readonly)
            with db:
                db.execute("BEGIN" if self.readonly else "BEGIN IMMEDIATE")
                tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if not self.readonly and not tables - {"argos_archive"}:
                    db.execute("CREATE TABLE feed_scope (binding TEXT PRIMARY KEY)")
                    db.execute("INSERT INTO feed_scope VALUES(?)", (self.binding,))
                    db.execute("""CREATE TABLE runs (
                        id TEXT PRIMARY KEY, source TEXT NOT NULL, started TEXT NOT NULL,
                        summary BLOB NOT NULL, chain BLOB NOT NULL, checksum BLOB NOT NULL)""")
                    db.execute("""CREATE TABLE batches (
                        id TEXT NOT NULL, seq INTEGER NOT NULL, payload BLOB NOT NULL, PRIMARY KEY(id,seq))""")
                if db.execute("SELECT binding FROM feed_scope").fetchall() != [(self.binding,)]:
                    raise sqlite3.DatabaseError(BAD)
                # Old runs have no segment index and retain their original summary and chain.
                if not self.readonly:
                    db.execute("""CREATE TABLE IF NOT EXISTS segments (
                        id TEXT NOT NULL, segment INTEGER NOT NULL, first_seq INTEGER NOT NULL,
                        last_seq INTEGER NOT NULL, days BLOB NOT NULL, closed INTEGER NOT NULL,
                        chain BLOB NOT NULL, PRIMARY KEY(id,segment))""")
        except BaseException:
            db.close()
            raise
        self.conn = db
        return db

    def storage(self):
        """The review date never authorizes deletion. Do not create a DB for a status poll."""
        size, due = 0, False
        with self.lock:
            if self.conn is not None or (self.path != ":memory:" and Path(self.path).exists()):
                db = self._open()
                size = db.execute("PRAGMA page_count").fetchone()[0] * db.execute("PRAGMA page_size").fetchone()[0]
                cutoff = datetime.now(_KST) - timedelta(days=REVIEW_DAYS)
                due = bool(db.execute("SELECT 1 FROM runs WHERE started<=? LIMIT 1", (cutoff.isoformat(),)).fetchone())
        return dict(bytes=size, limit_bytes=LIMIT_BYTES, review_days=REVIEW_DAYS,
                    review_due=due, automatic_delete=False)

    def checkpoint(self, report, events, previous):
        if self.readonly:
            raise sqlite3.OperationalError("읽기 전용 시세 보관소입니다.")
        rid = report["run_id"]
        segment, first, last = _batch(report, events)
        days = {event["day"] for event in events}
        closed = report["complete"] or events[-1]["kind"] == "stop"
        payload = zlib.compress(pack(events), 2)
        chain = hashlib.sha256(previous + payload).digest()
        summary = pack(report)
        checksum = _checksum(self.binding, summary, chain)
        with self.lock, self._open() as db:
            # Enforce the physical SQLite page budget, including indexes and summaries.
            pages = LIMIT_BYTES // db.execute("PRAGMA page_size").fetchone()[0]
            if pages < 1 or db.execute(f"PRAGMA max_page_count={pages}").fetchone()[0] > pages:
                raise sqlite3.OperationalError("시세 보관 용량 상한을 확인하세요.")
            db.execute("BEGIN IMMEDIATE")
            if not previous:
                if first != 1:
                    raise sqlite3.DatabaseError(BAD)
                db.execute("INSERT INTO runs VALUES (?,?,?,?,?,?)", (
                    rid, report["source"], report["started"], summary, chain, checksum))
            else:
                row = db.execute("SELECT summary,chain,checksum,source,started FROM runs WHERE id=?", (rid,)).fetchone()
                if not row or row[1] != previous:
                    raise sqlite3.DatabaseError(BAD)
                saved = _checked(row, rid, self.binding)
                if (saved.get("format") != _V2 or saved["complete"] or saved["last_seq"] + 1 != first
                        or any(saved[k] != report[k] for k in (*_META, "plan"))):
                    raise sqlite3.DatabaseError(BAD)
                head = db.execute("""SELECT segment,first_seq,last_seq,days,closed,chain FROM segments
                    WHERE id=? ORDER BY segment DESC LIMIT 1""", (rid,)).fetchone()
                if (not head or head[0] != saved["segments"] or head[1] != (head[0] - 1) * SEGMENT_SIZE + 1
                        or head[2] != first - 1 or head[4] or head[5] != previous):
                    raise sqlite3.DatabaseError(BAD)
                if head[0] == segment:
                    days.update(json.loads(head[3]))
                db.execute("UPDATE runs SET summary=?,chain=?,checksum=? WHERE id=?", (summary, chain, checksum, rid))
            db.execute("INSERT INTO batches VALUES (?,?,?)", (rid, first, payload))
            if first == (segment - 1) * SEGMENT_SIZE + 1:
                db.execute("INSERT INTO segments VALUES (?,?,?,?,?,?,?)",
                           (rid, segment, first, last, pack(sorted(days)), closed, chain))
            else:
                db.execute("""UPDATE segments SET last_seq=?,days=?,closed=?,chain=?
                    WHERE id=? AND segment=?""", (last, pack(sorted(days)), closed, chain, rid, segment))
        return chain

    def recent(self):
        with self.lock:
            if self.conn is None and self.path != ":memory:" and not Path(self.path).exists():
                return []
            rows = self._open().execute("SELECT id,source,started FROM runs ORDER BY rowid DESC LIMIT 20")
            return [dict(run_id=k, source=s, started=t) for k, s, t in rows]

    def read(self, rid, *, verify=False):
        return self._read(rid, verify)

    def review(self, rid, observer):
        """Consume a verified v2 stream for ex-post analysis. Discard results on any error."""
        return self._read(rid, True, observer)

    def derive(self, rid, interval):
        """Latest corrected OHLCV for inspection only. Never replaces point-in-time decisions."""
        if interval not in _INTERVALS:
            raise ValueError("파생봉 단위는 1m, 5m, 15m, 1d 중 선택하세요.")
        trades = _Trades(interval)
        self._read(rid, True, trades)
        return trades.bars()

    @contextmanager
    def _snapshot(self):
        """Read one manifest even if the app commits while a separate CLI is starting."""
        with self.lock:
            db = self._open()
            if db.in_transaction:
                yield db
            else:
                with db:
                    db.execute("BEGIN")
                    yield db

    def _read(self, rid, verify, trades=None):
        with self._snapshot() as db:
            row = db.execute("SELECT summary,chain,checksum,source,started FROM runs WHERE id=?", (rid,)).fetchone()
            saved = _checked(row, rid, self.binding)
            if not verify:
                return saved
            legacy = "format" not in saved
            if legacy and trades is not None:
                raise ValueError("이전 기록은 당시 재생 규격으로만 대조할 수 있습니다.")
            segments = []
            if not legacy or db.execute("SELECT 1 FROM sqlite_master WHERE name='segments'").fetchone():
                segments = db.execute("""SELECT segment,first_seq,last_seq,days,closed,chain FROM segments
                    WHERE id=? ORDER BY segment""", (rid,)).fetchall()
            count = saved["stats"]["events"]
            low, high = db.execute("SELECT MIN(seq), MAX(seq) FROM batches WHERE id=?", (rid,)).fetchone()
            if low != 1 or high > count:
                raise ValueError(BAD)
            if legacy:
                if segments:
                    raise ValueError(BAD)
                segments = [(1, 1, count, None, None, row[1])]
            elif not segments or len(segments) != saved["segments"] or segments[-1][-1] != row[1]:
                raise ValueError(BAD)
        last = None

        def events():
            nonlocal last
            for event in self._events(rid, segments, count, saved["complete"], legacy):
                if event["kind"] == "tick" and not event["duplicate"]:
                    last = last_trade(event)
                if trades is not None:
                    trades.accept(event)
                yield event

        replay = tape.replay_legacy if legacy else tape.replay
        view = replay(saved["plan"], events(), wait_ms=saved["wait_ms"])
        meta = {k: saved[k] for k in (_META if legacy else _V2_META)}
        if pack(result(meta, view, last, saved["complete"])) != row[0]:
            raise ValueError(BAD)
        return dict(saved, verified=True)

    def _events(self, rid, segments, count, complete, legacy):
        """Verify one bounded segment before decoding. The replay state spans all segments."""
        chain, seq = b"", 0
        for n, (number, start, end, days, closed, tail) in enumerate(segments, 1):
            if (number != n or start != seq + 1 or end < start
                    or end != (count if legacy else min(n * SEGMENT_SIZE, count))):
                raise ValueError(BAD)
            with self.lock:
                chunks = self._open().execute("""SELECT seq,payload FROM batches
                    WHERE id=? AND seq BETWEEN ? AND ? ORDER BY seq""", (rid, start, end)).fetchall()
            for _, payload in chunks:
                chain = hashlib.sha256(chain + payload).digest()
            if not chunks or chain != tail:
                raise ValueError(BAD)
            observed_days = set()
            stop = False
            for first, payload in chunks:
                group = json.loads(zlib.decompress(payload))
                if not group or first != seq + 1:
                    raise ValueError(BAD)
                for event in group:
                    seq += 1
                    if event["seq"] != seq or seq > end or stop:
                        raise ValueError(BAD)
                    observed_days.add(event["day"])
                    stop = event["kind"] == "stop"
                    yield event
            if (seq != end or (not legacy and (days != pack(sorted(observed_days))
                    or closed != (stop or (complete and end == count)) or (stop and end < count)))):
                raise ValueError(BAD)
        if seq != count:
            raise ValueError(BAD)


class _Trades:
    """Retain one latest value per trade, preserving its original order and connection."""

    def __init__(self, interval):
        self.interval = interval
        self.step = timedelta(minutes=_INTERVALS[interval])
        self.connected = None
        self.days = {}
        self.conflicts = {}

    def accept(self, event):
        kind = event["kind"]
        if kind in ("subscribed", "reconnect"):
            self.connected = (event["seq"], datetime.fromisoformat(event["available"]))
        elif kind in ("disconnect", "stop"):
            self.connected = None
        elif kind == "tick" and not event["duplicate"]:
            day = event["symbol"], event["day"]
            trades = self.days.setdefault(day, {})
            key = event["cumulative"]
            at = datetime.fromisoformat(event["occurred"])
            # A correction can arrive over another connection or after a deadline.
            link = self.connected
            if key in trades:
                link, old_at, _, old_volume, _ = trades[key]
                if at != old_at or old_volume != event["volume"]:
                    self.conflicts.setdefault(day, set()).update((old_at, at))
            trades[key] = (link, at, event["price"], event["volume"], event["version"])

    def _start(self, midnight, at):
        return midnight + ((at - midnight) // self.step) * self.step

    def bars(self):
        for_day = self.interval == "1d"
        rows = []
        for (symbol, day), trades in sorted(self.days.items()):
            midnight = datetime.fromisoformat(day + "T00:00:00+09:00")
            opening = midnight + timedelta(hours=9)
            closing = midnight + timedelta(hours=15, minutes=30)
            buckets, confirmed = {}, set()
            invalid = {self._start(midnight, at) for at in self.conflicts.get((symbol, day), ())}
            previous = None
            for cumulative, (link, at, price, volume, version) in trades.items():
                start = self._start(midnight, at)
                buckets.setdefault(start, []).append((at, cumulative, price, volume, version))
                if link is None or link[1] > (min(opening, at) if for_day else start):
                    invalid.add(start)
                if previous and previous[3] == link:
                    before, stamp, total, _ = previous
                    if stamp > at or total + volume != cumulative:
                        invalid.update((before, start))
                    if start == before + self.step:
                        confirmed.add(before)
                elif previous and previous[0] == start:
                    invalid.add(start)
                elif link is not None and link[1] <= opening and cumulative != volume:
                    invalid.add(start)
                if for_day and at >= closing:
                    confirmed.add(start)
                previous = start, at, cumulative, link

            for start, ticks in sorted(buckets.items()):
                ticks.sort()  # occurrence and cumulative volume order, even for quarantined data
                prices = [tick[2] for tick in ticks]
                rows.append(dict(symbol=symbol, day=day, interval=self.interval,
                                 start=start.isoformat(), end=(start + self.step).isoformat(),
                                 open=prices[0], high=max(prices), low=min(prices), close=prices[-1],
                                 volume=sum(t[3] for t in ticks), version=1 + sum(t[4] - 1 for t in ticks),
                                 complete=start in confirmed and start not in invalid))
        return rows
