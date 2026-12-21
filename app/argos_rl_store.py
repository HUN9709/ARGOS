"""Profile-bound RL job journal and immutable research input snapshots."""
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory
import zlib

from app.argos_rl_data import VERSION, checked, digest, pack, require
from app.argos_scope import guard_archive, policy


def binding(scope,ledger):
    return policy.fingerprint(VERSION,scope.context("research").namespace("history"),ledger)


def _check(valid):
    if not valid:
        raise sqlite3.DatabaseError("학습 기록, 입력 자료 및 프로필을 확인하세요.")


def _info(db,key):
    result = db.execute("SELECT binding,revision,payload,checksum FROM rl_state").fetchall()
    _check(len(result)==1)
    saved,rev,raw,checksum = result[0]
    _check(saved==key and checksum==policy.fingerprint(key,rev,raw))
    state = json.loads(raw)
    _check(state["revision"]==rev and state["version"]==VERSION and type(state["jobs"]) is list)
    ids = set()
    for job in state["jobs"]:
        uid = job["id"]
        _check(re.fullmatch("[a-f0-9]{32}",uid) and uid not in ids
               and job["status"] in ("queued","running","paused","failed","cancelled","completed")
               and checked(job["config"])==job["config"])
        ids.add(uid)
    return state


def _payload(db,key,job):
    row = db.execute("SELECT compressed,checksum FROM rl_inputs WHERE id=?",(job["id"],)).fetchone()
    _check(row and row[1]==policy.fingerprint(key,job["id"],sha256(row[0]).hexdigest()))
    obj = json.loads(zlib.decompress(row[0]))
    _check(obj["config"]==job["config"] and obj["symbol"]==obj["config"]["symbol"]
           and obj["data_id"]==job["data_id"]==digest([VERSION,obj["origin"],obj["symbol"],obj["days"]]))
    return obj


def verify_journal(db,scope,ledger):
    key = binding(scope,ledger)
    state = _info(db,key)
    _check(len(state["jobs"])==db.execute("SELECT COUNT(*) FROM rl_inputs").fetchone()[0])
    count = 0
    for job in state["jobs"]:
        _payload(db,key,job)
        if job["status"]=="completed":
            _check(job["report"]["order_enabled"] is False)
            model = job["config"]["model"]
            expected = ["ppo","recurrent"] if model=="both" else [model]
            _check(sorted(net["strategy"] for net in job["report"]["training"])==expected)
            count += len(expected)
            for net in job["report"]["training"]:
                row = db.execute("SELECT weights FROM rl_weights WHERE id=? AND strategy=?",
                                 (job["id"],net["strategy"])).fetchone()
                _check(row and sha256(row[0]).hexdigest()==net["sha256"])
    _check(db.execute("SELECT COUNT(*) FROM rl_weights").fetchone()[0]==count)


def safe(path):
    _check(path.resolve()==path.absolute() and not path.is_symlink()
           and (not path.exists() or path.is_dir() or path.stat().st_nlink==1))
    return path


class Journal:
    def __init__(self,scope,ledger):
        self.temp = TemporaryDirectory(prefix="argos-rl-") if scope.db==":memory:" else None
        base = Path(self.temp.name)/"test" if self.temp else Path(scope.db)
        self.path = Path(str(base)+".rl.sqlite3")
        self.key = binding(scope,ledger)
        self.root = base.parent/"argos-rl"/self.key
        self.lease = None

    def claim(self):
        if self.lease is not None:
            return
        safe(self.root).mkdir(parents=True,exist_ok=True)
        file = safe(self.root/"queue.lock").open("a+b")
        try:
            if not file.tell():
                file.write(b"1")
                file.flush()
            file.seek(0)
            if os.name=="nt":
                import msvcrt
                msvcrt.locking(file.fileno(),msvcrt.LK_NBLCK,1)
            else:
                import fcntl
                fcntl.flock(file,fcntl.LOCK_EX|fcntl.LOCK_NB)
            self.lease = file
        except BaseException:
            file.close()
            raise

    def directory(self,uid):
        require(re.fullmatch("[0-9a-f]{32}",uid))
        dest = safe(self.root/uid)
        dest.mkdir(parents=True,exist_ok=True)
        for path in dest.iterdir():
            _check(safe(path).is_file())
        return dest

    def _db(self,create=False):
        db = sqlite3.connect(safe(self.path),timeout=1)
        try:
            db.execute("PRAGMA trusted_schema=OFF")
            guard_archive(db,self.path,create=create)
            return db
        except BaseException:
            db.close()
            raise

    def load(self):
        if not self.path.exists():
            return dict(revision=0,jobs=[],version=VERSION)
        with closing(self._db()) as db:
            return _info(db,self.key)

    def input(self,job):
        with closing(self._db()) as db:
            return _payload(db,self.key,job)

    def save(self,state,*,payload=None,complete=None):
        self.claim()
        new = not self.path.exists()
        with closing(self._db(new)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if new:
                db.execute("CREATE TABLE rl_state(binding TEXT PRIMARY KEY,revision INTEGER,payload TEXT,checksum TEXT)")
                db.execute("CREATE TABLE rl_inputs(id TEXT PRIMARY KEY,compressed BLOB,checksum TEXT)")
                db.execute("CREATE TABLE rl_weights(id TEXT,strategy TEXT,weights BLOB,PRIMARY KEY(id,strategy))")
            current = 0 if new else _info(db,self.key)["revision"]
            _check(current==state["revision"])
            if payload is not None:
                uid = state["jobs"][0]["id"]
                raw = zlib.compress(pack(payload),3)
                db.execute("INSERT INTO rl_inputs VALUES(?,?,?)",
                           (uid,raw,policy.fingerprint(self.key,uid,sha256(raw).hexdigest())))
            if complete is not None:
                folder = self.directory(complete["id"])
                policies = set()
                for net in complete["report"]["training"]:
                    name = net["strategy"]
                    _check(name in ("ppo","recurrent") and net["artifact"]==name+".policy.json")
                    path = safe(folder/net["artifact"])
                    _check(0<path.stat().st_size<=32*1024**2)
                    weights = path.read_bytes()
                    _check(sha256(weights).hexdigest()==net["sha256"])
                    db.execute("INSERT INTO rl_weights VALUES(?,?,?)",(complete["id"],name,weights))
                    policies.add(name)
                expected = complete["config"]["model"]
                _check(policies==({"ppo","recurrent"} if expected=="both" else {expected}))
            text = pack(dict(state,revision=current+1)).decode()
            db.execute("INSERT OR REPLACE INTO rl_state VALUES(?,?,?,?)",
                       (self.key,current+1,text,policy.fingerprint(self.key,current+1,text)))
        state["revision"] = current+1

    def export(self,job):
        result = dict(version=VERSION,order_enabled=False,job=job,payload=self.input(job),policies={})
        with closing(self._db()) as db:
            for net in job["report"]["training"]:
                row = db.execute("SELECT weights FROM rl_weights WHERE id=? AND strategy=?",
                                      (job["id"],net["strategy"])).fetchone()
                _check(row and sha256(row[0]).hexdigest()==net["sha256"])
                result["policies"][net["strategy"]] = json.loads(row[0])
        return result

    def close(self):
        if self.lease:
            self.lease.close()
            self.lease = None
        if self.temp:
            self.temp.cleanup()
