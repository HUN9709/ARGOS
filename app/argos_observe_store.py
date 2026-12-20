"""Profile-bound observation journal. Paper accounts and market data are never written here."""
from contextlib import contextmanager
from datetime import datetime, timedelta
import hashlib
import json
from pathlib import Path
import sqlite3
import threading
import zlib

from app.argos_feed_archive import pack
from app.argos_scope import guard_archive, policy


BAD = "관찰 기록과 계좌 또는 검증값이 일치하지 않습니다."


class Journal:
    def __init__(self, scope, ledger_id, *, readonly=False):
        self.readonly = readonly
        self.binding = policy.fingerprint("observation.v1", scope.context("observation").namespace("history"), ledger_id)
        self.path = ":memory:" if scope.db == ":memory:" else str(scope.db) + ".observation.sqlite3"
        self.conn = None
        self.lock = threading.RLock()

    def close(self):
        with self.lock:
            if self.conn:
                self.conn.close()
                self.conn = None

    @contextmanager
    def transaction(self, write=False):
        with self.lock:
            if write and self.readonly:
                raise sqlite3.OperationalError(BAD)
            if self.conn is None:
                path = Path(self.path)
                if self.path != ":memory:":
                    if path.is_symlink() or path.resolve() != path or (path.exists() and path.stat().st_nlink != 1):
                        raise sqlite3.DatabaseError(BAD)
                    if not write and not path.exists():
                        yield None
                        return
                uri = path.as_uri() + "?mode=ro" if self.readonly else self.path
                db = sqlite3.connect(uri, uri=self.readonly, check_same_thread=False, timeout=.35)
                try:
                    guard_archive(db, self.path, create=not self.readonly)
                    with db:
                        db.execute("BEGIN" if self.readonly else "BEGIN IMMEDIATE")
                        names = {x[0] for x in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                        if not self.readonly and not names - {"argos_archive"}:
                            db.execute("CREATE TABLE profile (binding TEXT PRIMARY KEY)")
                            db.execute("INSERT INTO profile VALUES (?)", (self.binding,))
                            db.execute("""CREATE TABLE decisions(id TEXT PRIMARY KEY, source TEXT NOT NULL,
                                        started TEXT NOT NULL, complete INTEGER NOT NULL, seq INTEGER NOT NULL,
                                        body BLOB NOT NULL, digest BLOB NOT NULL)""")
                            db.execute("CREATE TABLE used (decision TEXT PRIMARY KEY, run TEXT UNIQUE NOT NULL)")
                            db.execute("""CREATE TABLE notices(key TEXT PRIMARY KEY, at TEXT NOT NULL,
                                       message TEXT NOT NULL, delivered INTEGER NOT NULL)""")
                        if db.execute("SELECT binding FROM profile").fetchall() != [(self.binding,)]:
                            raise sqlite3.DatabaseError(BAD)
                except BaseException:
                    db.close()
                    raise
                self.conn = db
            with self.conn as db:
                if write:
                    db.execute("BEGIN IMMEDIATE")
                yield db

    def _digest(self, rid, blob):
        return hashlib.sha256((self.binding + rid).encode() + blob).digest()

    def _decode(self, row):
        if not row:
            raise ValueError(BAD)
        rid, source, started, complete, seq, blob, digest = row
        if self._digest(rid, blob) != digest:
            raise ValueError(BAD)
        entry = json.loads(zlib.decompress(blob))
        r = entry["report"]
        if ((r["run_id"], r["source"], r["started"], r["complete"], r["last_seq"])
                != (rid, source, started, bool(complete), seq)):
            raise ValueError(BAD)
        return entry

    def read(self, rid=None):
        with self.transaction() as db:
            if db is None:
                if rid:
                    raise ValueError(BAD)
                return None
            if rid:
                row = db.execute("SELECT * FROM decisions WHERE id=?", (rid,)).fetchone()
            else:
                row = db.execute("SELECT * FROM decisions ORDER BY rowid DESC LIMIT 1").fetchone()
                if not row:
                    return None
            return self._decode(row)

    def recent(self):
        with self.transaction() as db:
            return [] if db is None else [
                dict(run_id=i, source=s, started=t, complete=bool(c)) for i, s, t, c in
                db.execute("SELECT id,source,started,complete FROM decisions ORDER BY rowid DESC LIMIT 20")]

    def used(self):
        with self.transaction() as db:
            return [] if db is None else [k for k, in db.execute("SELECT decision FROM used")]

    def save(self, entry):
        r = entry["report"]
        rid, seq = r["run_id"], r["last_seq"]
        blob = zlib.compress(pack(entry), 2)
        digest = self._digest(rid, blob)
        with self.transaction(True) as db:
            prior = db.execute("SELECT * FROM decisions WHERE id=?", (rid,)).fetchone()
            if prior:
                old = self._decode(prior)
                if (old["session"] != entry["session"] or old["report"]["complete"] or prior[4] >= seq
                        or old["report"]["evaluation"]["account"] != r["evaluation"]["account"]):
                    raise ValueError(BAD)
                db.execute("UPDATE decisions SET complete=?, seq=?, body=?, digest=? WHERE id=?",
                           (r["complete"], seq, blob, digest, rid))
            else:
                db.execute("INSERT INTO decisions VALUES (?,?,?,?,?,?,?)",
                           (rid, r["source"], r["started"], r["complete"], seq, blob, digest))
            rehearsal = r["rehearsal"]
            if rehearsal and rehearsal.get("decision_id"):
                db.execute("INSERT INTO used VALUES (?,?)", (rehearsal["decision_id"], rid))

    def notice(self, key, stamp, message):
        with self.transaction(True) as db:
            db.execute("INSERT OR IGNORE INTO notices VALUES(?,?,?,0)", (key, stamp, message))

    def begin_review(self, rid):
        """Withdraw a prior successful check before touching potentially damaged inputs."""
        with self.transaction(True) as db:
            prior = self._decode(db.execute("SELECT * FROM decisions WHERE id=?", (rid,)).fetchone())
            report = prior["report"]
            if report["verified"]:
                report.update(verified=False, observation_passed=False, counterfactuals=[])
                report["assessment"].update(passed=False, reason="저장 원본 재검증 필요")
                blob = zlib.compress(pack(prior), 2)
                db.execute("UPDATE decisions SET body=?, digest=? WHERE id=?", (blob, self._digest(rid, blob), rid))
            return prior

    def verified(self, original, updated):
        # Replace only verification metadata. Original inputs, receipts and decisions stay immutable.
        rid = updated["run_id"]
        fixed = ("run_id", "started", "source", "complete", "last_seq", "segments", "evaluation",
                 "rehearsal", "gaps", "quality", "observed_before_stop")
        with self.transaction(True) as db:
            prior = self._decode(db.execute("SELECT * FROM decisions WHERE id=?", (rid,)).fetchone())
            if (prior["session"] != original["session"] or not updated["verified"]
                    or any(pack(prior["report"][key]) != pack(updated[key]) for key in fixed)):
                raise ValueError(BAD)
            blob = zlib.compress(pack(dict(prior, report=updated)), 2)
            db.execute("UPDATE decisions SET body=?, digest=? WHERE id=?", (blob, self._digest(rid, blob), rid))

    def deliver(self, notify):
        # The local recipient uses the event key for idempotency, including on recovery.
        with self.transaction() as db:
            pending = [] if db is None else db.execute(
                "SELECT key,message FROM notices WHERE delivered=0 ORDER BY rowid LIMIT 20").fetchall()
        for key, message in pending:
            notify(key, message)
            with self.transaction(True) as db:
                db.execute("UPDATE notices SET delivered=1 WHERE key=?", (key,))

    def events(self):
        with self.transaction() as db:
            return [] if db is None else [dict(at=at, message=m, delivered=bool(ok)) for at, m, ok in
                db.execute("SELECT at,message,delivered FROM notices ORDER BY rowid DESC LIMIT 20")]


class Hypothetical:
    """Find one later print per non-buy during verified replay only. Never feed it to the strategy."""
    def __init__(self, evaluation):
        self.entries = {}
        self.prices = {}
        self.account = evaluation["account"]
        for row in evaluation["rows"]:
            if row["action"] == "buy":
                continue
            end = datetime.fromisoformat(row["occurred"])
            self.entries[row["symbol"], end] = (row["decision_id"], row["cutoff_seq"],
                datetime.fromisoformat(row["completed_at"] or row["deadline"]))

    def accept(self, tick):
        if tick["kind"] != "tick" or tick["duplicate"] or tick["version"] != 1:
            return
        stamp = datetime.fromisoformat(tick["occurred"])
        key = tick["symbol"], stamp.replace(minute=stamp.minute // 5 * 5, second=0, microsecond=0)
        if key in self.entries and key not in self.prices:
            _, seq, after = self.entries[key]
            if stamp > after and tick["seq"] > seq:
                self.prices[key] = tick["price"]

    def results(self, feed):
        close = {(d["symbol"], datetime.fromisoformat(d["occurred"])): d["bar"]["close"]
                 for d in feed["decisions"] if d["eligible"]}
        results = []
        for key, (identity, _, _) in self.entries.items():
            price = self.prices.get(key)
            exit_price = close.get((key[0], key[1] + timedelta(minutes=5)))
            pnl = None
            if price and exit_price:
                fee, tax = self.account["fee_bps"], self.account["tax_bps"]
                pnl = (exit_price - price - price * fee // 10000 - exit_price * fee // 10000
                       - exit_price * tax // 10000)
            results.append(dict(decision_id=identity, symbol=key[0], entry=price, exit=exit_price, net=pnl))
        return results
