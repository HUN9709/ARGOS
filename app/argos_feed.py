"""Read-only mock market capture. This module holds no order gateway or paper session."""
from contextlib import closing
from datetime import datetime, timezone, timedelta
import re
import secrets
import sqlite3
import threading
import time
from time import time as wall_seconds

from app import argos_feed_archive as storage
from app.argos_feed_archive import Archive, BAD, last_trade, result, tape
from app.argos_keys import CredentialStore, KeyErrorLocal
from app.argos_modules import load
from app.argos_scope import policy


adapter = load("data.kiwoom")
KST = timezone(timedelta(hours=9))
FLUSH_SECONDS = .60
WATCH_SECONDS = .075
SUSPEND_SECONDS = 5
RETRY_DELAYS = (1, 2, 4, 8, 16) + (30,) * 22
_OPTIONS = {"symbols", "risk", "capacity", "wait_ms"}
_ACTIONS = {
    "register": set(), "paste": set(), "delete": set(), "stop": set(), "verify": {"run_id"},
    "show_paste": set(), "cancel_paste": set(),
    "history": _OPTIONS, "stream": _OPTIONS, "demo": _OPTIONS | {"scenario"},
}


def now():
    return datetime.now(KST).isoformat(timespec="milliseconds")


def exposure(account):
    held = sorted(s for s, n in account["positions"].items() if n)
    pending, unknown = [], []
    for o in account["open_orders"]:
        (unknown if o["status"] == "UNKNOWN" else pending).append(o["symbol"])
    return (held, sorted(set(pending)), sorted(set(unknown)))


def _settings(body, required):
    action = body.get("action") if type(body) is dict else None
    if (not isinstance(action, str) or action not in _ACTIONS
            or set(body) != {"action", "revision"} | _ACTIONS[action] or type(body["revision"]) is not int):
        raise ValueError("시세 요청 항목을 확인하세요.")
    if action == "verify":
        if not isinstance(body["run_id"], str) or not re.fullmatch("[a-f0-9]{32}", body["run_id"]):
            raise ValueError("저장된 시세 기록을 선택하세요.")
    if action not in ("demo", "history", "stream"):
        return None
    if action == "demo" and body["scenario"] not in ("normal", "gap"):
        raise ValueError("로컬 시나리오를 확인하세요.")
    for key in ("symbols", "risk"):
        codes = body[key]
        if (type(codes) is not list or len(codes) > 20
                or not all(type(s) is str and re.fullmatch("[0-9]{6}", s) for s in codes)
                or len(set(codes)) != len(codes)):
            raise ValueError("6자리 종목코드를 중복 없이 최대 20개 입력하세요.")
    limit, wait = body["capacity"], body["wait_ms"]
    if type(limit) is not int or not 1 <= limit <= 20 or type(wait) is not int or not 0 <= wait <= 60000:
        raise ValueError("구독 한도 또는 대기 시간을 확인하세요.")
    plan = tape.plan(*required, body["risk"], body["symbols"], limit)
    if plan["blocked"] or not plan["active"]:
        raise ValueError("필수 구독 한도와 종목을 확인하세요.")
    return plan


def _live(auth="unknown"):
    return dict(auth=auth, subscribed=False, last_tick_at=None, last_delay_ms=None,
                last_saved_at=None, paused_reason="", order_enabled=False)


class Capture:
    """Owned by a single worker. No credentials or raw responses pass through this boundary."""

    def __init__(self, archive, source, plan, wait_ms, publish):
        self.archive = archive
        self.meta = dict(run_id=secrets.token_hex(16), source=source, started=now(),
                         format="feed.v2", wait_ms=wait_ms)
        self.projection = tape.Projection(plan, wait_ms)
        self.writer = tape.Tape(plan)
        self.publish = publish
        self.events = []
        self.chain = b""
        self.last_tick = None
        self.next_update = 0
        self.failed = False

    def append(self, item):
        self.accept(self.writer.append(item))

    def accept(self, event):
        self.projection.accept(event)
        self.events.append(event)
        if event["kind"] == "tick" and not event["duplicate"]:
            self.last_tick = last_trade(event)
        boundary = event["seq"] % storage.SEGMENT_SIZE == 0
        if event["kind"] != "stop" and (boundary or (
                self.meta["source"] == "stream" and (time.monotonic() >= self.next_update
                or len(self.events) >= 2048 or event["kind"] in ("disconnect", "reconnect", "clock")))):
            self.save(False)

    def pulse(self, stamp):
        deadline = self.projection.next_deadline
        if deadline is not None and datetime.fromisoformat(stamp) >= deadline:
            self.append(dict(kind="clock", collected=stamp))
        elif self.events and time.monotonic() >= self.next_update:
            self.save(False)

    def save(self, complete):
        if not self.events:
            return
        self.failed = True
        report = result(dict(self.meta, last_saved_at=now()), self.projection.snapshot(),
                        self.last_tick, complete)
        self.chain = self.archive.checkpoint(report, self.events, self.chain)
        self.events.clear()
        self.failed = False
        self.next_update = time.monotonic() + FLUSH_SECONDS
        self.publish(report)


class Feed:
    """One capture per app. External connections require a fresh, explicit action."""

    def __init__(self, scope, ledger_id, *, vault=None, client_factory=adapter.KiwoomMock):
        binding = policy.fingerprint("feed.v1", scope.context("feed").namespace("history"), ledger_id)
        self.account = scope.account
        self.vault = vault or CredentialStore(binding, scope.db == ":memory:")
        self.archive = Archive(scope.db, binding)
        self.factory = client_factory
        self.client = None
        self.thread = None
        self.lock = threading.RLock()
        self.cancel = threading.Event()
        self.revision = 0
        self.active = "idle"
        self.backfill = False
        self.registered = None
        self.live = _live()
        self.connected = False
        self.closed = False
        self.exposure = None
        self.report = None
        self.message = "모의 시세 전용 · 주문 기능 없음"
        self.error = ""
        self.changed = False
        self.observer = None
        self.capture = None

    @property
    def unsaved(self):
        current = self.capture
        return len(current.events) if current else 0

    def close(self):
        with self.lock:
            self.closed = True
            self.cancel.set()
            self.client = None
            worker = self.thread
        if worker and worker.is_alive():
            worker.join(timeout=3)
        if not worker or not worker.is_alive():
            self.archive.close()

    def sync(self, account):
        current = exposure(account)
        with self.lock:
            if self.exposure is not None and current != self.exposure:
                self.revision += 1
                if self.active in ("history", "stream"):
                    self.changed = True
                    self.cancel.set()
            self.exposure = current

    def _key_status(self):
        if self.registered is None:
            try:
                self.registered = self.vault.exists()
            except (OSError, KeyErrorLocal):
                self.registered = False
                self.error = "Windows 자격 증명 관리자 상태를 확인하세요."

    def state(self, account, rid=None):
        self.sync(account)
        with self.lock:
            self._key_status()
            report = self.report
            recent = self.archive.recent()
            if rid and (not report or report["run_id"] != rid):
                report = self.archive.read(rid)
            elif not report and recent and self.active == "idle":
                report = self.archive.read(recent[0]["run_id"])
                self.report = report
                if not report["complete"]:
                    self.message = "중단된 수집의 마지막 저장 구간입니다. 새 수집은 직접 시작하세요."
                    self.live["paused_reason"] = "마지막 저장 순번 이후 미확인"
            return dict(environment="kiwoom-mock", account=self.account, revision=self.revision,
                        registered=self.registered, can_register=self.vault.enabled,
                        busy=self.active != "idle", active=self.active, message=self.message,
                        error=self.error, connected=self.connected, recent=recent, report=report,
                        live=self.live.copy(), storage=self.archive.storage(),
                        required=sorted(set().union(*self.exposure)))

    def command(self, account, body):
        self.sync(account)
        with self.lock:
            self._key_status()
            plan = _settings(body, self.exposure)
            if self.closed or body["revision"] != self.revision:
                raise ValueError("시세 설정이 바뀌었습니다. 최신 상태를 확인하세요.")
            action = body["action"]
            if action in ("show_paste", "cancel_paste"):
                if self.active != "paste" or self.cancel.is_set():
                    raise ValueError("열려 있는 Windows 키 입력 창이 없습니다.")
                if action == "cancel_paste":
                    self.cancel.set()
                    self.message = "Windows 키 입력 창을 닫고 있습니다."
                else:
                    self.vault.show_paste()
                    self.message = "Windows 키 입력 창을 다시 표시합니다. Alt+Tab으로도 전환할 수 있습니다."
                self.revision += 1
                return self.state(account)
            if action == "stop":
                if self.active not in ("history", "stream"):
                    raise ValueError("진행 중인 시세 수집이 없습니다.")
                self.cancel.set()
                self.message = "시세 수집 중지 중"
                self.revision += 1
                return self.state(account)
            if self.active != "idle" or self.backfill:
                raise ValueError("기존 시세 작업을 마친 뒤 다시 시도하세요.")
            if action in ("stream", "history") and not self.registered:
                raise ValueError("모의투자용 키를 먼저 등록하세요.")
            if action in ("register", "paste", "delete") and not self.vault.enabled:
                raise ValueError("Windows 디스크 프로필이 필요합니다.")
            if action == "delete":
                self.client = None
                try:
                    self.vault.delete()
                except (OSError, KeyErrorLocal):
                    raise ValueError("저장된 키를 삭제하지 못했습니다.") from None
                self.registered = False
                self.live = _live()
                self.revision += 1
                self.error = ""
                self.message = "이 PC에 저장한 키를 삭제했습니다. 키움 발급 상태는 유지됩니다."
                return self.state(account)
            if self.observer and action in ("demo", "stream"):
                official = (self.factory is adapter.KiwoomMock and
                            (self.client is None or type(self.client) is adapter.KiwoomMock))
                self.observer.begin(account, action == "stream" and official)
            if action == "verify":
                self.report = self.archive.read(body["run_id"])
            elif plan:
                self.report = None
            if action in ("history", "stream"):
                self.live = _live("pending")
            elif action in ("register", "paste"):
                self.live = _live()
            self.active, self.changed, self.error = action, False, ""
            self.message = {"register": "Windows에서 모의투자 키 파일을 차례로 선택하세요.",
                            "paste": "Windows 창에 모의투자 App Key와 App Secret을 각각 붙여넣으세요.",
                            "verify": "원본 시세와 구독 목록을 다시 계산하고 있습니다.",
                            "demo": "로컬 재생 중"}.get(action, "키움 모의 서버에 연결 중")
            self.revision += 1
            self.cancel = threading.Event()
            self.thread = threading.Thread(target=self._worker, args=(body.copy(), plan),
                                           name="argos-feed", daemon=True)
            self.thread.start()
            return self.state(account)

    def _publish(self, report):
        with self.lock:
            self.report = report
            if self.active in ("history", "stream"):
                self.live["last_saved_at"] = report["last_saved_at"]
            if self.observer and self.active in ("stream", "demo"):
                self.observer.update(report)

    def _connection(self, connected, message):
        with self.lock:
            self.connected, self.message = connected, message

    def _listen(self, client, plan, capture, reconnect):
        """Serialize the clock with incoming rows even when recv is blocked."""
        gate, halt = threading.Lock(), threading.Event()
        last_wall, last_good = wall_seconds(), now()
        failures = []

        def awake():
            nonlocal last_wall, last_good
            wall = wall_seconds()
            if halt.is_set() or self.cancel.is_set():
                halt.set()
                return False
            # No deadline or queued tick may bridge an unobserved sleep / clock jump.
            if not 0 <= wall - last_wall < SUSPEND_SECONDS:
                halt.set()
                if self.connected:
                    self._disconnect(capture, last_good)
                return False
            last_wall, last_good = wall, now()
            return True

        def watch():
            try:
                while not halt.wait(WATCH_SECONDS):
                    with gate:
                        if not awake():
                            return
                        if self.connected:
                            capture.pulse(last_good)
            except Exception as exc:
                failures.append(exc)
                halt.set()

        timer = threading.Thread(target=watch, name="argos-feed-clock", daemon=True)
        timer.start()
        try:
            with closing(client.stream(plan["active"], halt)) as rows:
                for row in rows:
                    with gate:
                        if not awake():
                            break
                        if row["kind"] == "subscribed":
                            if reconnect:
                                row = dict(row, kind="reconnect")
                            capture.append(row)
                            with self.lock:
                                self.live.update(auth="ok", subscribed=True, paused_reason="",
                                                 last_tick_at=None, last_delay_ms=None)
                                self._connection(True, "키움 모의 구독 확인 · 체결 시세 수신 대기")
                        elif row["kind"] == "tick" and self.connected:
                            capture.append(row)
                            delay = datetime.fromisoformat(row["collected"]) - datetime.fromisoformat(row["occurred"])
                            with self.lock:
                                self.live.update(last_tick_at=row["collected"],
                                                 last_delay_ms=round(delay.total_seconds() * 1000))
                                self.message = "키움 모의 체결 시세 수신 중"
                        else:
                            raise adapter.KiwoomError("response")
        finally:
            halt.set()
            timer.join()
            if failures:
                raise failures[0]
        if not self.cancel.is_set():
            raise adapter.KiwoomError("network")

    def _disconnect(self, capture, stamp):
        with self.lock:
            self.live.update(subscribed=False, paused_reason="시세 연결 공백 · 재구독 대기")
            self._connection(False, "시세 연결 단절 · 재연결 대기")
        capture.append(dict(kind="disconnect", collected=stamp))

    def _stream(self, client, plan, capture):
        attempts = 0
        while not self.cancel.is_set():
            before = capture.last_tick
            try:
                self._listen(client, plan, capture, reconnect=capture.writer.seq > 0)
            except adapter.KiwoomError as exc:
                if self.cancel.is_set():
                    return
                if self.connected:
                    self._disconnect(capture, now())
                if capture.last_tick is not before:
                    attempts = 0
                if exc.code not in ("network", "timeout", "renew") or attempts >= len(RETRY_DELAYS):
                    raise
                with self.lock:
                    if exc.code == "renew":
                        self.live["auth"] = "pending"
                    self.message = "시세 연결 단절 · 재연결 대기"
                if self.cancel.wait(RETRY_DELAYS[attempts]):
                    return
                attempts += 1

    def _collect(self, body, plan):
        source = body.get("scenario", body["action"])
        capture = Capture(self.archive, source, plan, body["wait_ms"], self._publish)
        self.capture = capture
        if source in ("normal", "gap"):
            for event in tape.demo(plan, source, momentum=self.observer is not None):
                capture.accept(event)
            capture.save(True)
            return "로컬 시세를 기록했습니다. 재생 검증으로 결과를 대조하세요."
        if self.client is None:
            self.client = self.factory(*self.vault.read())
        client = self.client
        client.authenticate()
        with self.lock:
            self.live["auth"] = "ok"
        if self.cancel.is_set():
            return "시세 수집을 중지했습니다."
        done = False
        try:
            if source == "history":
                for symbol in plan["active"]:
                    if self.cancel.is_set():
                        break
                    self._connection(True, f"{symbol} · 과거 5분봉 조회 중")
                    rows = client.bars(symbol)
                    if not rows:
                        raise adapter.KiwoomError("response")
                    for row in rows:
                        capture.append(row)
                done = not self.cancel.is_set()
                return ("과거 조회를 완료했습니다. 보충한 봉은 당시 판단에서 제외합니다."
                        if done else "과거 조회를 중지했습니다.")
            self._stream(client, plan, capture)
            done = not self.changed
            return "시세 구독을 중지했습니다."
        finally:
            if capture.writer.seq and not capture.failed:
                capture.append(dict(kind="stop", collected=now()))
                capture.save(done)

    def _worker(self, body, plan):
        message, error = "", ""
        try:
            if body["action"] in ("register", "paste"):
                if body["action"] == "paste":
                    self.vault.paste(self.cancel, self.account)
                else:
                    self.vault.register(self.cancel)
                self.client = None
                message = "Windows에 모의 키를 저장했습니다. 시세 조회를 시작하면 인증합니다."
            elif body["action"] == "verify":
                checked = self.archive.read(body["run_id"], verify=True)
                self._publish(checked)
                message = ("재생 결과가 저장된 봉·구독 대상과 일치합니다." if checked["complete"]
                           else "중단 전 저장된 구간만 대조했습니다.")
            else:
                message = self._collect(body, plan)
        except (KeyErrorLocal, adapter.KiwoomError) as exc:
            self.client = None
            error = str(exc)
            if isinstance(exc, adapter.KiwoomError) and exc.code in ("auth", "expiry", "token", "token_type"):
                with self.lock:
                    self.live["auth"] = "failed"
        except (sqlite3.Error, OSError):
            error = "시세 기록 저장소와 사용 권한을 확인하세요."
        except Exception:
            # No raw filesystem errors, inputs or provider error bodies in HTTP or logs.
            error = BAD
        finally:
            with self.lock:
                if self.changed:
                    error = "필수 감시 종목이 변경되어 수집을 중지했습니다. 구독 목록을 확인하세요."
                if body["action"] in ("register", "paste") or error:
                    self.registered = None
                if body["action"] in ("history", "stream"):
                    self.live.update(subscribed=False, paused_reason=error or "")
                    if self.live["auth"] == "pending":
                        self.live["auth"] = "unknown"
                self.connected = False
                self.message, self.error = message, error
                self.capture = None
                if self.observer and body["action"] in ("stream", "demo"):
                    self.observer.finish(error, self.report)
                self.active = "idle"
                self.revision += 1
                if self.closed:
                    self.client = None
                    self.archive.close()
