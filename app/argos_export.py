"""One read-only training export per profile. Never perform replay on the HTTP thread."""
from dataclasses import asdict
import json
import re
from threading import Lock, Thread

from app.argos_workers import Job


class Export:
    def __init__(self, scope, ledger_id):
        self.scope, self.ledger_id = scope, ledger_id
        self.lock = Lock()
        self.thread = self.job = None
        self.run_id = self.blob = self.summary = None
        self.error = ""
        self.closed = False

    def start(self, run_id):
        if (not isinstance(run_id, str) or not re.fullmatch("[a-f0-9]{32}", run_id)
                or self.scope.db == ":memory:"):
            raise ValueError
        with self.lock:
            if self.closed or self.job:
                raise ValueError
            self.run_id, self.error = run_id, ""
            self.blob = self.summary = None
            self.job = Job("training_data", seconds=90)
            self.thread = Thread(target=self._build, args=(self.job, run_id), daemon=True)
            self.thread.start()

    def _build(self, job, rid):
        try:
            result = job.run(dict(scope=dict(asdict(self.scope), db=str(self.scope.db)),
                                  ledger_id=self.ledger_id, run_id=rid))
            if result["run_id"] != rid or result["summary"]["rows"] != len(result["rows"]):
                raise ValueError
            blob = json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
            with self.lock:
                if not self.closed:
                    self.summary, self.blob = result["summary"], blob
        except Exception:
            with self.lock:
                self.error = "학습 자료를 만들 수 없습니다. 종료된 원본과 판단 기록을 확인하세요."
        finally:
            with self.lock:
                self.job = None

    def state(self, rid, download=False):
        with self.lock:
            if self.closed or self.run_id != rid or (download and not self.blob):
                raise ValueError
            if download:
                return self.blob
            return dict(run_id=self.run_id, busy=bool(self.job), summary=self.summary, error=self.error)

    def close(self):
        with self.lock:
            self.closed = True
            job, thread = self.job, self.thread
            self.blob = None
        if job:
            job.stop()
        if thread:
            thread.join(4)
