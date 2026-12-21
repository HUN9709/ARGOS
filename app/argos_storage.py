"""Profile catalog, immutable Parquet parts and independent incremental copies for 5.7.8."""
from contextlib import closing
from datetime import datetime, date
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
from tempfile import TemporaryDirectory
import threading
from uuid import uuid4

from app.argos_modules import load
from app.argos_scope import guard_archive, policy

tape = load("data.depth_codec")
DEFAULTS = dict(max_gb=30, free_gb=5, book_days=90, tick_days=365, bar_days=365,
                levels=10, sample_ms=0, codec="zstd", on_full="stop")
GB = 10**9
CORRUPT = "시세 파일 크기·경로 또는 체크섬이 다릅니다. 증분 백업과 저장 위치를 확인하세요."


class Conflict(ValueError):
    pass


def require(ok, why="저장 설정과 기록 선택을 확인하세요."):
    if not ok:
        raise ValueError(why)


def settings(config):
    require(type(config) is dict and config.keys() == DEFAULTS.keys())
    for k, high in (("max_gb",5000), ("free_gb",1000), ("book_days",3650),
                    ("tick_days",3650), ("bar_days",3650)):
        require(type(config[k]) is int and 1 <= config[k] <= high)
    require(type(config["levels"]) is int and config["levels"] in (1,5,10)
            and type(config["sample_ms"]) is int and config["sample_ms"] in (0,100,500,1000)
            and config["codec"] in ("none","zstd") and config["on_full"] in ("warn","stop","oldest"))
    return config.copy()


def now():
    return datetime.now(tape.KST).isoformat(timespec="seconds")


def _binding(scope, ledger):
    return policy.fingerprint("depth.v1", scope.context("research").namespace("history"), ledger)


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",",":"))


def _empty():
    return dict(format="depth.v1", revision=0, folder=None, settings=DEFAULTS.copy(),
                batches=[], runs=[], presets=[], auto_removed=0, auto_bytes=0, last_cleanup=None)


def _read(db, binding):
    rows = db.execute("SELECT binding, revision, payload, digest FROM catalog").fetchall()
    if len(rows) == 1:
        key, rev, text, digest = rows[0]
        if key == binding and digest == policy.fingerprint(key, rev, text):
            data = json.loads(text)
            if (data["format"] == "depth.v1" and data["revision"] == rev and settings(data["settings"])
                    and all(type(data[k]) is list for k in ("batches","runs","presets"))):
                return data
    raise sqlite3.DatabaseError("시세 목록의 프로필과 무결성을 확인하세요.")


def verify_catalog(db, scope, ledger):
    _read(db, _binding(scope, ledger))


def _safe(path):
    require(path.absolute() == path.resolve() and not path.is_symlink()
            and not getattr(path,"is_junction",lambda:False)()
            and (not path.exists() or path.is_dir() or path.stat().st_nlink == 1), CORRUPT)
    return path


def _hash(path):
    h = sha256()
    with path.open("rb") as file:
        for buf in iter(lambda:file.read(256*1024), b""):
            h.update(buf)
    return h.hexdigest()


def _check(path, info):
    require(_safe(path).is_file() and path.stat().st_size == info["bytes"]
            and _hash(path) == info["sha256"], CORRUPT)


def _part(root, batch, kind):
    require(kind in tape.FIELDS and batch["source"] in ("demo","kiwoom","import")
            and re.fullmatch("[0-9]{6}", batch["symbol"]) and re.fullmatch("[0-9a-f]{32}",batch["id"])
            and date.fromisoformat(batch["day"]).isoformat() == batch["day"], CORRUPT)
    return _safe(root / batch["source"] / batch["day"] / batch["symbol"] / (batch["id"]+"-"+kind+".parquet"))


def _size(data):
    return sum(f["bytes"] for b in data["batches"] for f in b["files"].values())


def _protected(data):
    return {i for run in data["runs"] for i in run["batch_ids"]}


def _expired(data):
    now_day = datetime.now(tape.KST).date()
    keep = _protected(data)
    for b in data["batches"]:
        if b["pinned"] or b["id"] in keep:
            continue
        age = (now_day-date.fromisoformat(b["day"])).days
        for kind in b["files"]:
            if age >= data["settings"][kind+"_days"]:
                yield b, kind


def selected(data, ids):
    require(type(ids) is list and 1 <= len(ids) <= 120 and all(type(i) is str for i in ids)
            and len(set(ids)) == len(ids))
    lookup = {b["id"]:b for b in data["batches"]}
    require(all(i in lookup for i in ids))
    return sorted((lookup[i] for i in ids), key=lambda b:(b["start"],b["end"]))


class Storage:
    def __init__(self, scope, ledger):
        self.binding = _binding(scope, ledger)
        self.temp = TemporaryDirectory(prefix="argos-depth-") if scope.db == ":memory:" else None
        base = Path(self.temp.name)/"memory" if self.temp else Path(scope.db)
        self.catalog = Path(str(base)+".depth.sqlite3")
        self.lock = threading.RLock()
        self._backup_sizes = {}
        self._backup_times = {}

    def root(self, data):
        parent = Path(data["folder"]) if data["folder"] else self.catalog.parent
        require(parent.is_absolute() and not str(parent).startswith(("//","\\\\"))
                and not any(c in str(parent) for c in "*?[]"), CORRUPT)
        return _safe(parent/"argos-depth"/self.binding)

    def _connect(self, create=False):
        _safe(self.catalog)
        db = sqlite3.connect(self.catalog, timeout=1)
        try:
            db.execute("PRAGMA trusted_schema=OFF")
            guard_archive(db, self.catalog, create=create)
            return db
        except BaseException:
            db.close()
            raise

    def load(self):
        with self.lock:
            if not self.catalog.exists():
                return _empty()
            with closing(self._connect()) as db:
                return _read(db, self.binding)

    def save(self, data):
        with self.lock:
            new = not self.catalog.exists()
            with closing(self._connect(new)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                if new:
                    db.execute("CREATE TABLE catalog(binding TEXT PRIMARY KEY, revision INTEGER, "
                               "payload TEXT, digest TEXT)")
                rev = data["revision"]
                if (0 if new else _read(db, self.binding)["revision"]) != rev:
                    raise Conflict("저장소가 변경됐습니다. 화면을 새로 고치세요.")
                text = _json(dict(data,revision=rev+1))
                db.execute("INSERT OR REPLACE INTO catalog VALUES (?,?,?,?)",
                           (self.binding, rev+1, text, policy.fingerprint(self.binding, rev+1, text)))
            data["revision"] += 1

    def _backup_size(self, root):
        dest = _safe(root/"backup")
        stamp = dest.stat().st_mtime_ns if dest.is_dir() else None
        if dest not in self._backup_sizes or self._backup_times.get(dest) != stamp:
            # Recount on startup. Do not walk links or junctions to unrelated user files.
            total = 0
            if dest.exists():
                for folder, dirs, files in os.walk(dest, followlinks=False):
                    for name in dirs:
                        _safe(Path(folder)/name)
                    total += sum(_safe(Path(folder)/name).stat().st_size for name in files)
            self._backup_sizes[dest] = total
            self._backup_times[dest] = stamp
        return self._backup_sizes[dest]

    def view(self, data):
        root = self.root(data)
        parent = root.parent.parent
        free = shutil.disk_usage(parent).free if parent.is_dir() else 0
        backup = self._backup_size(root)
        size = _size(data)+backup
        cfg = data["settings"]
        warning = free < cfg["free_gb"]*GB or size >= cfg["max_gb"]*GB
        if cfg["on_full"] == "warn":
            warning |= size >= cfg["max_gb"]*GB*.8 or free <= cfg["free_gb"]*GB*1.2
        return dict(path=str(root), bytes=size-backup, backup_bytes=backup, free=free, count=len(data["batches"]),
                    auto_removed=data.get("auto_removed",0),auto_bytes=data.get("auto_bytes",0),
                    last_cleanup=data.get("last_cleanup"),
                    expired_bytes=sum(b["files"][k]["bytes"] for b,k in _expired(data)),
                    warning=warning, can_choose=not data["batches"] and not backup and os.name=="nt" and not self.temp)

    def _capacity(self, data, add=0):
        cfg = data["settings"]
        parent = self.root(data).parent.parent
        require(parent.is_dir() and shutil.disk_usage(parent).free-add >= cfg["free_gb"]*GB,
                "최소 여유 공간을 유지하기 위해 저장을 중단했습니다.")
        require(_size(data)+self._backup_size(self.root(data))+add <= cfg["max_gb"]*GB, "시세 저장 상한을 넘습니다. 설정과 보관 자료를 확인하세요.")

    def preflight(self, data):
        if data["settings"]["on_full"] != "oldest" or not data["batches"]:
            return self._capacity(data)
        # At the threshold, wait for a verified replacement before retiring anything.
        require(self.root(data).parent.parent.is_dir(), "저장 위치를 확인하세요.")

    def _publish(self, data, new):
        root, cfg = self.root(data), data["settings"]
        update = dict(data, batches=data["batches"]+new)
        victims = []
        if cfg["on_full"] == "oldest":
            # New files have already been compressed and verified. Their physical size
            # already counts against free disk. Only previous catalog entries are eligible.
            free = shutil.disk_usage(root).free
            needed = max(_size(update)+self._backup_size(root)-cfg["max_gb"]*GB, cfg["free_gb"]*GB-free)
            if needed > 0:
                keep, removed, released = _protected(data), set(), 0
                for b in sorted(data["batches"], key=lambda r:(r["start"],r["created_at"],r["id"])):
                    if b["pinned"] or b["id"] in keep:
                        continue
                    for k, info in b["files"].items():
                        path = _part(root,b,k)
                        _check(path,info)
                        victims.append((path,info))
                        released += info["bytes"]
                    removed.add(b["id"])
                    if released >= needed:
                        break
                require(released >= needed, "정리 가능한 시세가 부족합니다. 보호 기록과 백업은 유지하고 저장을 중단했습니다.")
                update.update(batches=[b for b in update["batches"] if b["id"] not in removed],
                              auto_removed=data.get("auto_removed",0)+len(removed),
                              auto_bytes=data.get("auto_bytes",0)+released, last_cleanup=now())
        if not victims:
            self._capacity(update)
        self.save(update)
        data.update(update)
        return victims

    def append(self, data, groups, source):
        """Prepare one generation. A failed check never publishes partial parts."""
        require(source in ("kiwoom","import","demo"))
        cfg, root = data["settings"], self.root(data)
        self.preflight(data)
        new, pending = [], []
        allowance = data["settings"]["max_gb"]*GB - _size(data) - self._backup_size(root)
        try:
            with tape.engine() as db:
                for rows in groups:
                    prepared = list(tape.sample(rows, cfg["levels"], cfg["sample_ms"]))
                    first = prepared[0]
                    batch = dict(id=uuid4().hex, source=source, day=tape.day(first["ts"]),
                                 symbol=first["symbol"], start=first["ts"], end=prepared[-1]["ts"],
                                 pinned=False, created_at=now(), files={}, codec=cfg["codec"],
                                 levels=cfg["levels"], sample_ms=cfg["sample_ms"])
                    parts = tape.columns(prepared)
                    require(tape.restore(parts, batch["symbol"]) == prepared, CORRUPT)
                    for kind, records in parts.items():
                        if not records:
                            continue
                        if cfg["on_full"] != "oldest":
                            require(allowance > 0, "시세 저장 상한을 넘습니다. 설정과 보관 자료를 확인하세요.")
                        path = _part(root,batch,kind)
                        path.parent.mkdir(parents=True,exist_ok=True)
                        require(not _safe(path).exists(), CORRUPT)
                        pending.append(path)
                        tape.write(db,path,kind,records,cfg["codec"])
                        batch["files"][kind] = dict(bytes=path.stat().st_size,sha256=_hash(path),count=len(records))
                        allowance -= batch["files"][kind]["bytes"]
                    new.append(batch)
            require(new)
            victims = self._publish(data,new)
            pending.clear()
            for path,info in victims:
                _check(path,info)
                path.unlink()
            return new
        finally:
            for path in pending:
                _safe(path).unlink(missing_ok=True)

    def read(self, data, ids):
        chosen = selected(data,ids)
        require(len({(b["symbol"],b["source"],b["levels"],b["sample_ms"]) for b in chosen}) == 1,
                "같은 종목·출처·호가 단계·저장 간격의 자료를 선택하세요.")
        require(all(b["end"] < c["start"] for b,c in zip(chosen, chosen[1:])),
                "수신 구간이 겹치는 기록입니다. 같은 시간의 자료는 하나만 선택하세요.")
        require(not any(b.get("pruned") for b in chosen), "보관 기한으로 원본 일부가 정리된 기록입니다.")
        require(sum(f["count"] for b in chosen for k,f in b["files"].items() if k!="bar") <= 300_000,
                "한 번에 체결·호가 30만 건까지 분석할 수 있습니다. 더 짧은 구간을 선택하세요.")
        rows = []
        with tape.engine() as db:
            for b in chosen:
                parts = {}
                for kind, info in b["files"].items():
                    path = _part(self.root(data),b,kind)
                    _check(path,info)
                    if kind != "bar":
                        parts[kind] = tape.read(db,path,kind)
                rows.extend(tape.restore(parts,b["symbol"]))
        require({r["kind"] for r in rows} == {"tick","book"}, "체결과 호가가 모두 있는 자료가 필요합니다.")
        return rows

    def verify(self, data, backup=False):
        root = self.root(data)
        dest = _safe(root/"backup")
        if backup:
            self._backup_sizes.pop(dest,None)
            # Reserve the entire incremental copy (including the generation manifest) up front.
            text = _json(dict(binding=self.binding, catalog=data))
            manifest = _safe(dest/("manifest-"+str(data["revision"])+".json"))
            extra = sum(f["bytes"] for b in data["batches"] for k,f in b["files"].items()
                        if not _part(dest,b,k).exists())
            self._capacity(data,extra+(0 if manifest.exists() else len(text.encode("utf8"))))
        count = copied = 0
        for batch in data["batches"]:
            for kind, info in batch["files"].items():
                path = _part(root,batch,kind)
                _check(path,info)
                count += 1
                if not backup:
                    continue
                target = _part(dest,batch,kind)
                if not target.exists():
                    self._capacity(data,info["bytes"])
                    target.parent.mkdir(parents=True, exist_ok=True)
                    temp = target.with_suffix("."+uuid4().hex+".tmp")
                    try:
                        with path.open("rb") as src, temp.open("xb") as dst:
                            shutil.copyfileobj(src,dst)
                        _check(temp,info)
                        temp.replace(target)
                        self._backup_sizes[dest] += info["bytes"]
                        self._backup_times[dest] = dest.stat().st_mtime_ns
                        copied += 1
                    finally:
                        temp.unlink(missing_ok=True)
                _check(target, info)
        if backup:
            dest.mkdir(parents=True,exist_ok=True)
            path = manifest
            if not path.exists():
                self._capacity(data,len(text.encode("utf8")))
                with path.open("x", encoding="utf8") as file:
                    file.write(text)
                self._backup_sizes[dest] += path.stat().st_size
                self._backup_times[dest] = dest.stat().st_mtime_ns
            require(path.read_text(encoding="utf8") == text,CORRUPT)
        return count, copied

    def prune(self, data):
        root = self.root(data)
        # Stage retention changes separately until every file and the catalog revision pass.
        update = dict(data, batches=[dict(b, files=b["files"].copy()) for b in data["batches"]])
        remove = []
        for batch,kind in list(_expired(update)):
            path,info = _part(root,batch,kind),batch["files"].pop(kind)
            _check(path,info)
            remove.append((path,info))
            if kind!="bar":
                batch["pruned"] = True
        if remove:
            update["batches"] = [b for b in update["batches"] if b["files"]]
            self.save(update)
            data.update(update)
            for path,info in remove:
                _check(path,info)
                path.unlink()
        return len(remove)

    def close(self):
        if self.temp:
            self.temp.cleanup()
