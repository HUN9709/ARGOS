"""No-send observation coordinator. Only committed feed snapshots can enter evaluation."""
from copy import deepcopy
from collections import deque
import re
import secrets
import threading
import time

from app.argos_feed import Capture, now, tape
from app.argos_feed_archive import pack
from app.argos_observe_store import Hypothetical, Journal
from app.argos_workers import Job
from app.argos_research_lock import observation_priority


LOCK = "관찰 전용 · 외부 주문·정정·취소 차단"
FAILURE = "관찰 원본·버전·저장소를 대조할 수 없습니다. 신규 송신은 잠겨 있습니다."
_PRACTICE = {"rehearse", "kiwoom_fixture"}
_COMMANDS = dict(demo={"scenario"}, inspect={"run_id"}, verify={"run_id"}, stop=set(),
                 rehearse={"scenario"}, kiwoom_fixture={"scenario"})


def frozen(account):
    state = {k: deepcopy(account[k]) for k in ("cash", "available", "reserved", "day", "version",
                                               "positions", "sellable")}
    state["open_orders"] = [{k: order[k] for k in ("symbol", "status", "action", "remaining")}
                            for order in account["open_orders"]]
    state.update(cap=10, fee_bps=account.get("fee_bps", 10), tax_bps=account.get("tax_bps", 20),
                 locked=account.get("locked", False))
    return state


def _fixture():
    return frozen(dict(day="2026-12-18", cash=10000000, available=10000000, reserved=0, version=0,
                       positions={}, sellable={}, open_orders=[]))


def _validate(body):
    if type(body) is not dict or type(body.get("action")) is not str:
        raise ValueError("관찰 명령을 확인하세요.")
    action = body["action"]
    if (action not in _COMMANDS or set(body) != {"action", "revision"} | _COMMANDS[action]
            or type(body["revision"]) is not int):
        raise ValueError("관찰 명령을 확인하세요.")
    if "run_id" in body and (type(body["run_id"]) is not str or not re.fullmatch("[a-f0-9]{32}", body["run_id"])):
        raise ValueError("관찰 기록을 선택하세요.")
    choices = ("normal", "gap") if action == "demo" else ("normal", "reject", "unknown", "blocked")
    if "scenario" in body and body["scenario"] not in choices:
        raise ValueError("로컬 시나리오를 선택하세요.")
    return action


class Observation:
    def __init__(self, scope, ledger_id, feed, *, notify=None):
        self.journal = Journal(scope, ledger_id)
        self.feed = feed
        self.session = secrets.token_hex(16)
        self.active = "idle"
        self.lock = threading.Lock()
        self.changed = threading.Condition(self.lock)
        self.revision = 0
        self.error = ""
        self.message = "시세를 구독하거나 로컬 관찰을 시작하세요."
        self.job = self.thread = self.report = self.inbox = None
        self.stop_event = threading.Event()
        self.closed = False
        self.notify = notify or (lambda key, message: None)  # Default delivery is the local event view.
        self.warning = ""
        self.research_active = lambda: False
        self.seen = -1
        self.last_seq = -1
        self.loaded = False

    def _event(self, key, message):
        try:
            self.journal.notice(key, now(), message)
            self.journal.deliver(self.notify)
            self.warning = ""
        except Exception:
            self.warning = "로컬 알림 전달 실패 · 기록 확인 필요"

    def state(self, rid=None):
        with self.lock:
            if not self.loaded:
                saved = self.journal.read()
                if saved:
                    self.report = saved["report"]
                    self.message = ("저장된 관찰 기록 · 자동 재개 안 함" if self.report["complete"]
                                    else "중단된 관찰 · 마지막 저장 순번 이후 미확인")
                self.loaded = True
            report = self.report
            if rid and (not report or report["run_id"] != rid):
                report = self.journal.read(rid)["report"]
            return dict(revision=self.revision, busy=self.active != "idle", active=self.active,
                        error=self.error, message=self.warning or self.message, order_enabled=False,
                        lock_reason=LOCK, report=report, recent=self.journal.recent(),
                        events=self.journal.events(), unsaved=self.feed.unsaved,
                        workers=dict(research=self.research_active(), decision=self.job is not None))

    def command(self, account, body):
        action = _validate(body)
        with self.lock:
            if self.closed or body["revision"] != self.revision:
                raise ValueError("관찰 상태가 바뀌었습니다. 새로 확인하세요.")
            if action == "stop":
                if self.active == "idle":
                    raise ValueError("진행 중인 관찰이 없습니다.")
                if self.active == "watch":
                    # Let the feed seal the final checkpoint and drain already committed input.
                    self.feed.cancel.set()
                    self.message = "시세 수집 중지 중 · 마지막 저장 순번 대조"
                    self.revision += 1
                else:
                    self._interrupt()
            else:
                if self.feed.active in ("demo", "stream", "history"):
                    raise ValueError("시세 수집을 마친 뒤 관찰 기록을 선택하세요.")
                self._start(action, account, body.copy())
        return self.state()

    def _start(self, action, account, body):
        if self.closed or self.active != "idle":
            raise ValueError("기존 관찰을 마친 뒤 다시 시도하세요.")
        account = _fixture() if action in _PRACTICE else frozen(account)
        self.active, self.error = action, ""
        self.stop_event = threading.Event()
        self.inbox = deque()
        if action == "watch":
            self.report, self.loaded = None, True
        self.seen = -1
        self.last_seq = -1
        self.message = "주문 없이 마감 입력을 확인하고 있습니다."
        self.revision += 1
        self.thread = threading.Thread(target=self._run, args=(action, account, body),
                                       daemon=True, name="argos-observation")
        self.thread.start()

    def begin(self, account, external):
        # Called before starting a new stream, never from a browser-supplied provider flag.
        with self.lock:
            self._start("watch", account, dict(external=external))

    def update(self, report):
        with self.lock:
            if self.active == "watch" and not self.stop_event.is_set():
                count = len(report["decisions"])
                if report["complete"] or (count and count > self.seen):
                    # Reports are cumulative. A slow child needs only the latest complete
                    # prefix, with the oldest wait time. Never merge past the stop marker.
                    if self.inbox and not report["complete"]:
                        self.inbox[-1] = (report, self.inbox[-1][1])
                    else:
                        self.inbox.append((report, time.monotonic()))
                    self.changed.notify()
                    self.seen = count
                    self.last_seq = report["last_seq"]

    def finish(self, error, final=None):
        with self.lock:
            if self.active == "watch":
                if final and final["last_seq"] > self.last_seq:
                    self.inbox.append((final, time.monotonic()))
                self.inbox.append((None, error))
                self.changed.notify()

    def _interrupt(self):
        self.stop_event.set()
        if self.active == "watch":
            self.feed.cancel.set()
            self.inbox.append((None, ""))
            self.changed.notify()
        if self.job:
            self.job.stop()
        self.message = "관찰 중지 중"
        self.revision += 1

    def stop(self):
        with self.lock:
            if self.active != "idle":
                self._interrupt()

    def close(self):
        with self.lock:
            self.closed = True
            if self.active != "idle":
                self._interrupt()
        if self.thread:
            self.thread.join(timeout=3)
        if not self.thread or not self.thread.is_alive():
            self.journal.close()

    def _compute(self, kind, **payload):
        job = Job(kind, seconds=12)
        with self.lock:
            if self.stop_event.is_set():
                raise InterruptedError
            self.job = job
        try:
            return job.run(payload)
        finally:
            with self.lock:
                self.job = None

    def _demo(self, action, body):
        source = body["scenario"] if action == "demo" else "normal"
        plan = tape.plan(symbols=["005930", "000660"])
        results = []
        capture = Capture(self.feed.archive, source, plan, 2000, results.append)
        for event in tape.demo(plan, source, momentum=True):
            capture.accept(event)
        capture.save(True)
        return results[-1]

    def _work(self, action, body):
        if action == "watch":
            while not self.stop_event.is_set():
                with self.changed:
                    self.changed.wait_for(lambda: self.inbox or self.stop_event.is_set())
                    if self.stop_event.is_set():
                        return
                    feed, mark = self.inbox.popleft()
                if not feed:
                    if mark:
                        raise ValueError(FAILURE)
                    return
                yield feed, mark, None
            return
        if action == "demo" or action in _PRACTICE:
            yield self._demo(action, body), time.monotonic(), None
            return
        rid = body["run_id"]
        if action == "verify":
            original = self.journal.begin_review(rid)
            with self.lock:
                self.report, self.loaded = original["report"], True
            counter = Hypothetical(original["report"]["evaluation"])
            feed = self.feed.archive.review(rid, counter)
            original["counterfactuals"] = counter.results(feed)
        else:
            original = None
            if any(r["run_id"] == rid for r in self.journal.recent()):
                raise ValueError("기존 관찰 기록은 재생 검증을 사용하세요.")
            feed = self.feed.archive.read(rid, verify=True)
        if feed.get("format") != "feed.v2" or feed["source"] == "history" or not feed["complete"]:
            raise ValueError("종료된 feed.v2 체결 기록이 필요합니다.")
        yield feed, time.monotonic(), original

    def _evaluate(self, feed, account, action, body, old, stamp, context):
        start = time.monotonic()
        facts = dict(feed)
        if old:
            context = old["context"]
            account = old["report"]["evaluation"]["account"]
            if old["report"]["last_seq"] != feed["last_seq"]:
                raise ValueError(FAILURE)
        if context["rehearsal"]:
            facts["rehearsal"] = True
        if context["completed"] is not None:
            facts["completed_at"] = context["completed"]
        watching = bool(action == "watch" and context["external"])
        measuring = watching and not (feed["complete"] or self.feed.cancel.is_set())
        if watching and not measuring:
            # A stop must not qualify a newly flushed cutoff as a live inference.
            facts.setdefault("completed_at", {})
        result = self._compute("decision", report=facts, account=account, time_live=measuring)
        evaluation = result["evaluation"]
        assessment = result["assessment"]
        if watching:
            context["completed"] = result["completed"]
            if measuring and not self.feed.cancel.is_set():
                context["before_stop"] |= assessment["ready"]
                context["valid_before_stop"] |= bool(evaluation["valid"])
        if not context["external"]:
            assessment.update(live=False, passed=False)
            if feed["source"] == "stream":
                assessment["reason"] = "모의 입력 또는 사후 분석 · 실수신 검증 제외"
        elif not context["before_stop"]:
            assessment.update(passed=False, reason="수집 중 연속 확정과 판단을 먼저 확인하세요.")
        elif not old or old["session"] == self.session:
            assessment.update(passed=False, reason="중지 후 앱을 다시 열고 관찰 기록을 재생하세요.")
        rehearsal = None
        if old:
            original = old["report"]
            if pack(evaluation) != pack(original["evaluation"]):
                raise ValueError(FAILURE)
            # A replay only compares observations. No broker simulator is called a second time.
            rehearsal = original["rehearsal"]
        elif action in _PRACTICE:
            kind = "kiwoom_fixture" if action == "kiwoom_fixture" else "rehearsal"
            rehearsal = self._compute(kind, evaluation=evaluation, scenario=body["scenario"],
                                      used=self.journal.used())
            if (rehearsal["external_requests"] or rehearsal["locked"] is not True
                    or rehearsal["environment"] != "local"
                    or (kind == "kiwoom_fixture" and rehearsal["transport"] != "loopback")):
                raise ValueError(FAILURE)
        report = dict(run_id=feed["run_id"], started=feed["started"], source=feed["source"],
                      complete=feed["complete"], verified=bool(old), evaluation=evaluation,
                      rehearsal=rehearsal, assessment=assessment, last_seq=feed["last_seq"],
                      segments=feed["segments"], elapsed_ms=round((time.monotonic()-start)*1000, 2),
                      lag_ms=round((start-stamp)*1000, 2), missed=feed["stats"]["missing"],
                      counterfactuals=old["counterfactuals"] if old else [],
                      quality=feed["quality"], gaps=feed["gaps"], observed_before_stop=context["before_stop"],
                      order_enabled=False, external_requests=0)
        report["observation_passed"] = bool(assessment["passed"] and evaluation["valid"]
                                            and context.get("valid_before_stop"))
        if old:
            report["replay_ms"] = report["elapsed_ms"]
            for key in ("elapsed_ms", "lag_ms"):
                report[key] = old["report"][key]
        if self.stop_event.is_set():
            raise InterruptedError
        if old:
            self.journal.verified(old, report)
        else:
            self.journal.save(dict(session=self.session, report=report, context=context))
        with self.lock:
            self.report = report
            self.loaded = True
            self.message = ("마감 판단과 재생 결과가 일치합니다." if old else
                            "주문 없이 판단을 기록했습니다." if feed["complete"] else "무주문 관찰 중")
        if feed["complete"]:
            self._event(feed["run_id"] + action, self.message)

    @observation_priority()
    def _run(self, action, account, body):
        error = ""
        context = dict(rehearsal=action in _PRACTICE, external=body.get("external", False),
                       completed=None, before_stop=False, valid_before_stop=False)
        try:
            for feed, stamp, old in self._work(action, body):
                self._evaluate(feed, account, action, body, old, stamp, context)
        except Exception:
            if not self.stop_event.is_set():
                error = FAILURE
                if action == "watch":
                    self.feed.cancel.set()
                self._event(secrets.token_hex(16), error)
        finally:
            with self.lock:
                if self.stop_event.is_set():
                    self.message = "관찰 중지 · 외부 송신 없음"
                if error:
                    self.message = ""
                    if self.report and self.report["run_id"] == body.get("run_id"):
                        self.report = dict(self.report, verified=False, observation_passed=False,
                                           assessment=dict(self.report["assessment"], passed=False))
                self.error, self.active = error, "idle"
                self.revision += 1
                self.inbox = None
                if self.closed:
                    self.journal.close()
