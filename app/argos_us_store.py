"""Profile-bound US research data. Never persist trading credentials, account IDs or balances."""
from contextlib import closing
import csv
import io
import json
from pathlib import Path
import sqlite3
from threading import RLock

from app.argos_modules import load
from app.argos_scope import guard_archive, policy

sessions = load("data.sessions")
book = load("trading.us_book")


def _binding(scope, ledger_id):
    return policy.fingerprint("us-v1",scope.context("research").namespace("history"),ledger_id)


def _check(condition):
    if not condition:
        raise ValueError("미국 모의 자료의 버전 또는 계좌가 일치하지 않습니다.")


def _settings(settings):
    _check(set(settings) == {"symbols","fx","day"})
    sessions.watch(settings["symbols"])
    fx = settings["fx"]
    if fx["rate"]:
        _check(book.convert(**fx) == fx)
        sessions.instant(fx["at"])
    else:
        _check(fx == dict(rate="",fee_bps=0,at=None))
    if settings["day"]:
        _check(sessions.session(settings["day"]))


def _read(binding, record):
    vendor, symbol, day, body, digest = record
    _check(digest == policy.fingerprint(binding,vendor,symbol,day,body))
    bars = json.loads(body)
    _check(bars == sessions.normalize(vendor,symbol,day,bars))
    return bars


def _profile(db,binding):
    (saved,n,data,digest), = db.execute("SELECT * FROM profile")
    _check(saved == binding and digest == policy.fingerprint(binding,n,data))
    settings = json.loads(data)
    _settings(settings)
    return n,settings


def verify_us(db,scope,ledger_id):
    binding = _binding(scope,ledger_id)
    _profile(db,binding)
    for row in db.execute("SELECT * FROM candles"):
        _read(binding,row)


class Archive:
    def __init__(self,scope,ledger_id):
        self.path = ":memory:" if scope.db == ":memory:" else str(scope.db)+".us.sqlite3"
        self.binding = _binding(scope,ledger_id)
        self.lock = RLock()
        self.db = None
        self.version = 0
        self.settings = dict(symbols=["AAPL"],fx=dict(rate="",fee_bps=0,at=None),day="")

    def open(self):
        if self.db is not None:
            return
        if self.path != ":memory:":
            path = Path(self.path)
            _check(not path.is_symlink() and (not path.exists() or path.stat().st_nlink == 1))
        conn = sqlite3.connect(self.path,timeout=.4,check_same_thread=False)
        try:
            guard_archive(conn,self.path,create=True)
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name!='argos_archive'").fetchone():
                    conn.execute("CREATE TABLE profile(binding TEXT PRIMARY KEY,rev INTEGER,data TEXT,digest TEXT)")
                    conn.execute("CREATE TABLE candles(provider TEXT,symbol TEXT,day TEXT,data TEXT,digest TEXT,"
                                 "PRIMARY KEY(provider,symbol,day))")
                    self._set(conn,0,self.settings)
                self.version,self.settings = _profile(conn,self.binding)
            self.db = conn
        except BaseException:
            conn.close()
            raise

    def _set(self,db,n,settings):
        _settings(settings)
        body = json.dumps(settings,sort_keys=True)
        db.execute("INSERT OR REPLACE INTO profile VALUES(?,?,?,?)",
                   (self.binding,n,body,policy.fingerprint(self.binding,n,body)))

    def load(self):
        with self.lock:
            if self.db is None and (self.path == ":memory:" or Path(self.path).exists()):
                self.open()
            return self.settings

    def commit(self,settings,batches=(),guard=lambda: True,expected=None):
        with self.lock:
            if expected is None:
                expected = self.version
            self.open()
            with self.db as conn:
                conn.execute("BEGIN IMMEDIATE")
                _check(_profile(conn,self.binding)[0] == expected == self.version)
                for bars in batches:
                    row = bars[0]
                    key = (row["provider"],row["symbol"],row["day"])
                    body = json.dumps(bars,sort_keys=True,separators=(",",":"))
                    record = (*key,body,policy.fingerprint(self.binding,*key,body))
                    _read(self.binding,record)
                    prior = conn.execute("SELECT digest FROM candles WHERE provider=? AND symbol=? AND day=?",key).fetchone()
                    # A different answer for the same session must not silently rewrite a training input.
                    if prior and prior[0] != record[-1]:
                        raise ValueError("같은 거래일의 분봉이 기존 자료와 다릅니다.")
                    conn.execute("INSERT OR IGNORE INTO candles VALUES(?,?,?,?,?)",record)
                self._set(conn,self.version+1,settings)
                _check(guard())
            self.version += 1
            self.settings = settings

    def read(self,provider,symbol,day):
        with self.lock:
            if self.db is None:
                return []
            row = self.db.execute("SELECT * FROM candles WHERE provider=? AND symbol=? AND day=?",
                                  (provider,symbol,day)).fetchone()
            return _read(self.binding,row) if row else []

    def export(self,provider,symbol,day):
        bars = self.read(provider,symbol,day)
        _check(bars)
        stream = io.StringIO(newline="")
        writer = csv.DictWriter(stream,fieldnames="market provider symbol currency day at open high low close volume".split())
        writer.writeheader()
        writer.writerows(bars)
        return stream.getvalue().encode("utf-8-sig")

    def close(self):
        with self.lock:
            if self.db is not None:
                self.db.close()
                self.db = None
