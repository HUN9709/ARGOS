"""Versioned, offline Q experiments. No paper-session, provider, or broker access."""
from collections import defaultdict
from contextlib import closing, contextmanager
from dataclasses import asdict
from datetime import datetime, timedelta
import json
from pathlib import Path
import re
import sqlite3
import threading
from uuid import uuid4
import zlib

from app.argos_experiment import SEEDS, _decision, learning, performance, prepare
from app.argos_feed_archive import Archive
from app.argos_modules import load
from argos_replay import INITIAL, PERIOD, _digest, _serialize, baseline
from app.argos_scope import AppScope, guard_archive, policy
from app.argos_timing import KST, moment
from app.argos_training_data import dataset
from app.argos_workers import Job


VERSION = "argos-studio.v1"
_PHASE = ("train", "validation", "test")
_POLICIES = {"hold": "H", "rule": "A", "trade_q": "C", "risk_q": "E"}
_COSTS = ("fee_bps", "tax_bps", "slippage_bps")
_OPTIONS = ("epochs", *_COSTS)
_INPUT = ("source", "run_ids", *_OPTIONS)
_BAD = "연구 버전, 평가 설정 또는 원본을 확인하세요."
_INSUFFICIENT = "같은 종목과 대기 설정으로 5.3 검증을 통과한 날짜별 연속 기록이 세 개 이상 필요합니다."
_BLOCK = "연구 전용 · 주문과 자동 승격 잠금"


def _require(ok, error=_BAD):
    if not ok:
        raise ValueError(error)


def _rid(value):
    return type(value) is str and bool(re.fullmatch("[a-f0-9]{32}", value))


def _validate(config):
    _require(set(config) == set(_INPUT) and config["source"] in ("synthetic", "archive"))
    _require(type(config["epochs"]) is int and 1 <= config["epochs"] <= 50)
    _require(all(type(config[key]) is int and 0 <= config[key] <= 1000 for key in _COSTS))
    ids = config["run_ids"]
    _require(type(ids) is list and all(_rid(rid) for rid in ids) and len(set(ids)) == len(ids))
    if config["source"] == "synthetic":
        _require(not ids)
    else:
        _require(3 <= len(ids) <= 32, _INSUFFICIENT)


def _synthetic():
    groups, gaps = prepare(load("data.lab_data").generate())
    _require(gaps == 0)
    # Leave synthetic LLM responses out of the comparison. The selector stays fixed.
    return {period: [[{k: step[k] for k in ("at","input_cutoff","cutoff_seq","decision_at",
                                              "order_at","views","ticks","candidates")}
                      for step in day] for day in days] for period, days in groups.items()}


class _Prints:
    """First uncorrected executable print, strictly after a frozen decision for the whole batch."""
    def __init__(self, frames):
        self.frames = {moment(f["at"]): f for f in frames[:-1]}
        self.seen = set()

    def accept(self, event):
        if event["kind"] != "tick" or event["version"] != 1 or event["duplicate"]:
            return
        code, occurred = event["symbol"], moment(event["occurred"])
        at = occurred.replace(minute=occurred.minute // 5 * 5, second=0, microsecond=0)
        frame = self.frames.get(at)
        if (not frame or (at, code) in self.seen or event["seq"] <= frame["cutoff_seq"]
                or not moment(frame["order_at"]) < occurred <= moment(event["collected"])
                <= moment(event["available"]) < at + PERIOD):
            return
        self.seen.add((at,code))
        tick = {k:event[k] for k in ("kind","market","symbol","day","occurred","collected",
                                     "available","price","volume","seq")}
        frame["ticks"].append(dict(tick, source="stream", id=str(event["seq"]), ingest_seq=event["seq"]))


def _bar(code, end, value, observed):
    return dict(symbol=code, occurred=end.isoformat(), kind="bar", day=end.date().isoformat(),
                market="KRX", confirmed=True, close=value["close"], volume=value["volume"],
                available=observed["known_at"], collected=observed["known_at"],
                ingest_seq=observed["cutoff_seq"])


def _frames(data):
    """Discard only a declared two-bar warm-up. Gaps invalidate the whole selected session."""
    _require(data["source"] == "stream" and data["live"] and data["phase53_passed"]
             and data["external_requests"] == 0 and data["broker_orders"] is None, _INSUFFICIENT)
    grouped = defaultdict(dict)
    for row in data["rows"]:
        at, code = moment(row["occurred"]), row["symbol"]
        _require(code not in grouped[at])
        grouped[at][code] = row
    times = sorted(grouped)
    _require(len(times) >= 4 and times[0].date() == times[-1].date()
             and all(b-a == PERIOD for a,b in zip(times,times[1:])), _INSUFFICIENT)
    codes = sorted(grouped[times[0]])
    _require(all(sorted(rows) == codes for rows in grouped.values()))
    eligible = set(data["training_ids"]["5m"])
    # A partial opening window is not a usable bar. Remove it *before* the fixed warm-up.
    if any(grouped[times[0]][c]["state"]["market"]["current_5m"] is None for c in codes):
        times = times[1:]
    _require(len(times) >= 4, _INSUFFICIENT)
    frames = []
    for index, at in enumerate(times[2:], 2):
        rows, views = grouped[at], {}
        first = rows[codes[0]]
        deadline, seq = first["deadline"], first["cutoff_seq"]
        completed = []
        for code in codes:
            row = rows[code]
            _require(row["deadline"] == deadline and row["cutoff_seq"] == seq and row["risk"]["valid"]
                     and row["timing"]["completed_at"] is not None, _INSUFFICIENT)
            completed.append(moment(row["timing"]["completed_at"]))
            if at != times[-1]:
                _require(row["decision_id"] in eligible, _INSUFFICIENT)
            window = []
            for stamp in times[index-2:index+1]:
                bar = grouped[stamp][code]["state"]["market"]["current_5m"]
                _require(bar and moment(bar["occurred"]) == stamp and bar["cutoff_seq"] <= seq,
                         _INSUFFICIENT)
                window.append(_bar(code, stamp, bar, bar))
            minutes = []
            bar = row["state"]["market"]["current_5m"]
            _require(len(bar["minutes"]) == 5, _INSUFFICIENT)
            for part in bar["minutes"][-3:]:
                _require(part is not None, _INSUFFICIENT)
                minutes.append(_bar(code, moment(part["start"])+timedelta(minutes=1), part, bar))
            views[code] = dict(ready=True, symbol=code, at=at.isoformat(), bars=window, minutes=minutes,
                               input_cutoff=deadline, cutoff_seq=seq)
        done = max(completed).isoformat()
        frame = dict(at=at.isoformat(), input_cutoff=deadline, cutoff_seq=seq, decision_at=done,
                     order_at=done, views=views, candidates=baseline.rank(views, 2), ticks=[])
        _require(learning._frame(frame) is not None, _INSUFFICIENT)
        frames.append(frame)
    return frames


def _ordered(days):
    _require(3 <= len(days) <= 32, _INSUFFICIENT)
    ends = [moment(day[0]["at"]) for day in days]
    _require(all(a.date() < b.date() for a,b in zip(ends, ends[1:])), _INSUFFICIENT)
    train_n = len(days)//2
    validation_n = max(1, len(days)//5)
    cut = train_n + validation_n
    return dict(train=days[:train_n], validation=days[train_n:cut], test=days[cut:])


def _history(payload, emit):
    scope = AppScope(**dict(payload["scope"], db=Path(payload["scope"]["db"])))
    ledger_id = payload["ledger_id"]
    binding = policy.fingerprint("feed.v1", scope.context("feed").namespace("history"), ledger_id)
    ids = payload["config"]["run_ids"]
    days, policy_key = [], None
    with closing(Archive(scope.db, binding, readonly=True)) as archive:
        for index, rid in enumerate(ids):
            emit(2+int(23*index/len(ids)), f"검증된 시세 재생 {index+1}/{len(ids)}")
            data = dataset(scope, ledger_id, rid)
            frames = _frames(data)
            feed = archive.review(rid, _Prints(frames))
            key = (data["versions"], feed["wait_ms"], sorted(feed["plan"]["active"]))
            _require(feed["complete"] and feed["source"] == "stream"
                     and (policy_key is None or key == policy_key), _INSUFFICIENT)
            _require(all(len(f["ticks"]) == len(key[-1]) for f in frames[:-1]), _INSUFFICIENT)
            policy_key = key
            days.append(frames)
    return _ordered(days)


def _evaluate(days, period, strategy, seed, bundle, costs):
    receipts, durations, log = [], [], []
    evaluated = skipped = failed = proposed = passed = holds = 0
    curve = [dict(at=days[0][0]["at"], equity=INITIAL)]
    pnl = 0
    for day in days:
        account = dict(cash=INITIAL, equity=INITIAL, available=INITIAL, peak=INITIAL,
                       positions={}, reserved=0, open_orders=[])
        for step, (frame, nxt) in enumerate(zip(day, day[1:])):
            targets, choices = {}, []
            for code, view in sorted(frame["views"].items()):
                selected = strategy == "hold" or code in frame["candidates"]
                raw, approved, elapsed, error = _decision(_POLICIES[strategy], bundle, view, account,
                                                          selected, step == 0)
                if elapsed is not None:
                    durations.append(elapsed)
                failed += int(error)
                known = None
                if strategy in ("trade_q", "risk_q") and not error:
                    model = bundle["model" if strategy == "trade_q" else "risk_model"]
                    known = learning.state_known(model, view, account, selected, raw)
                    evaluated += int(known is not None)
                    skipped += int(known is False)
                holds += int(approved["intent"] == "keep")
                proposed += int(bool(raw["target_bps"]))
                passed += int(bool(approved["target_bps"]))
                if approved["intent"] == "target":
                    targets[code] = approved["target_bps"]
                choices.append(dict(symbol=code, candidate=selected, known=known, error=error,
                                    proposal_bps=raw["target_bps"], approved_bps=approved["target_bps"],
                                    intent=approved["intent"], reason=approved["reason"]))
            account, rewards, step_fills = learning.replay_step(frame, nxt, account, targets, **costs)
            receipts.extend(step_fills)
            log.append(dict(at=frame["at"], choices=choices, fills=step_fills, rewards=rewards,
                            equity=account["equity"]))
            curve.append(dict(at=nxt["at"], equity=pnl + account["equity"]))
        pnl += account["equity"] - INITIAL
    m = performance.metrics(curve, receipts, durations, failed)
    result = dict(period=period, strategy=strategy, seed=seed, fills=m.pop("count"),
                  slippage=sum(r["slippage"] for r in receipts),
                  evaluated=evaluated, unseen=skipped, unseen_pct=100*skipped/evaluated if evaluated else None,
                  holds=holds, entries=proposed, approved_entries=passed, **m)
    return result, log


def _diagnostics(logs):
    """Derive symbol/session totals from frozen evidence without extra policy calls."""
    def rate(part, total):
        return 100*part/total if total else None

    for key, events in logs.items():
        period, seed, strategy = key.split("-")
        rows = {}
        for event in events:
            day = event["at"][:10]
            for choice in event["choices"]:
                symbol = choice["symbol"]
                if (day, symbol) not in rows:
                    rows[day,symbol] = dict(period=period, seed=int(seed), strategy=strategy,
                                            day=day, symbol=symbol, attempts=0, candidates=0,
                                            evaluated=0, unseen=0, holds=0, failures=0,
                                            proposals=0, approved=0, buys=0, sells=0, profit=0)
                row = rows[day,symbol]
                row["attempts"] += 1
                row["candidates"] += int(choice["candidate"])
                row["evaluated"] += int(choice["known"] is not None)
                row["unseen"] += int(choice["known"] is False)
                row["holds"] += int(choice["intent"] == "keep")
                row["failures"] += int(choice["error"])
                row["proposals"] += int(bool(choice["proposal_bps"]))
                row["approved"] += int(bool(choice["approved_bps"]))
                row["profit"] += event["rewards"][symbol]
            for fill in event["fills"]:
                item = rows[day,fill["symbol"]]
                item["buys" if fill["side"] == "buy" else "sells"] += 1
        for row in rows.values():
            yield dict(row, unseen_pct=rate(row["unseen"],row["evaluated"]),
                       proposal_pct=rate(row["proposals"],row["candidates"]),
                       approval_pct=rate(row["approved"],row["proposals"]),
                       buy_fill_pct=rate(row["buys"],row["approved"]))


def _replay_digest(report, logs):
    economic = [{key:value for key,value in row.items() if key != "p95_ms"} for row in report["results"]]
    return _digest([report["input_id"], report["model_id"], economic, logs])


def _experiment(config, groups, emit, replay=None):
    settings = {k:config[k] for k in _OPTIONS}
    costs = {k:config[k] for k in _COSTS}
    days = {k:[session[0]["at"][:10] for session in groups[k]] for k in _PHASE}
    periods = {k:sum(len(session)-1 for session in groups[k]) for k in _PHASE}
    _require(all(periods.values()), _INSUFFICIENT)
    input_id = _digest([VERSION, config["source"], groups])
    if replay is not None:
        _require(replay["input_id"] == input_id)
    frozen = {}
    for i, seed in enumerate(SEEDS):
        emit(25+i*8, f"초기값 {seed} · 매매와 위험 Q 정책 준비")
        bundle = (learning.train(groups["train"], seed, **settings) if replay is None
                  else replay["models"][str(seed)])
        for key, kind in (("model","trade"), ("risk_model","risk")):
            learning.validate(bundle[key], kind)
            _require(bundle[key]["seed"] == seed and all(bundle[key][k] == costs[k]
                                                         for k in ("fee_bps","tax_bps")))
        frozen[str(seed)] = bundle
    model_id = _digest([VERSION, config["source"], groups["train"], settings, frozen])
    if replay is not None:
        _require(replay["model_id"] == model_id)
    results, logs = [], {}
    for period in ("validation", "test"):
        for seed in SEEDS:
            for strategy in _POLICIES:
                emit(50+2*len(results), "검증 구간 재생" if period == "validation" else "최종 구간 재생")
                row, events = _evaluate(groups[period], period, strategy, seed, frozen[str(seed)], costs)
                results.append(row)
                logs[f"{period}-{seed}-{strategy}"] = events
    _require(model_id == _digest([VERSION, config["source"], groups["train"], settings, frozen]))
    report = dict(version=VERSION, source=config["source"], config=config, run_id=uuid4().hex,
                  model_id=model_id, input_id=input_id, created=datetime.now(KST).isoformat(),
                  periods=periods, days=days, seeds=list(SEEDS), initial=INITIAL, results=results,
                  training=[dict(seed=seed, **frozen[str(seed)]["stats"]) for seed in SEEDS],
                  promoted=False, external_requests=0, verified=False, decision=_BLOCK)
    report["replay_id"] = _replay_digest(report, logs)
    return dict(report=report, models=frozen, logs=logs)


def train(payload, emit):
    """Entry point for the isolated worker. Never accept a path or a checkpoint from HTTP."""
    config = payload["config"]
    _validate(config)
    emit(1, "시점과 데이터 출처 확인")
    try:
        groups = _synthetic() if config["source"] == "synthetic" else _history(payload, emit)
    except (ValueError, KeyError, TypeError, OSError, sqlite3.Error):
        return dict(error=_INSUFFICIENT)
    return _experiment(config, groups, emit, payload.get("replay"))


def _history_item(report):
    rows = [r for r in report["results"] if r["period"] == "test" and r["strategy"] == "trade_q"]
    _require(len(rows) == len(SEEDS) == 3)
    return dict(run_id=report["run_id"], model_id=report["model_id"], source=report["source"],
                created=report["created"], input_id=report["input_id"],
                return_pct=sorted(r["return_pct"] for r in rows)[1],
                mdd_pct=sorted(r["mdd_pct"] for r in rows)[1])


def _check(archive):
    report = archive["report"]
    _validate(report["config"])
    _require(report["version"] == VERSION and report["source"] == report["config"]["source"]
             and _rid(report["run_id"]) and report["seeds"] == list(SEEDS)
             and report["promoted"] is False and report["external_requests"] == 0
             and report["replay_id"] == _replay_digest(report, archive["logs"]))
    for model in archive["models"].values():
        learning.validate(model["model"], "trade")
        learning.validate(model["risk_model"], "risk")


class Studio:
    """One cancellable job and one research-only version pointer. No inference in the launcher."""

    def __init__(self, scope, ledger_id):
        self.scope, self.ledger_id = scope, ledger_id
        self.binding = policy.fingerprint(VERSION, scope.context("research").namespace("history"), ledger_id)
        self.path = None if scope.db == ":memory:" else Path(str(scope.db)+".lab.sqlite3")
        self.memory = None if self.path else sqlite3.connect(":memory:", check_same_thread=False)
        self.lock = threading.RLock()
        self.thread = self.job = None
        self.revision = self.progress = self.head = 0
        self.message = _BLOCK
        self.error = ""
        self.closed = self.loaded = self.corrupt = False
        self.items, self.verified = {}, set()
        self.selected = self.report = None

    @contextmanager
    def _db(self, write=False):
        conn = self.memory
        if self.path:
            if not write and not self.path.exists():
                yield None
                return
            _require(not self.path.is_symlink() and self.path.resolve() == self.path
                     and (not self.path.exists() or self.path.stat().st_nlink == 1))
            path = self.path if write else self.path.as_uri()+"?mode=ro"
            conn = sqlite3.connect(path, timeout=.75, uri=not write)
        try:
            with conn:
                guard_archive(conn, self.path or ":memory:", create=write)
                conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                names = {name for name, in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if not {"studio_log","studio_models"} <= names:
                    _require(not {"studio_log","studio_models"} & names)
                    if not write:
                        yield None
                        return
                    # Preserve the v1/v2 laboratory's reader and independent history.
                    conn.execute("CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, summary TEXT NOT NULL,"
                                 " checksum TEXT NOT NULL, archive BLOB NOT NULL)")
                    conn.execute("CREATE TABLE IF NOT EXISTS failures (id TEXT PRIMARY KEY, scenario TEXT, reason TEXT)")
                    conn.execute("CREATE TABLE studio_models (id TEXT PRIMARY KEY, info TEXT NOT NULL,"
                                 " digest TEXT NOT NULL, archive BLOB NOT NULL)")
                    conn.execute("CREATE TABLE studio_log (seq INTEGER PRIMARY KEY, kind TEXT NOT NULL,"
                                 " target TEXT NOT NULL, checksum TEXT NOT NULL)")
                yield conn
        finally:
            if self.path:
                conn.close()

    def _load(self):
        if self.loaded:
            return
        try:
            with self._db() as db:
                if db:
                    for seq, kind, rid, checksum, info, digest in db.execute(
                            "SELECT seq,kind,target,checksum,info,digest FROM studio_log "
                            "LEFT JOIN studio_models ON id=target ORDER BY seq"):
                        _require(seq == self.head+1 and _rid(rid) and kind in ("train","rollback","verify","review")
                                 and checksum == _digest([self.binding, seq, kind, rid, info, digest]))
                        if kind == "train":
                            _require(rid not in self.items)
                            self.items[rid] = json.loads(info)
                            _require(self.items[rid]["run_id"] == rid)
                        _require(rid in self.items)
                        if kind in ("train","rollback"):
                            self.selected = rid
                        elif kind == "review":
                            self.verified.discard(rid)
                        else:
                            self.verified.add(rid)
                        self.head = seq
                    _require(db.execute("SELECT count(*) FROM studio_models").fetchone()[0] == len(self.items))
                if self.selected:
                    self.report = self._read(self.selected, db)["report"]
                    self.message = "저장된 연구 버전 · 주문 잠금"
                    self.revision = self.head
        except Exception:
            self.items.clear()
            self.selected = self.report = None
            self.corrupt = True
            self.error = "이 프로필의 연구 기록을 대조하지 못했습니다. 원본과 백업을 확인하세요."
        self.loaded = True

    def _read(self, rid, db):
        _require(db is not None and _rid(rid) and rid in self.items)
        info, digest, blob = db.execute("SELECT info,digest,archive FROM studio_models WHERE id=?", (rid,)).fetchone()
        _require(json.loads(info) == self.items[rid])
        data = json.loads(zlib.decompress(blob))
        _require(digest == _digest([self.binding, data]) and _history_item(data["report"]) == self.items[rid])
        _check(data)
        return data

    def _record(self, kind, rid, archive=None):
        with self._db(write=True) as db:
            seq = self.head+1
            _require(db.execute("SELECT coalesce(max(seq),0) FROM studio_log").fetchone()[0] == self.head)
            if kind == "train":
                _check(archive)
                item = _history_item(archive["report"])
                _require(item["run_id"] == rid)
                info = _serialize(item)
                digest = _digest([self.binding, archive])
                db.execute("INSERT INTO studio_models VALUES (?,?,?,?)",
                           (rid, info, digest, zlib.compress(_serialize(archive).encode(), 3)))
            else:
                archive = self._read(rid, db)
                info, digest = db.execute("SELECT info,digest FROM studio_models WHERE id=?", (rid,)).fetchone()
            checksum = _digest([self.binding, seq, kind, rid, info, digest])
            db.execute("INSERT INTO studio_log VALUES (?,?,?,?)", (seq, kind, rid, checksum))
        self.head = seq
        if kind == "train":
            self.items[rid] = item
        if kind in ("train","rollback"):
            self.selected = rid
        elif kind == "review":
            self.verified.discard(rid)
        else:
            self.verified.add(rid)
        self.report = archive["report"]
        return archive

    def state(self):
        with self.lock:
            self._load()
            viewed = self.report and self.report["run_id"]
            rows = list(reversed(self.items))[:20]
            if self.selected and self.selected not in rows:
                rows.append(self.selected)
            comparison = None
            if self.selected and viewed and self.selected != viewed:
                a, b = self.items[self.selected], self.items[viewed]
                if a["input_id"] == b["input_id"]:
                    comparison = dict(return_pp=b["return_pct"]-a["return_pct"], mdd_pp=b["mdd_pct"]-a["mdd_pct"])
            return dict(revision=self.revision, busy=self.job is not None, progress=self.progress,
                        message=self.message, error=self.error, selected=self.selected, order_enabled=False,
                        comparison=comparison,
                        history=[dict(self.items[rid], verified=rid in self.verified) for rid in rows],
                        report=dict(self.report, verified=viewed in self.verified) if viewed else None)

    def command(self, body):
        with self.lock:
            self._load()
            _require(not self.closed and not self.corrupt and type(body) is dict
                     and type(body.get("revision")) is int and body["revision"] == self.revision
                     and type(body.get("action")) is str)
            action = body["action"]
            args = {k:v for k,v in body.items() if k not in ("action","revision")}
            if action == "stop":
                _require(not args and self.job)
                self.job.stop()
                self.message = "연구 작업 중지 요청"
                self.revision += 1
                return self.state()
            _require(not self.job)
            if action == "train":
                _validate(args)
                _require(self.path is not None or args["source"] == "synthetic")
                payload = dict(config=args)
            else:
                _require(action in ("select","rollback","verify") and set(args) == {"run_id"})
                rid = args["run_id"]
                _require(_rid(rid) and rid in self.items)
                try:
                    if action == "select":
                        with self._db() as db:
                            self.report = self._read(rid, db)["report"]
                    else:
                        saved = self._record("review" if action == "verify" else "rollback", rid)
                except Exception:
                    raise ValueError(_BAD) from None
                if action != "verify":
                    self.error = ""
                    self.message = ("연구 기준 버전 복원 · 주문 잠금" if action == "rollback" else
                                    "저장본 조회 · 기준 버전 유지")
                    self.revision += 1
                    return self.state()
                payload = dict(config=self.report["config"], replay=dict(models=saved["models"],
                               model_id=self.report["model_id"], input_id=self.report["input_id"]))
            if payload["config"]["source"] == "archive":
                payload.update(scope=dict(asdict(self.scope), db=str(self.scope.db)), ledger_id=self.ledger_id)
            self.progress, self.error, self.message = 0, "", "별도 프로세스에서 평가 준비"
            self.job = Job("studio", seconds=240)
            self.revision += 1
            self.thread = threading.Thread(target=self._run, args=(payload,), name="ARGOS-studio", daemon=True)
            self.thread.start()
            return self.state()

    def _progress(self, value, message):
        with self.lock:
            self.progress, self.message = value, message

    def _run(self, payload):
        job = self.job
        error = "연구 작업을 완료하지 못했습니다. 원본, 모델과 저장 공간을 확인하세요."
        try:
            archive = job.run(payload, self._progress)
        except Exception:
            archive = None
        # Publish the result and end the job atomically with respect to stop and close.
        with self.lock:
            try:
                _require(archive and not job.cancelled.is_set() and not self.closed)
                if archive.get("error") == _INSUFFICIENT:
                    error = _INSUFFICIENT
                    raise ValueError
                if "replay" in payload:
                    _check(archive)
                    _require(archive["report"]["replay_id"] == self.report["replay_id"])
                    self._record("verify", self.report["run_id"])
                    self.message = "원본 재생과 동결 정책의 판단·체결·손익 일치"
                else:
                    self._record("train", archive["report"]["run_id"], archive)
                    self.message = "평가 완료 · 연구 기준 버전 저장"
                self.progress = 100
            except Exception:
                self.message = ""
                self.error = ("시간 초과" if job.expired.is_set() else
                              "연구 작업 중지" if job.cancelled.is_set() else error)
            finally:
                self.revision += 1
                self.job = None

    def export(self, run_id):
        with self.lock:
            self._load()
            _require(not self.closed and not self.corrupt)
            try:
                with self._db() as db:
                    archive = self._read(run_id, db)
                archive["report"]["verified"] = run_id in self.verified
                archive["diagnostics"] = list(_diagnostics(archive["logs"]))
                return _serialize(archive).encode()
            except Exception:
                raise ValueError(_BAD) from None

    def close(self):
        with self.lock:
            self.closed = True
            if self.job:
                self.job.stop()
        if self.thread:
            self.thread.join(5)
        with self.lock:
            if self.memory:
                self.memory.close()
