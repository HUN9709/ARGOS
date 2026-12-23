"""4.6 M–O. One durable queue, one isolated worker and no order path."""
from copy import deepcopy
from datetime import datetime
import sqlite3
import threading
from uuid import uuid4

from app.argos_rl_data import DEFAULTS,RequestError,checked,datasets,prepare,require
from app.argos_rl_runtime import Halt,Runtime,idle_usage
from app.argos_rl_store import Journal
from app.argos_timing import KST


class Conflict(RequestError):
    pass


def now():
    return datetime.now(KST).isoformat(timespec="seconds")


class ResearchQueue:
    def __init__(self,server,base=None):
        self.server = server
        self.runtime = Runtime(base)
        self.store = Journal(server.scope,server.app.account["account_id"])
        self.lock = threading.RLock()
        self.wake = threading.Event()
        self.thread = self.data = self.running = self.intent = None
        self.closed = False
        self.message = self.error = ""
        self.usage = idle_usage()

    def _load(self):
        if self.data is not None:
            return
        data = self.store.load()
        dirty = False
        for job in data["jobs"]:
            if job["status"] in ("running","queued"):
                job.update(status="paused",message="앱이 재시작됐습니다. 이어 하기를 선택하세요.")
                dirty = True
        if dirty:
            self.store.save(data)
        self.data = data

    def _save(self,**kwargs):
        try:
            self.store.save(self.data,**kwargs)
        except Exception:
            self.data = None
            raise

    def _find(self,uid):
        job = next((j for j in self.data["jobs"] if j["id"]==uid),None)
        require(job,"저장된 실험을 다시 선택하세요.")
        return job

    def _blocked(self,idle_only):
        app = self.server
        if app.mock54 or app.gateway.enabled or app.app.modes.can_trade("paper"):
            return "거래 중에는 학습을 일시 중지합니다."
        if app.observation.thread and app.observation.thread.is_alive():
            return "장중 판단이 끝나면 대기 작업을 시작합니다."
        if idle_only and (app.feed.active!="idle" or app.feed.backfill or app.depth.active!="idle"
                          or any(w.thread and w.thread.is_alive() for w in (
                              app.us,app.context,app.studio,app.lab,app.diagnostics,app.history,app.forward,app.study46))):
            return "다른 연구·수집 작업이 끝날 때까지 대기합니다."
        return ""

    def state(self):
        # Historical selection is a main-thread operation. Workers receive a sealed subset only.
        sources = datasets(self.server.forward)
        with self.lock:
            self._load()
            info = self.runtime.probe()
            cfg = dict(DEFAULTS,threads=min(4,info["cores"]),
                       ram_gb=max(2,min(8,int(info["ram_gb"]))),vram_gb=max(1,min(8,int(info["vram_gb"]))))
            first = next((j for j in reversed(self.data["jobs"]) if j["status"] in ("queued","running")),None)
            blocked = self._blocked(first["config"]["idle_only"] if first else True)
            return dict(revision=self.data["revision"],jobs=deepcopy(self.data["jobs"]),order_enabled=False,
                        usage=self.usage.copy(),message=self.message,error=self.error,defaults=cfg,runtime=info,
                        datasets=sources,blocked=blocked)

    def export(self,uid):
        with self.lock:
            self._load()
            job = self._find(uid)
            require(job["status"]=="completed")
            return self.store.export(job)

    def command(self,body):
        require(type(body) is dict and type(body.get("revision")) is int and type(body.get("action")) is str)
        action = body["action"]
        require(action in ("submit","cancel","pause","resume","retry"))
        require(set(body)=={"action","revision","config" if action=="submit" else "id"})
        with self.lock:
            self._load()
            if self.closed or self.data["revision"]!=body["revision"]:
                raise Conflict("학습 대기열이 변경됐습니다. 다시 확인하세요.")
            self.error = self.message = ""
            if action=="submit":
                require(sum(j["status"] in ("running","queued","paused") for j in self.data["jobs"])<12,
                        "진행 중이거나 중지된 작업은 12개까지 가능합니다.")
                cfg = checked(body["config"])
                self.runtime.check(cfg)
                payload = prepare(cfg,self.server.forward)
                job = dict(id=uuid4().hex,status="queued",config=cfg,data_id=payload["data_id"],
                           message="학습 대기",progress=0,created_at=now(),report=None,attempts=0,events=[])
                self.data["jobs"].insert(0,job)
                self._save(payload=payload)
            else:
                job = self._find(body["id"])
                status = job["status"]
                if action in ("pause","cancel"):
                    require(status in ("queued","running") or action=="cancel" and status=="paused")
                    target = "paused" if action=="pause" else "cancelled"
                    if status=="running":
                        self.intent = target
                        job["message"] = "최근 체크포인트를 보존하고 중지하는 중입니다."
                    else:
                        job.update(status=target,message="일시정지" if target=="paused" else "취소됨")
                else:
                    require((action,status) in (("resume","paused"),("retry","failed")))
                    if action=="retry":
                        require(sum(j["status"] in ("running","queued","paused") for j in self.data["jobs"])<12,
                                "진행 중이거나 중지된 작업은 12개까지 가능합니다.")
                    self.runtime.check(job["config"])
                    self.store.input(job)
                    job.update(status="queued",message="저장된 회차에서 재개 대기")
                job["events"].append(dict(at=now(),event=action))
                self._save()
            self._start()

    def _start(self):
        self.wake.set()
        if not self.thread or not self.thread.is_alive():
            self.thread = threading.Thread(target=self._loop,name="ARGOS-rl",daemon=True)
            self.thread.start()

    def _loop(self):
        while True:
            try:
                with self.lock:
                    if self.closed:
                        return
                    self._load()
                    waiting = [j for j in reversed(self.data["jobs"]) if j["status"]=="queued"]
                    if not waiting:
                        self.thread = None
                        return
                    job = next((j for j in waiting if not self._blocked(j["config"]["idle_only"])),None)
                    if job:
                        self.running,self.intent = job["id"],None
                        job.update(status="running",message="전용 학습 프로세스를 시작합니다.",attempts=job["attempts"]+1)
                        job["events"].append(dict(at=now(),event="start"))
                        self.usage = idle_usage()
                        self._save()
                    self.wake.clear()
                if job:
                    self._execute(job)
                else:
                    self.wake.wait(.75)
            except Exception:
                with self.lock:
                    self.error = "학습 기록의 무결성과 저장 공간을 확인하세요. 대기열을 중지했습니다."
                    self.running = None
                    self.thread = None
                    self.data = None
                return

    def _execute(self,job):
        def update(pct,msg,usage):
            with self.lock:
                if not self.intent:
                    job.update(progress=pct,message=msg)
                self.usage = usage

        def stopping():
            with self.lock:
                if self.closed or self.intent:
                    return True
                if self._blocked(job["config"]["idle_only"]):
                    self.intent = "queued"
                    return True
                return False

        report = None
        status,detail = "failed","학습 자료, 장치와 저장 위치를 확인하세요."
        try:
            payload = self.store.input(job)
            folder = self.store.directory(job["id"])
            report = self.runtime.run(payload,folder,update,stopping)
            status,detail = "completed","정책 저장 및 검증 결과 대조 완료"
        except Halt as exc:
            if exc.code in ("ram","vram","paused","busy"):
                status = "paused"
            detail = str(exc)
        except Exception:
            # No paths, raw provider errors or subprocess text cross the desktop boundary.
            pass
        with self.lock:
            if self.intent or self.closed:
                status = self.intent or "paused"
                if self.closed and status=="queued":
                    status = "paused"
                detail = dict(queued="장중 작업을 우선합니다. 완료 후 자동으로 이어갑니다.",
                              paused="최근 완료한 회차까지 보존했습니다.",cancelled="취소됨")[status]
            done = status=="completed"
            job.update(status=status,message=detail,report=report if done else None)
            job["events"].append(dict(at=now(),event=status,message=detail))
            job["usage"] = self.usage.copy()
            if not done:
                job["progress"] = min(99,job["progress"])
            self._save(complete=job if done else None)
            self.message = detail
            self.usage = idle_usage()
            self.running = self.intent = None

    def pause(self):
        with self.lock:
            if self.running and self.intent!="cancelled":
                self.intent = "paused"
            if self.data:
                queued = [j for j in self.data["jobs"] if j["status"]=="queued"]
                for job in queued:
                    job.update(status="paused",message="앱에서 일시정지했습니다.")
                if queued:
                    self._save()
            self.wake.set()

    def close(self):
        with self.lock:
            if self.closed:
                return
            self.closed = True
            try:
                self.pause()
            except (OSError,ValueError,RuntimeError,sqlite3.Error):
                self.error = "저장되지 않은 작업은 다음 실행 시 일시정지합니다."
            self.wake.set()
            thread = self.thread
        if thread:
            thread.join(14)
        if not thread or not thread.is_alive():
            self.store.close()
