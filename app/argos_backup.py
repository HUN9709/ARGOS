"""Closed-profile snapshots. No broker, key store, app startup or recovery-in-place."""
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import tempfile

from app.argos_audit import PaperJournal
from app.argos_modules import load
from argos_replay import _digest
from app.argos_scope import AppScope, _ARCHIVES, _ROOT, _base_file, policy


VERSION = "argos.backup.v1"
KEEP_AUTO = 5
RESERVE = 64 * 1024 ** 2
_STORE = ".argos-backups"
_MANIFEST = "manifest.json"
_ID = re.compile(r"[a-f0-9]{64}")
_KINDS = {"ledger": "", **{suffix.split(".")[1]: suffix for suffix in _ARCHIVES}}
_TABLES = dict(ledger="account positions orders fills movements daily",
               gateway="exercise", feed="feed_scope runs batches",
               observation="profile decisions used notices", memory="profile turns summaries analysis",
               work="marker jobs attempts targets disabled", shadow="runs", lab="runs failures",
               replay="runs", models="revisions", us="profile candles", context="profile series",
               instances="workspace", depth="catalog", rl="rl_state rl_inputs rl_weights")
_OPTIONAL = dict(ledger="paper_config paper_activity", replay="executions", models="previews", feed="segments",
                 lab="studio_models studio_log study46_log forward_log history_datasets history_chunks "
                     "history_bulk_jobs history_bulk_rows")
_MESSAGES = {
    "temporary": "메모리 계좌는 백업하지 않습니다.",
    "disabled": "이번 실행의 종료 시 자동 백업이 꺼져 있습니다.",
    "empty": "저장된 백업이 없습니다.",
    "saved": "검증된 백업을 저장했습니다.",
    "unchanged": "직전 자동 백업과 같은 내용입니다.",
    "full": "백업 공간이 부족합니다. 기존 자료는 유지했습니다.",
    "failed": "백업 저장소, 계좌 범위 또는 파일 무결성을 확인하세요.",
}


class BackupError(ValueError):
    """Fixed local diagnostics, with no database paths, user content or credentials."""


def _require(ok, message=_MESSAGES["failed"]):
    if not ok:
        raise BackupError(message)


def profile(db, *, owner="local", account="default"):
    """Resolve the original identity even if the source databases have been lost."""
    _require(str(db) != ":memory:" and not Path(db).is_symlink())
    base = _base_file(db)
    policy.alias(owner)
    policy.alias(account)
    scope_id = policy.fingerprint("local-paper", os.path.normcase(str(base)), owner, account)
    path = base
    if (owner, account) != ("local", "default"):
        stem = policy.fingerprint("local-paper", os.path.normcase(base.name), owner, account)
        path = base.parent / _ROOT / (stem + ".sqlite3")
    return AppScope(path, owner, account, scope_id)


def _plain(path, *, directory=False):
    _require(path.resolve() == path.absolute() and not path.is_symlink() and not path.is_junction())
    if directory:
        _require(path.is_dir())
    else:
        _require(path.is_file() and path.stat().st_nlink == 1)
    return path


def _root(scope, *, create=False):
    _require(scope.db != ":memory:" and _ID.fullmatch(scope.scope_id))
    parent = scope.db.parent
    if parent.name.casefold() == _ROOT:
        if os.path.lexists(parent):
            _plain(parent, directory=True)
        parent = parent.parent
    _plain(parent, directory=True)
    for name in (_STORE, scope.scope_id[:24]):
        parent = parent / name
        if create:
            parent.mkdir(exist_ok=True, mode=0o700)
        if os.path.lexists(parent):
            _plain(parent, directory=True)
    return parent


def _regular(path):
    st = _plain(path).stat()
    _require(st.st_size > 0)
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns


def _sources(scope):
    paths = {kind: Path(str(scope.db) + suffix) for kind, suffix in _KINDS.items()}
    files = {}
    for kind, path in paths.items():
        _require(not any(os.path.lexists(str(path) + ext) for ext in ("-wal", "-shm", "-journal")),
                 "활성 SQLite 작업 또는 복구할 저널이 남아 있습니다. 앱 종료 후 다시 확인하세요.")
        if os.path.lexists(path):
            files[kind] = (path, _regular(path))
    _require("ledger" in files and ("work" in files) == ("memory" in files))
    return files


def _read(path):
    conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=.25)
    try:
        conn.execute("PRAGMA trusted_schema=OFF")
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
        _require(conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete")
        return conn
    except BaseException:
        conn.close()
        raise


def _tables(db, kind, named):
    actual = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    expected = set(_TABLES[kind].split())
    if named and kind != "shadow":
        expected.add("argos_profile" if kind == "ledger" else "argos_archive")
    _require(expected <= actual <= expected.union(_OPTIONAL.get(kind, "").split()))
    _require(not db.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' LIMIT 1").fetchone())
    _require(db.execute("PRAGMA integrity_check(1)").fetchall() == [("ok",)])
    _require(not db.execute("PRAGMA foreign_key_check").fetchone())
    return actual


def _validate(scope, paths):
    """Check structure, paper receipts, profile/ledger bindings and the revocation pair."""
    named = scope.db.parent.name.casefold() == _ROOT
    research = scope.context("research").namespace("history")
    with closing(_read(paths["ledger"])) as db:
        tables = _tables(db, "ledger", named)
        portfolio = load("trading.portfolio")
        _require(db.execute("PRAGMA application_id").fetchone() == (portfolio.APPLICATION_ID,))
        _require(db.execute("PRAGMA user_version").fetchone() == (2,))
        (ledger_id,), = db.execute("SELECT account_id FROM account")
        _require(isinstance(ledger_id, str) and re.fullmatch("[a-f0-9]{32}", ledger_id))
        if named:
            _require(db.execute("SELECT profile,ledger_id,namespace FROM argos_profile").fetchall()
                     == [(scope.db.stem, ledger_id, research)])
        _require(("paper_config" in tables) == ("paper_activity" in tables))
        with closing(portfolio.Portfolio(":memory:")) as ledger:
            db.backup(ledger.db)
            ledger.snapshot()
            if "paper_config" in tables:
                PaperJournal(ledger, {}).verify()

    markers = set()
    for kind, path in paths.items():
        if kind == "ledger":
            continue
        with closing(_read(path)) as db:
            _tables(db, kind, named)
            if named and kind != "shadow":
                _require(db.execute("SELECT namespace,ledger_id,kind FROM argos_archive").fetchall()
                         == [(research, ledger_id, _KINDS[kind])])
            if kind == "rl":
                from app.argos_rl_store import verify_journal
                verify_journal(db, scope, ledger_id)
            elif kind == "depth":
                from app.argos_storage import verify_catalog
                verify_catalog(db, scope, ledger_id)
            elif kind == "instances":
                from app.argos_instance_store import verify_workspace
                verify_workspace(db, scope, ledger_id)
            elif kind == "context":
                from app.argos_context_store import verify_archive
                verify_archive(db,scope,ledger_id)
            elif kind == "us":
                from app.argos_us_store import verify_us
                verify_us(db, scope, ledger_id)
            elif kind in ("feed", "observation"):
                binding = policy.fingerprint(kind + ".v1", scope.context(kind).namespace("history"), ledger_id)
                table = "feed_scope" if kind == "feed" else "profile"
                _require(db.execute(f"SELECT binding FROM {table}").fetchall() == [(binding,)])
            elif kind == "gateway":
                binding = scope.context("gateway").namespace("history") + "/" + ledger_id
                (saved, revision, payload, image, digest), = db.execute(
                    "SELECT binding,revision,payload,ledger,digest FROM exercise")
                _require(saved == binding and hashlib.sha256(
                    f"{binding}/{revision}/{payload}".encode() + image).hexdigest() == digest)
            elif kind == "shadow":
                identity = _digest([research, ledger_id, "shadow"])
                _require(not db.execute("SELECT 1 FROM runs WHERE scope IS NOT ? LIMIT 1", (identity,)).fetchone())
            elif kind in ("memory", "work"):
                table = "profile" if kind == "memory" else "marker"
                (binding, epoch), = db.execute(f"SELECT binding,epoch FROM {table}")
                raw = scope.context("research", conversation="general").namespace("raw")
                _require(binding == policy.fingerprint("memory.v1", raw, ledger_id) and epoch)
                markers.add(epoch)
    _require(("memory" in paths) == ("work" in paths) and len(markers) <= 1,
             "기억과 작업 기록의 철회 시점이 다릅니다.")
    return policy.fingerprint("backup.ledger", ledger_id), next(iter(markers), None)


def _hash(path):
    with path.open("rb") as src:
        return hashlib.file_digest(src, "sha256").hexdigest()


def _copy(path, dest):
    with path.open("rb") as source, dest.open("xb") as target:
        shutil.copyfileobj(source, target, length=1024 * 1024)
        target.flush()
        os.fsync(target.fileno())


def _encode(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")


def _manifest(scope, name):
    _require(isinstance(name, str) and _ID.fullmatch(name))
    folder = _plain(_root(scope) / name, directory=True)
    path = _plain(folder / _MANIFEST)
    _require(0 < path.stat().st_size <= 16384)
    raw = path.read_bytes()
    _require(hashlib.sha256(raw).hexdigest() == name)
    info = json.loads(raw)
    _require(_encode(info) == raw and set(info) == {"format", "scope", "ledger", "created", "auto", "files"})
    _require(info["format"] == VERSION and info["scope"] == scope.scope_id and _ID.fullmatch(info["ledger"]))
    _require(type(info["auto"]) is bool)
    stamp = datetime.fromisoformat(info["created"])
    _require(stamp.tzinfo == timezone.utc and stamp.isoformat(timespec="microseconds") == info["created"])
    files = info["files"]
    _require(type(files) is dict and "ledger" in files and files.keys() <= _KINDS.keys())
    _require({child.name for child in folder.iterdir()} == {_MANIFEST, *(k+".sqlite3" for k in files)})
    for kind, meta in files.items():
        size = _regular(folder / (kind + ".sqlite3"))[2]
        _require(set(meta) == {"bytes", "sha256"} and type(meta["bytes"]) is int
                 and size == meta["bytes"] and _ID.fullmatch(meta["sha256"]))
    return info


def _public(name, info):
    return dict(id=name, created=info["created"], auto=info["auto"], files=len(info["files"]),
                bytes=sum(item["bytes"] for item in info["files"].values()))


def _scan(scope):
    """One damaged folder must not hide older recovery points or block a fresh snapshot."""
    root = _root(scope)
    result, damaged = [], 0
    if root.exists():
        for folder in root.iterdir():
            if _ID.fullmatch(folder.name):
                try:
                    result.append(_public(folder.name, _manifest(scope, folder.name)))
                except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
                    damaged += 1
    return sorted(result, key=lambda x: x["created"], reverse=True), damaged


def catalog(scope):
    """List structural metadata only. A listing never implies a full payload check."""
    return _scan(scope)[0]


def _verify_files(scope, info, paths):
    _require(paths.keys() == info["files"].keys())
    for kind, path in paths.items():
        meta = info["files"][kind]
        _require(_regular(path)[2] == meta["bytes"] and _hash(path) == meta["sha256"])
    ledger, marker = _validate(scope, paths)
    _require(ledger == info["ledger"])
    return marker


def _payload(scope, name, info):
    return {kind: _root(scope) / name / (kind + ".sqlite3") for kind in info["files"]}


def verify(scope, name):
    info = _manifest(scope, name)
    _verify_files(scope, info, _payload(scope, name, info))
    return _public(name, info)


@contextmanager
def _staging(parent, allowed):
    # A successful publish renames this entire private directory. mkdtemp never reuses a name.
    stage = Path(tempfile.mkdtemp(dir=parent, prefix=".pending-"))
    try:
        yield stage
    finally:
        if stage.exists():
            _plain(stage, directory=True)
            for name in allowed:
                path = stage / name
                if os.path.lexists(path):
                    _plain(path).unlink()
            if os.path.lexists(stage / _ROOT):
                _plain(stage / _ROOT, directory=True).rmdir()
            stage.rmdir()


def _prune(scope):
    """Only complete, independently verified automatic sets can rotate out."""
    snapshots = [row for row in catalog(scope) if row["auto"]]
    for row in snapshots[KEEP_AUTO:]:
        name = row["id"]
        info = _manifest(scope, name)
        _require(info["auto"])
        verify(scope, name)
        folder = _root(scope) / name
        expired = folder.with_name(".retired-" + secrets.token_hex(16))
        folder.rename(expired)
        for kind in info["files"]:
            _plain(expired / (kind + ".sqlite3")).unlink()
        _plain(expired / _MANIFEST).unlink()
        expired.rmdir()


def create(scope, *, auto=False):
    """Hold simultaneous read locks over every rollback-journal DB until capture is sealed."""
    root = _root(scope, create=True)
    files = _sources(scope)
    with ExitStack() as stack:
        for source, _ in files.values():
            stack.enter_context(closing(_read(source)))
        _require(files == _sources(scope))
        records = {kind: dict(bytes=stamp[2], sha256=_hash(source))
                   for kind, (source, stamp) in files.items()}
        if auto:
            previous = next((row for row in catalog(scope) if row["auto"]), None)
            if previous and records == _manifest(scope, previous["id"])["files"]:
                try:
                    verify(scope, previous["id"])
                except BackupError:
                    pass  # Preserve the damaged payload but create a new, verified one.
                else:
                    return dict(previous, status="unchanged")
        if shutil.disk_usage(root).free < RESERVE + sum(meta["bytes"] for meta in records.values()):
            raise BackupError(_MESSAGES["full"])
        with _staging(root, {_MANIFEST, *(kind + ".sqlite3" for kind in files)}) as stage:
            paths = {}
            for kind, (source, _) in files.items():
                paths[kind] = stage / (kind + ".sqlite3")
                _copy(source, paths[kind])
                _require(_hash(paths[kind]) == records[kind]["sha256"])
            ledger, _ = _validate(scope, paths)
            _require(files == _sources(scope))
            info = dict(format=VERSION, scope=scope.scope_id, ledger=ledger, auto=auto, files=records,
                        created=datetime.now(timezone.utc).isoformat(timespec="microseconds"))
            raw = _encode(info)
            name = hashlib.sha256(raw).hexdigest()
            with (stage / _MANIFEST).open("xb") as handle:
                handle.write(raw)
                handle.flush()
                os.fsync(handle.fileno())
            _require(not os.path.lexists(root / name))
            stage.rename(root / name)
    if auto:
        _prune(scope)
    return dict(_public(name, info), status="saved")


def _summary(code, rows=(), *, enabled=True):
    return dict(status=code, enabled=enabled, message=_MESSAGES[code], count=len(rows),
                bytes=sum(row["bytes"] for row in rows), latest=rows[0]["id"] if rows else None,
                created=rows[0]["created"] if rows else None)


def status(scope, *, enabled=True):
    if scope.db == ":memory:":
        return _summary("temporary", enabled=False)
    try:
        rows, damaged = _scan(scope)
        code = "saved" if rows else "empty"
        marker = _root(scope) / "last.txt"
        if os.path.lexists(marker):
            _require(_plain(marker).stat().st_size < 32)
            result = marker.read_text("ascii")
            _require(result in _MESSAGES)
            if rows or result in ("failed", "full"):
                code = result
        return _summary("failed" if damaged else code if enabled else "disabled", rows, enabled=enabled)
    except Exception:
        return _summary("failed", enabled=enabled)


def automatic(scope, *, enabled=True):
    """Call after a clean shutdown. A backup failure must never reactivate the application."""
    if not enabled or scope.db == ":memory:":
        return status(scope, enabled=enabled)
    try:
        code = create(scope, auto=True)["status"]
    except Exception as exc:
        code = "full" if isinstance(exc, BackupError) and str(exc) == _MESSAGES["full"] else "failed"
    try:
        root = _root(scope, create=True)
        marker = root / "last.txt"
        if os.path.lexists(marker):
            _plain(marker)
        with _staging(root, {"result"}) as stage:
            with (stage / "result").open("x", encoding="ascii") as target:
                target.write(code)
            (stage / "result").replace(marker)
        return status(scope)
    except Exception:
        return _summary("failed")


def _current(scope, info, marker):
    """A valid old memory pair must not undo a later local revocation."""
    if os.path.lexists(scope.db):
        with closing(_read(_plain(scope.db))) as db:
            (ledger_id,), = db.execute("SELECT account_id FROM account")
            _require(policy.fingerprint("backup.ledger", ledger_id) == info["ledger"],
                     "기존 원장과 다른 계좌의 백업입니다.")
    if not marker:
        return
    for kind, table in (("memory", "profile"), ("work", "marker")):
        path = Path(str(scope.db) + _KINDS[kind])
        _require(path.exists(), "최신 철회 이력이 없습니다. 기억·작업을 제외하고 복구하세요.")
        with closing(_read(_plain(path))) as db:
            _require(db.execute(f"SELECT epoch FROM {table}").fetchall() == [(marker,)],
                     "백업 후 기억 철회 이력이 다릅니다. 기억·작업을 제외하고 복구하세요.")
    # A newer snapshot can also witness a revocation if both live files were rolled back.
    for row in catalog(scope):
        if row["created"] <= info["created"]:
            break
        other = _manifest(scope, row["id"])
        if "work" in other["files"] and other["ledger"] == info["ledger"]:
            path = _root(scope) / row["id"] / "work.sqlite3"
            _require(_hash(path) == other["files"]["work"]["sha256"])
            with closing(_read(path)) as db:
                _require(db.execute("SELECT epoch FROM marker").fetchall() == [(marker,)],
                         "후속 백업에서 기억 철회 이력이 확인됐습니다. 기억·작업을 제외하고 복구하세요.")


def _stage_paths(scope, folder, info):
    base = _plain(folder, directory=True)
    if scope.db.parent.name.casefold() == _ROOT:
        _require({p.name for p in base.iterdir()} == {_ROOT})
        base = _plain(base / _ROOT, directory=True)
    paths = {kind: base / (scope.db.name + _KINDS[kind]) for kind in info["files"]}
    _require({p.name for p in base.iterdir()} == {p.name for p in paths.values()})
    return paths


def _selection(info, without_memory):
    if without_memory:
        return dict(info, files={k: v for k, v in info["files"].items() if k not in ("memory", "work")})
    return info


def verify_stage(scope, name, destination, *, without_memory=False):
    """Check a recovery copy against the original identity, independent of the staged path."""
    info = _selection(_manifest(scope, name), without_memory)
    paths = _stage_paths(scope, Path(destination).absolute(), info)
    marker = _verify_files(scope, info, paths)
    _current(scope, info, marker)
    return dict(_public(name, info), staged=True, without_memory=without_memory)


def recover(scope, name, destination, *, without_memory=False):
    """No original files are replaced. Publish only a complete, verified recovery directory."""
    final = Path(destination).absolute()
    _require(final not in {Path(str(scope.db) + suffix) for suffix in _KINDS.values()}
             and not os.path.lexists(final) and _STORE not in {part.casefold() for part in final.parts}
             and final.name.casefold() != _ROOT and _ROOT not in {p.casefold() for p in final.parent.parts},
             "원본·백업과 분리된 새 복구 폴더를 지정하세요.")
    _plain(final.parent, directory=True)
    info = _manifest(scope, name)
    source = _payload(scope, name, info)
    marker = _verify_files(scope, info, source)
    _current(scope, info, None if without_memory else marker)
    selected = _selection(info, without_memory)
    if shutil.disk_usage(final.parent).free < RESERVE + _public(name, selected)["bytes"]:
        raise BackupError(_MESSAGES["full"])
    subdir = Path(_ROOT) if scope.db.parent.name.casefold() == _ROOT else Path(".")
    allowed = {subdir / (scope.db.name + _KINDS[kind]) for kind in selected["files"]}
    with _staging(final.parent, allowed) as stage:
        base = stage / subdir
        if base != stage:
            base.mkdir(mode=0o700)
        for kind in selected["files"]:
            _copy(source[kind], base / (scope.db.name + _KINDS[kind]))
        result = verify_stage(scope, name, stage, without_memory=without_memory)
        _require(not os.path.lexists(final))
        stage.rename(final)
    return result
