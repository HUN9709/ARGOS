"""Profile-bound workspace. One committed generation contains recipes, SOI and research runs."""
import json
from pathlib import Path
import sqlite3

from app.argos_scope import guard_archive, policy


class Conflict(ValueError):
    pass


def _binding(scope, ledger_id):
    return policy.fingerprint("instances.v1", scope.context("research").namespace("history"), ledger_id)


def _read(db, binding):
    rows = db.execute("SELECT binding,revision,payload,digest FROM workspace").fetchall()
    if len(rows) == 1:
        key, revision, data, digest = rows[0]
        if key == binding and digest == policy.fingerprint(binding, revision, data):
            state = json.loads(data)
            if (state["revision"] == revision and state["format"] == "instances.v1"
                    and all(type(state[k]) is list for k in ("recipes", "instances", "requests"))):
                return state
    raise sqlite3.DatabaseError("운용 설정의 저장 범위와 무결성을 확인하세요.")


def verify_workspace(db, scope, ledger_id):
    _read(db, _binding(scope, ledger_id))


def empty():
    return dict(format="instances.v1", revision=0, recipes=[], instances=[], presets={}, requests=[])


class Workspace:
    def __init__(self, scope, ledger_id):
        self.binding = _binding(scope, ledger_id)
        self.path = None if scope.db == ":memory:" else Path(str(scope.db)+".instances.sqlite3")
        self.db = None

    def _open(self):
        if self.db is None:
            path = self.path
            if path and (path.resolve() != path.absolute() or path.is_symlink()
                         or (path.exists() and path.stat().st_nlink != 1)):
                raise sqlite3.DatabaseError
            exists = bool(path and path.exists())
            db = sqlite3.connect(path or ":memory:", timeout=.4)
            db.execute("PRAGMA trusted_schema=OFF")
            try:
                guard_archive(db, path or ":memory:", create=not exists)
                if not exists:
                    with db:
                        db.execute("BEGIN IMMEDIATE")
                        db.execute("CREATE TABLE workspace(binding TEXT PRIMARY KEY, revision INTEGER, "
                                   "payload TEXT, digest TEXT)")
                        self._write(db, empty())
                self.db = db
            except BaseException:
                db.close()
                raise
        return self.db

    def load(self):
        if self.db is None and not (self.path and self.path.exists()):
            return empty()
        return _read(self._open(), self.binding)

    def _write(self, db, state):
        text = json.dumps(state, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",",":"))
        rev = state["revision"]
        db.execute("INSERT OR REPLACE INTO workspace VALUES (?,?,?,?)",
                   (self.binding, rev, text, policy.fingerprint(self.binding, rev, text)))

    def save(self, state):
        with self._open() as db:
            db.execute("BEGIN IMMEDIATE")
            if _read(db, self.binding)["revision"] != state["revision"]:
                raise Conflict("다른 화면에서 설정이 변경됐습니다. 다시 불러오세요.")
            state["revision"] += 1
            self._write(db, state)

    def close(self):
        if self.db is not None:
            self.db.close()
            self.db = None
