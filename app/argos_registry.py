"""Local append-only walk-forward registry, bound to one Studio history."""
from copy import deepcopy
from datetime import datetime
import hashlib
import json
import threading
from uuid import uuid4
import zlib

from app.argos_forward import check, plan, MAX_TRIALS, VERSION, STRATEGIES, DEFAULT
from app import argos_benchmark as benchmark
from app.argos_studio import _rid, SEEDS
from app.argos_timing import KST
from app.argos_workers import Job
from argos_replay import _digest, _serialize


def _now():
    return datetime.now(KST).isoformat(timespec="seconds")


def verify_result(data, record, phase, rid, frozen_id=None):
    report = data["report"]
    check(data["version"] == VERSION and data["registration"] == record and data["order_enabled"] is False
          and report["promoted"] is False and report["external_requests"] == 0
          and report["phase"] == phase and report["run_id"] == rid and _rid(rid)
          and data["selection"]["registration"] == _digest(record)
          and report["selection_id"] == _digest(data["selection"])
          and (phase == "walk" or frozen_id == report["selection_id"]))
    schedule = record["plan"]["schedule"]
    expected = schedule["folds"] if phase == "walk" else [schedule["final"]]
    pairs = sorted((s,p) for s in SEEDS for p in STRATEGIES)
    check(sorted((r["seed"],r["strategy"]) for r in report["rows"]) == pairs
          and report["days"] == sum(s["test"][1]-s["test"][0] for s in expected)
          and len(report["folds"]) == len(data["evidence"]) == len(expected))
    for segment, split in zip(data["evidence"],expected):
        check(segment["split"] == split and sorted((a["seed"],a["strategy"]) for a in segment["accounts"]) == pairs
              and all(a["reconciled"] is True and len(a["days"])==split["test"][1]-split["test"][0]
                      and a["profit"] == sum(d["profit"] for d in a["days"])
                      and a["fills"] == sum(d["fills"] for d in a["days"]) for a in segment["accounts"]))
    benchmark.validate(data, record, expected)
    if record["plan"].get("execution") == "minute_volume_proxy":
        counters = ("requested_qty","filled_qty","unfilled_qty","partial_orders")
        for row in report["rows"]:
            accounts = [a for part in data["evidence"] for a in part["accounts"]
                        if (a["seed"],a["strategy"]) == (row["seed"],row["strategy"])]
            check(all(a["execution"] == "minute_volume_proxy"
                      and a["diagnostics"]["requested_qty"] == a["diagnostics"]["filled_qty"] + a["diagnostics"]["unfilled_qty"]
                      and all(type(a["diagnostics"][k]) is int and a["diagnostics"][k] >= 0 for k in counters)
                      for a in accounts)
                  and all(row[k] == sum(a["diagnostics"][k] for a in accounts) for k in counters))
    frozen = data["selection"]["frozen"]
    check(frozen["split"]==schedule["final"])
    for segment in [frozen,*data["evidence"]]:
        check(set(segment["versions"]) == {str(seed) for seed in SEEDS})
        for seed in SEEDS:
            item = segment["versions"][str(seed)]
            dates = item["calibration"]["validation_days"]
            check(_digest(item["bundle"]) == item["model_id"]
                  and dates == sorted(set(dates)) and [dates[0],dates[-1]] == segment["validation_dates"]
                  and len(dates)==record["config"]["validation_days"])
    if phase=="final":
        check(all(value == data["evidence"][0][key] for key,value in frozen.items()))


def _bounds(cfg, market, final=False):
    # Track exposure by symbol and date. A new import, different seed or partially
    # overlapping basket must not reopen dates that were already evaluated.
    n = cfg["days"] - (0 if final else cfg["holdout_days"])
    if market:
        return market["symbols"], int(market["dates"][n-1].replace("-",""))
    return [cfg["seed"]], n


class Registry:
    """Serialize admission with a database head check before starting any worker."""

    def __init__(self, owner):
        self.owner = owner
        self.history_source = None
        self.lock = threading.RLock()
        self.job = self.thread = self.active = None
        self.closed = False
        self.loaded = False
        self.progress, self.error, self.message = 0, "", ""
        self._reset()

    def _reset(self):
        self.revision, self.head = 0, ""
        self.records, self.history = {}, {}
        self.highwater, self.trials = {}, {}
        self.current = self.selected = self.report = None

    def _apply(self, event):
        rid, kind = event["id"], event["kind"]
        if kind == "register":
            self.current = rid
            self.records[rid] = event
            self.selected = self.report = None
        elif kind == "start":
            record = self.records[event["registration_id"]]
            cfg = record["config"]
            check(rid not in self.history and event["phase"] in ("walk","final"))
            market = record["plan"].get("market")
            groups,limit = _bounds(cfg, market, event["phase"]=="final")
            for key in groups:
                self.highwater[key] = max(limit, self.highwater.get(key,0))
                if event["phase"] == "walk":
                    self.trials[key,limit] = self.trials.get((key,limit),0)+1
            self.history[rid] = dict(event, status="interrupted", config=cfg, label=record["label"])
            if market:
                self.history[rid].update(data_id=market["id"],dataset=market["source"],symbols=groups,limit=limit,
                                         input_id=_digest([market["symbols"],market["dates"],market["day_digests"]]))
        else:
            check(kind in ("complete","cancelled","failed") and self.history[rid]["status"]=="interrupted")
            self.history[rid].update(status=kind, **event["summary"])
            if kind == "complete":
                self.selected = rid

    def _load(self):
        check(not self.closed)
        if self.loaded:
            return
        self._reset()
        with self.owner.lock, self.owner._db() as db:
            if db is not None and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='forward_log'").fetchone():
                for n, info, checksum in db.execute("SELECT seq, info, checksum FROM forward_log ORDER BY seq"):
                    check(n == self.revision+1 and self._hash(n,info) == checksum)
                    self._apply(json.loads(info))
                    self.revision, self.head = n, checksum
        if self.selected:
            self.report = self._fetch(self.selected)["report"]
        self.loaded = True

    def _hash(self, n, info):
        return _digest([self.owner.binding, "forward", n, self.head, info])

    def _append(self, event, blob=None):
        n = self.revision+1
        info = _serialize(event)
        checksum = self._hash(n,info)
        with self.owner.lock, self.owner._db(write=True) as db:
            db.execute("CREATE TABLE IF NOT EXISTS forward_log (seq INTEGER PRIMARY KEY, info TEXT NOT NULL,"
                       " checksum TEXT NOT NULL, evidence BLOB)")
            last = db.execute("SELECT seq,checksum FROM forward_log ORDER BY seq DESC LIMIT 1").fetchone()
            if (last or (0,"")) != (self.revision,self.head):
                self.loaded = False
                check(False,"다른 창에서 이력이 변경됐습니다. 상태를 다시 확인하세요.")
            db.execute("INSERT INTO forward_log VALUES(?,?,?,?)",(n,info,checksum,blob))
        self._apply(event)
        self.revision, self.head = n, checksum

    def _fetch(self, rid):
        check(_rid(rid) and rid in self.history)
        item = self.history[rid]
        check(item["status"]=="complete")
        with self.owner.lock, self.owner._db() as db:
            check(db is not None)
            row = db.execute("SELECT evidence FROM forward_log WHERE seq=?", (item["seq"],)).fetchone()
            check(row and hashlib.sha256(row[0]).hexdigest() == item["digest"])
        data = json.loads(zlib.decompress(row[0]))
        verify_result(data,self.records[item["registration_id"]],item["phase"],rid,item["selection_id"])
        return data

    def _admission(self, cfg, market=None):
        groups,limit = _bounds(cfg,market)
        if any(self.highwater.get(key,0) > limit for key in groups):
            if market:
                return "이 종목의 최종 기간을 이미 열었습니다. 더 최근의 미사용 구간이 필요합니다."
            return "이 자료의 최종 구간은 이미 열렸습니다. 아직 보지 않은 기간 또는 새 자료 시드를 선택하세요."
        if any(self.trials.get((key,limit),0) >= MAX_TRIALS for key in groups):
            return "이 자료의 실험 횟수를 모두 사용했습니다."
        return ""

    def _available(self):
        if self.current is None:
            return "register", ""
        runs = [run for run in self.history.values() if run["registration_id"] == self.current]
        if not runs:
            return "walk",""
        if len(runs)==1 and runs[0]["status"]=="complete":
            return "final",runs[0]["id"]
        return "register",""

    def state(self):
        with self.lock:
            self._load()
            action,source = self._available()
            history = []
            for row in reversed(list(self.history.values())):
                info = {k:v for k,v in row.items() if k not in ("seq","digest")}
                if row["id"] == self.active:
                    info["status"] = "running"
                history.append(info)
            comparison = None
            if self.selected:
                # A user can select a past run while a different setup is active.
                record = self.records[self.history[self.selected]["registration_id"]]
                comparison = benchmark.compare(self.report, record)
            return deepcopy(dict(order_enabled=False, revision=self.revision, busy=self.job is not None,
                error=self.error, message=self.message, progress=self.progress, history=history,
                benchmark=comparison,
                registration=self.records.get(self.current), report=self.report, selected=self.selected,
                next_action=action, source=source, defaults=DEFAULT, max_trials=MAX_TRIALS))

    def command(self, body):
        with self.lock:
            self._load()
            check(type(body) is dict and type(body.get("revision")) is int and body["revision"]==self.revision)
            op = body.get("action")
            args = set(body)-{"action","revision"}
            if op=="cancel":
                check(not args and self.job and not self.job.cancelled.is_set())
                self.job.stop()
                self.message = "중지 중"
                return self.state()
            check(not self.job)
            if op=="select":
                check(args=={"run_id"})
                self.report = self._fetch(body["run_id"])["report"]
                self.selected = body["run_id"]
                self.message, self.error = "저장된 결과 조회", ""
                return self.state()
            if op=="register":
                check(args in ({"label","config"},{"label","config","dataset_token"}))
                market = None
                if "dataset_token" in args:
                    check(self.history_source is not None)
                    market = self.history_source.freeze(body["dataset_token"])
                label = body["label"]
                check(type(label) is str and 1 <= len(label.strip()) <= 48 and label.isprintable())
                cfg = deepcopy(body["config"])
                design = plan(cfg,market)
                blocked = self._admission(cfg,market)
                check(not blocked,blocked)
                self._append(dict(kind="register",id=uuid4().hex,label=label.strip(),config=cfg,
                                  plan=design,registered_at=_now()))
                self.message,self.progress,self.error = "등록 완료 · 최종 평가 봉인",0,""
                return self.state()
            expected,source = self._available()
            check(op in ("walk","final") and op==expected and self.current
                  and body.get("registration_id")==self.current)
            record = self.records[self.current]
            market = record["plan"].get("market")
            check(_digest(record["plan"]) == _digest(plan(record["config"],market)))
            rid = uuid4().hex
            payload = dict(phase=op,run_id=rid,registration=record)
            if op=="final":
                check(args=={"registration_id","source","selection_id"} and body["source"]==source
                      and body["selection_id"]==self.history[source]["selection_id"])
                data = self._fetch(source)
                payload.update(selection_id=body["selection_id"], selection=data["selection"])
            else:
                check(args=={"registration_id"})
                blocked = self._admission(record["config"],market)
                check(not blocked,blocked)
            # Persist consumption first. An interrupted final cannot be retried with new settings.
            self._append(dict(kind="start",id=rid,phase=op,registration_id=self.current,
                              source=source,started_at=_now()))
            self.job,self.active = Job("forward",seconds=3600),rid
            self.message,self.progress,self.error = "실험 준비",0,""
            self.thread = threading.Thread(target=self._run,args=(payload,),name="ARGOS-forward",daemon=True)
            self.thread.start()
            return self.state()

    def _progress(self,n,message):
        with self.lock:
            if not self.job.cancelled.is_set():
                self.progress,self.message = n,message

    def _run(self,payload):
        job = self.job
        rid = payload["run_id"]
        try:
            if "market" in payload["registration"]["plan"]:
                payload["rows"] = self.history_source.selected_rows(payload["registration"],payload["phase"]=="final")
            archive = job.run(payload,self._progress)
            verify_result(archive,payload["registration"],payload["phase"],rid,payload.get("selection_id"))
            report = archive["report"]
            blob = zlib.compress(_serialize(archive).encode(),3)
            summary = dict(seq=self.revision+1,digest=hashlib.sha256(blob).hexdigest(),
                           selection_id=report["selection_id"], metrics=report["metrics"], days=report["days"],
                           rows=report["rows"],matched=report["matched"],comparisons=report["comparisons"])
        except Exception:
            blob = None
        with self.lock:
            try:
                if self.closed:
                    return
                if job.cancelled.is_set() or not blob:
                    stopped = job.cancelled.is_set() and not job.expired.is_set()
                    self._append(dict(kind="cancelled" if stopped else "failed", id=rid,summary={}))
                    self.message,self.progress = "실험 중지",0
                    if not stopped:
                        self.error = "실험을 완료하지 못했습니다. 자료와 실행 조건을 확인하세요."
                    return
                self._append(dict(kind="complete",id=rid,summary=summary),blob)
                self.report,self.message,self.progress = report,"검증 완료",100
            except Exception:
                self.error,self.progress,self.loaded = "기록 저장 실패 · 상태를 다시 확인하세요.",0,False
            finally:
                self.job = self.active = None

    def export(self, rid):
        with self.lock:
            check(not self.job)
            selected = self.selected
            self.loaded = False
            self._load()
            if selected and self.selected != selected:
                self.report = self._fetch(selected)["report"]
                self.selected = selected
            return self._fetch(rid)

    def close(self):
        with self.lock:
            self.closed = True
            if self.job:
                self.job.stop()
        if self.thread:
            self.thread.join(6)
