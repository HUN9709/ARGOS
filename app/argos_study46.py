"""Preregistered synthetic research. Existing Studio models and operating accounts stay separate."""
from copy import deepcopy
from datetime import datetime
import hashlib
import json
import threading
from uuid import uuid4
import zlib

from app import argos_cohort46 as cohort, argos_ledger46 as ledger, argos_studio as studio
from app import argos_contrast46 as contrast, argos_stats46 as stats
from app.argos_timing import KST
from app.argos_workers import Job
from argos_replay import _digest, _serialize

VERSION = "argos-study46.v1"
_LIMITS = dict(capacity=(1, 6), latency_ms=(0, 60000), impact_bps=(0, 100),
               min_trades=(1, 1000), min_days=(1, 1000), min_edge_bps=(0, 1000))
_COST = dict(fee_bps=10, tax_bps=20, slippage_bps=5)


def _check(ok):
    if not ok:
        raise ValueError("연구 조건과 최신 등록 기록을 확인하세요.")


def _validate(config):
    _check(type(config) is dict and set(config) == {"policy", *_LIMITS}
           and config["policy"] in ("liquidate", "carry")
           and all(type(config[k]) is int and lo <= config[k] <= hi for k, (lo, hi) in _LIMITS.items()))


def _plan(groups):
    return dict(version=VERSION, source="synthetic", studio=studio.VERSION, seeds=list(studio.SEEDS),
                initial=studio.INITIAL, epochs=12, costs=_COST, multipliers=[1, 0, 2], sampling_seed=7,
                input_id=_digest([studio.VERSION, "synthetic", groups]),
                days={p:[day[0]["at"][:10] for day in days] for p, days in groups.items()},
                primary="trade_q - rule, median paired daily bp", secondary="risk_q - rule",
                cohort=cohort.VERSION, ledger=ledger.VERSION, contrast=contrast.VERSION, statistics=stats.VERSION,
                blocks=list(stats.BLOCKS), min_blocks=stats.MIN_BLOCKS, draws=stats.DRAWS,
                bootstrap_seed=stats.RNG_SEED, confidence_pct=95, correction="Holm", max_promotions=0)


def _tables(ledgers):
    accounts, comparison = [], []
    for scale, book in ledgers.items():
        for row in book["rows"]:
            if row["period"] != "test":
                continue
            key = dict(strategy=row["strategy"], seed=row["seed"])
            def add(mode, multiplier, result):
                comparison.append(dict(**key, mode=mode, cost_multiplier=multiplier,
                                       fills=result["fills"], profit=result["profit"],
                                       exposure_pct=row["avg_invested_pct"]))
            if scale == 1:
                buys = sum(r["side"] == "buy" for r in row["receipts"])
                accounts.append(dict(**key, buys=buys, sells=row["fills"]-buys,
                                     open_qty=sum(row["days"][-1]["positions"].values()),
                                     pnl=row["profit"], gap=row["gap_krw"],
                                     fees=sum(row[k] for k in ("fee", "tax", "slippage", "impact")),
                                     failed_close=row["liquidation_failures"]))
                for priced in row["repriced"]:
                    add("fixed", priced["multiplier"], priced)
            add("retrained", scale, row)
    comparison.sort(key=lambda r: (r["strategy"], r["seed"], r["mode"], r["cost_multiplier"]))
    return accounts, comparison


def experiment(payload, emit):
    registration = payload["registration"]
    cfg, plan = registration["config"], registration["plan"]
    _validate(cfg)
    groups = studio._synthetic()
    _check(plan == _plan(groups))
    emit(3, "합성 모집단과 등록한 조건 대조")
    sample = cohort.analyze(groups, seed=plan["sampling_seed"], capacity=cfg["capacity"])
    books, versions = {}, {}
    for i, scale in enumerate(plan["multipliers"]):
        settings = dict(source="synthetic", run_ids=[], epochs=plan["epochs"],
                        **{k:v*scale for k,v in plan["costs"].items()})
        def progress(n, message):
            emit(5+i*28+int(n*.25), f"비용 {scale}배 · {message}")
        model = studio._experiment(settings, groups, progress)
        if scale == 1:
            baseline = model
        versions[str(scale)] = {k:model["report"][k] for k in ("model_id","replay_id","input_id","config")}
        books[scale] = ledger.analyze(groups, model, cfg["policy"], latency_ms=cfg["latency_ms"],
                                      impact_bps=cfg["impact_bps"]*scale)
    emit(90, "같은 수의 대조 종목과 선정 효과 비교")
    cross = contrast.analyze(groups, baseline, sample, cfg["policy"], latency_ms=cfg["latency_ms"],
                             impact_bps=cfg["impact_bps"])
    emit(97, "동일 거래일별 수익률과 최소 표본 확인")
    metrics = stats.analyze(books[1], cfg)
    metrics["interaction_bps"] = cross["interaction_bps"]
    s = sample["summary"]
    accounts, comparison = _tables(books)
    reasons = ["합성 자료는 운영 심사에서 제외합니다.", metrics["reason"], cross["reason"]]
    report = dict(run_id=payload["run_id"], decision="판정 불가", reason=" ".join(filter(None, reasons)),
                  cohort=dict(observations=s["frames"], selected=s["candidates"],
                              controls=s["controls"], missing=s["missing"]),
                  ledger=accounts, comparison=comparison, metrics=metrics, external_requests=0, promoted=False)
    return dict(registration=registration, order_enabled=False, report=report, cohort=sample, contrast=cross,
                models=versions, ledgers={str(k):v for k,v in books.items()})


class Study:
    """Share the guarded research database. Only the parent writes, after a full result."""

    def __init__(self, owner):
        self.owner = owner
        self.lock = threading.RLock()
        self.thread = self.job = self.registration = self.report = None
        self.revision = self.progress = 0
        self.checksum = self.error = self.message = ""
        self.loaded = self.closed = False

    def _checksum(self, seq, previous, kind, rid, blob):
        return _digest([self.owner.binding, "study46", seq, previous, kind, rid, hashlib.sha256(blob).hexdigest()])

    def _restore(self, export_id=None):
        _check(not self.closed)
        if self.loaded and export_id is None:
            return
        requested = None
        count, last, registration, report, message = 0, "", None, None, ""
        with self.owner.lock, self.owner._db() as db:
            if db is not None and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                                             "AND name='study46_log'").fetchone():
                for seq, kind, rid, blob, checksum in db.execute(
                        "SELECT seq, kind, rid, body, checksum FROM study46_log ORDER BY seq"):
                    _check(seq == count+1 and self._checksum(seq, last, kind, rid, blob) == checksum)
                    count, last = seq, checksum
                    if kind == "register":
                        registration = json.loads(zlib.decompress(blob))
                        report, message = None, "등록 완료"
                    elif kind == "finish":
                        archive = json.loads(zlib.decompress(blob))
                        self._validate_result(archive, registration, rid)
                        if rid == export_id:
                            requested = archive
                        report, message = archive["report"], "검증 완료"
                    else:
                        _check(kind in ("start", "cancel", "failed"))
                        report, message = None, "이전 검증이 중단됐습니다. 등록 조건을 확인해 주세요."
        if export_id is not None:
            _check(requested is not None)
            return requested
        self.registration, self.report, self.message = registration, report, message
        self.revision, self.checksum, self.loaded = count, last, True
        self.progress = 100 if report else 0

    @staticmethod
    def _validate_result(data, registration, rid):
        report = data["report"]
        _check(data["order_enabled"] is False and data["registration"] == registration
               and report["run_id"] == rid and report["external_requests"] == 0
               and report["promoted"] is False and report["decision"] == "판정 불가"
               and len(report["ledger"]) == 12 and len(report["comparison"]) == 72)

    def _append(self, kind, rid, data):
        seq = self.revision+1
        blob = zlib.compress(_serialize(data).encode())
        checksum = self._checksum(seq, self.checksum, kind, rid, blob)
        with self.owner.lock, self.owner._db(write=True) as db:
            db.execute("CREATE TABLE IF NOT EXISTS study46_log (seq INTEGER PRIMARY KEY, kind TEXT NOT NULL,"
                       "rid TEXT NOT NULL, body BLOB NOT NULL, checksum TEXT NOT NULL)")
            head = db.execute("SELECT seq, checksum FROM study46_log ORDER BY seq DESC LIMIT 1").fetchone()
            if (head or (0, "")) != (self.revision, self.checksum):
                self.loaded = False
                _check(False)
            db.execute("INSERT INTO study46_log VALUES(?,?,?,?,?)", (seq, kind, rid, blob, checksum))
        self.revision, self.checksum = seq, checksum

    def state(self):
        with self.lock:
            self._restore()
            return dict(order_enabled=False, revision=self.revision, busy=self.job is not None,
                        progress=self.progress, message=self.message, error=self.error,
                        registration=deepcopy(self.registration), report=deepcopy(self.report))

    def command(self, body):
        with self.lock:
            self._restore()
            _check(type(body) is dict and type(body.get("revision")) is int
                   and body["revision"] == self.revision and type(body.get("action")) is str)
            action = body["action"]
            args = set(body) - {"action", "revision"}
            if action == "cancel":
                _check(not args and self.job and not self.job.cancelled.is_set())
                self.job.stop()
                self.message = "중지 중"
                return self.state()
            _check(not self.job)
            if action == "register":
                _check(args == {"config"})
                _validate(body["config"])
                record = dict(id=uuid4().hex, config=deepcopy(body["config"]), plan=_plan(studio._synthetic()),
                              registered_at=datetime.now(KST).isoformat())
                self._append("register", record["id"], record)
                self.registration, self.report = record, None
                self.message, self.progress, self.error = "등록 완료", 0, ""
            else:
                _check(action == "run" and args == {"registration_id"} and self.registration
                       and body["registration_id"] == self.registration["id"])
                rid = uuid4().hex
                self._append("start", rid, dict(registration_id=self.registration["id"],
                                                started_at=datetime.now(KST).isoformat()))
                self.message, self.progress, self.error, self.report = "검증 준비", 0, "", None
                self.job = Job("study46", seconds=240)
                self.thread = threading.Thread(target=self._run, args=(rid,), name="ARGOS-study46", daemon=True)
                self.thread.start()
            return self.state()

    def _progress(self, value, message):
        with self.lock:
            if not self.job.cancelled.is_set():
                self.progress, self.message = value, message

    def _run(self, rid):
        job = self.job
        try:
            archive = job.run(dict(run_id=rid, registration=self.registration), self._progress)
            self._validate_result(archive, self.registration, rid)
        except Exception:
            archive = None
        with self.lock:
            try:
                if self.closed:
                    return
                if job.cancelled.is_set() or archive is None:
                    stopped = job.cancelled.is_set() and not job.expired.is_set()
                    self._append("cancel" if stopped else "failed", rid, {})
                    self.message, self.progress = "중지됨", 0
                    if not stopped:
                        self.error = "검증을 완료하지 못했습니다. 등록한 조건과 자료 버전을 확인하세요."
                else:
                    self._append("finish", rid, archive)
                    self.report, self.progress, self.message = archive["report"], 100, "검증 완료"
            except Exception:
                self.error, self.progress = "결과를 저장하지 못했습니다. 연구 기록을 확인하세요.", 0
            finally:
                self.job = None

    def export(self, run_id):
        with self.lock:
            _check(studio._rid(run_id))
            return self._restore(run_id)

    def close(self):
        with self.lock:
            self.closed = True
            if self.job:
                self.job.stop()
        if self.thread:
            self.thread.join(5)
