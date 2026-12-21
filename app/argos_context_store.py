"""Append-only research batches bound to the local paper ledger and profile."""
from contextlib import closing
import csv
from datetime import timedelta
import io
import json
from pathlib import Path
import sqlite3
from threading import RLock
from uuid import uuid4

from app.argos_modules import load
from app.argos_scope import guard_archive,policy

market = load("data.market_context")
instant = market._instant
check = market.check


def _binding(scope,ledger):
    return policy.fingerprint("market-context.v1",scope.context("research").namespace("history"),ledger)


def _verify(record,binding):
    rid,body,digest = record
    check(len(rid)==32 and digest==policy.fingerprint(binding,rid,body))
    batch = json.loads(body)
    received = instant(batch["received_at"])
    expected = market.series(batch["source"],batch["code"],batch["action"],batch["points"],received)
    check(batch==expected)
    return batch


def _profile(db,binding):
    check(db.execute("SELECT binding FROM profile").fetchall()==[(binding,)])


def verify_archive(db,scope,ledger):
    binding = _binding(scope,ledger)
    _profile(db,binding)
    for record in db.execute("SELECT id,body,digest FROM series"):
        _verify(record,binding)


class ContextStore:
    def __init__(self,scope,ledger):
        self.path = ":memory:" if scope.db==":memory:" else str(scope.db)+".context.sqlite3"
        self.binding = _binding(scope,ledger)
        self.lock = RLock()
        self.db = None
        self.cache = None

    def _open(self,create=False):
        if self.db is not None:
            return True
        if self.path != ":memory:":
            path = Path(self.path)
            check(not path.is_symlink() and path.resolve()==path.absolute())
            if not path.exists() and not create:
                return False
            check(not path.exists() or path.stat().st_nlink==1)
        elif not create:
            return False
        conn = sqlite3.connect(self.path,timeout=.5,check_same_thread=False)
        try:
            guard_archive(conn,self.path,create=create)
            if create:
                with conn:
                    conn.execute("BEGIN IMMEDIATE")
                    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name!='argos_archive'").fetchone():
                        conn.execute("CREATE TABLE profile(binding TEXT PRIMARY KEY)")
                        conn.execute("INSERT INTO profile VALUES(?)",(self.binding,))
                        conn.execute("CREATE TABLE series(id TEXT PRIMARY KEY,body TEXT NOT NULL,digest TEXT NOT NULL)")
            _profile(conn,self.binding)
            self.db = conn
            return True
        except BaseException:
            conn.close()
            raise

    def save(self,batches,guard):
        records = []
        for batch in batches:
            rid = uuid4().hex
            body = json.dumps(batch,sort_keys=True,separators=(",",":"),allow_nan=False)
            record = (rid,body,policy.fingerprint(self.binding,rid,body))
            _verify(record,self.binding)
            records.append(record)
        with self.lock:
            check(records and guard())
            self._open(True)
            with self.db as db:
                db.execute("BEGIN IMMEDIATE")
                _profile(db,self.binding)
                db.executemany("INSERT INTO series VALUES(?,?,?)",records)
                check(guard())
            self.cache = None

    def rows(self,now):
        with self.lock:
            if not self._open():
                return []
            if self.cache is None:
                # Retain previous dates on disk. Keep refresh work bounded on long-lived profiles.
                recent = {}
                for record in self.db.execute("SELECT id,body,digest FROM series ORDER BY rowid DESC LIMIT 120"):
                    batch = _verify(record,self.binding)
                    key = batch["source"],batch["code"],batch["interval"]
                    if key not in recent:
                        recent[key] = market.summary(batch,record[0])
                self.cache = list(recent.values())
            return [dict(row,stale=not market.fresh(row,now)) for row in self.cache]

    def export(self,rid):
        with self.lock:
            check(self._open())
            record = self.db.execute("SELECT id,body,digest FROM series WHERE id=?",(rid,)).fetchone()
            check(record)
            batch = _verify(record,self.binding)
        output = io.StringIO(newline="")
        fields = ("source label code kind unit interval action received_at day at available_at price open high "
                  "low close volume change_pct advances declines unchanged").split()
        writer = csv.DictWriter(output,fieldnames=fields)
        writer.writeheader()
        base = {k:v for k,v in batch.items() if k in fields}
        for row in batch["points"]:
            writer.writerow({**base,**row})
        return output.getvalue().encode("utf-8-sig")

    def close(self):
        with self.lock:
            if self.db is not None:
                self.db.close()
                self.db = None
            self.cache = None


def attach_context(scope,ledger,result):
    """Join at each decision deadline. Backfills and later CSV revisions never backdate a feature."""
    if not result["live"] or not result["rows"]:
        return result
    path = Path(str(scope.db)+".context.sqlite3")
    if not path.exists():
        return result
    check(not path.is_symlink() and path.resolve()==path.absolute() and path.stat().st_nlink==1)
    binding = _binding(scope,ledger)
    deadlines = sorted({instant(row["deadline"]) for row in result["rows"]})
    # Lookups are by source, code and frequency. Never fuse ETFs with their target index.
    by_time = {d:{} for d in deadlines}
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=.5)) as db:
        db.execute("BEGIN")
        guard_archive(db,path)
        _profile(db,binding)
        for record in db.execute("SELECT id,body,digest FROM series ORDER BY rowid"):
            batch = _verify(record,binding)
            if batch["source"]=="demo":
                continue
            points = batch["points"]
            tick = batch["interval"]=="tick"
            # A local import's declared publication time alone cannot prove historical availability.
            first = instant(points[0]["available_at"]) if tick else instant(batch["received_at"])
            if first>deadlines[-1] or instant(points[-1]["at"])<deadlines[0]-timedelta(days=5):
                continue
            key = (batch["source"],batch["code"],batch["interval"])
            for d in deadlines:
                if d<first:
                    continue
                if tick:
                    available = [p for p in points if instant(p["available_at"])<=d]
                    if not available:
                        continue
                    observed = dict(batch,points=available)
                else:
                    observed = batch
                feature = market.summary(observed,record[0])
                if (market.fresh(feature,d) and instant(feature["available_at"])<=d
                        and (key not in by_time[d] or instant(by_time[d][key]["at"])<=instant(feature["at"]))):
                    feature.pop("exportable")
                    by_time[d][key] = feature
    if any(by_time.values()):
        for row in result["rows"]:
            d = instant(row["deadline"])
            row["state"]["market_context"] = list(by_time[d].values())
        result["context_version"] = "observed.v1"
    return result
