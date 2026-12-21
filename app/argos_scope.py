"""Resolve one server-selected local account before opening its ledger and experiment archives."""
from contextlib import closing
from dataclasses import dataclass
import os
from pathlib import Path
import secrets
import sqlite3

from app.argos_modules import load


policy = load("controller.scope")
_ROOT = ".argos-scopes"
_TAGGED = (".lab.sqlite3", ".replay.sqlite3", ".models.sqlite3")
_ARCHIVES = _TAGGED + (".shadow.sqlite3", ".gateway.sqlite3", ".feed.sqlite3",
                       ".observation.sqlite3", ".memory.sqlite3", ".work.sqlite3", ".us.sqlite3", ".context.sqlite3",
                       ".instances.sqlite3", ".depth.sqlite3", ".rl.sqlite3")
_RESERVED = _ARCHIVES + ("-journal", "-wal", "-shm")
_MISMATCH = "계좌 범위와 저장 파일이 일치하지 않습니다. 원본과 백업을 확인하세요."


@dataclass(frozen=True, slots=True)
class AppScope:
    db: Path | str
    owner: str
    account: str
    scope_id: str

    def context(self, purpose, *, experiment=None, conversation=None):
        return policy.Scope(self.owner, "local-paper", self.account, self.scope_id,
                            purpose, experiment, conversation)

    def permits(self, purpose, operation):
        try:
            return self.context(purpose).permits(operation)
        except ValueError:
            return False

    def public(self):
        return dict(owner=self.owner, account=self.account, environment="local-paper",
                    temporary=self.db == ":memory:", scope_id=self.scope_id)

    def draft(self, text, *, source="chat"):
        return self.context("research").draft(text, source=source)


def _base_file(value):
    """A plain ledger path cannot become an alias for an experiment or another profile."""
    if not isinstance(value, (str, Path)) or not str(value):
        raise ValueError("계좌 파일 경로를 확인하세요.")
    path = Path(value)
    reserved = getattr(os.path, "isreserved", None)
    if (not path.name or "\0" in str(path) or (reserved and reserved(path))
            or any(part.endswith((" ", ".")) and part != ".." for part in path.parts)):
        raise ValueError("계좌 파일 경로를 확인하세요.")
    base = path.resolve()
    if (_ROOT in (part.casefold() for part in base.parts)
            or base.name.casefold().endswith(_RESERVED) or base.is_dir()):
        raise ValueError("실험 기록이나 프로필 전용 경로는 계좌 파일로 지정할 수 없습니다.")
    return base


def _check_files(db):
    paths = [db, *(Path(str(db) + suffix) for suffix in _ARCHIVES)]
    for path in paths:
        if path.is_symlink() or (path.exists() and (not path.is_file() or path.stat().st_nlink != 1)):
            raise sqlite3.DatabaseError(_MISMATCH)
    if (not db.exists() or not db.stat().st_size) and any(path.exists() for path in paths[1:]):
        raise sqlite3.DatabaseError("원장이 없는 실험 파일이 있습니다. 계좌 백업을 먼저 확인하세요.")


def _check_profile(db, profile, namespace, *, readonly=False):
    """Keep the legacy ledger untouched and bind new named ledgers to their original account."""
    if not db.exists() or not db.stat().st_size:
        if readonly:
            raise sqlite3.DatabaseError("기존 계좌 원장을 확인하세요.")
        if profile is not None:
            with closing(load("trading.portfolio").Portfolio(db)) as ledger, ledger.db as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("CREATE TABLE argos_profile (profile TEXT PRIMARY KEY, ledger_id TEXT NOT NULL, "
                             "namespace TEXT NOT NULL)")
                conn.execute("INSERT INTO argos_profile SELECT ?, account_id, ? FROM account WHERE id=1",
                             (profile, namespace))
        return
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=.5)) as conn:
        bound = conn.execute("SELECT 1 FROM sqlite_master WHERE name='argos_profile'").fetchone()
        if not bound:
            if profile is not None:
                raise sqlite3.DatabaseError(_MISMATCH)
            return
        if profile is None or conn.execute(
                "SELECT p.profile, p.ledger_id=a.account_id, p.namespace "
                "FROM argos_profile p CROSS JOIN account a").fetchall() != [(profile, 1, namespace)]:
            raise sqlite3.DatabaseError(_MISMATCH)


def guard_archive(conn, path, *, create=False):
    """Tag new named archives once and reject foreign, unbound, or mislabelled copies."""
    if str(path) == ":memory:":
        return
    path = Path(path)
    marked = conn.execute("SELECT 1 FROM sqlite_master WHERE name='argos_archive'").fetchone()
    if path.parent.name.casefold() != _ROOT:
        if marked:
            raise sqlite3.DatabaseError(_MISMATCH)
        return  # Default and pre-4.5.2 archives retain their original schema.
    suffix = next((k for k in _ARCHIVES if path.name.casefold().endswith(k)), None)
    if suffix is None or path.resolve() != path.absolute() or path.stat().st_nlink != 1:
        raise sqlite3.DatabaseError(_MISMATCH)
    db = path.with_name(path.name[:-len(suffix)])
    with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=.5)) as ledger:
        rows = ledger.execute("SELECT p.namespace, p.ledger_id FROM argos_profile p "
                              "JOIN account a ON a.account_id=p.ledger_id WHERE p.profile=?",
                              (db.stem,)).fetchall()
    if len(rows) != 1:
        raise sqlite3.DatabaseError(_MISMATCH)
    expected = (*rows[0], suffix)
    if marked:
        if conn.execute("SELECT namespace,ledger_id,kind FROM argos_archive").fetchall() != [expected]:
            raise sqlite3.DatabaseError(_MISMATCH)
    elif create and not conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("CREATE TABLE argos_archive (namespace TEXT PRIMARY KEY, "
                         "ledger_id TEXT NOT NULL, kind TEXT NOT NULL)")
            conn.execute("INSERT INTO argos_archive VALUES(?,?,?)", expected)
    else:
        raise sqlite3.DatabaseError(_MISMATCH)


def open_scope(db, *, owner="local", account="default", readonly=False):
    """Only launcher arguments select the owner and account. No browser request can rebind them."""
    policy.alias(owner)
    policy.alias(account)
    if str(db) == ":memory:":
        if readonly:
            raise ValueError("디스크에 저장된 계좌 원장을 지정하세요.")
        return AppScope(":memory:", owner, account, secrets.token_hex(32))
    base = _base_file(db)
    root = policy.fingerprint("local-paper", os.path.normcase(str(base)), owner, account)
    profile = None
    path = base
    if (owner, account) != ("local", "default"):
        # A digest keeps aliases out of file names and avoids case-folding and path traversal.
        profile = policy.fingerprint("local-paper", os.path.normcase(base.name), owner, account)
        directory = base.parent / _ROOT
        if directory.is_symlink() or directory.resolve() != directory:
            raise sqlite3.DatabaseError(_MISMATCH)
        if not readonly:
            directory.mkdir(parents=True, exist_ok=True)
        path = directory / (profile + ".sqlite3")
    _check_files(path)
    scope = AppScope(path, owner, account, root)
    _check_profile(path, profile, scope.context("research").namespace("history"), readonly=readonly)
    # Other archives validate their own bindings on use.
    for suffix in _TAGGED:
        archive = Path(str(path) + suffix)
        if archive.exists():
            with closing(sqlite3.connect(archive.as_uri() + "?mode=ro", uri=True, timeout=.5)) as conn:
                guard_archive(conn, archive)
    return scope
