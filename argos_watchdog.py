"""Separate launcher supervising one local app. Never opens its SQLite files or credentials."""
from collections import deque
from contextlib import suppress
from datetime import datetime, timedelta, timezone
import json
import multiprocessing as mp
import os
from pathlib import Path
import secrets
import shutil
import sys
import threading
import time


LEASE = 15
MIN_DISK = 512 * 1024**2
HIGH_RSS = 1024**3
KST = timezone(timedelta(hours=9))
NOTICES = {
    "start": "독립 감시 시작",
    "crash": "앱 비정상 종료 · 송신 중지",
    "stalled": "앱의 응답 기한 초과 · 기존 프로세스 종료 확인 대기",
    "restart": "앱 복구 1회 · 거래와 구독 꺼짐 · 미확인 주문을 대조하세요.",
    "limit": "자동 복구 한도 도달 · 수동 점검 필요",
    "disk": "저장 공간 512 MiB 미만",
    "memory": "앱 메모리 사용량 1 GiB 이상",
    "cpu": "앱 CPU 사용률이 한 코어의 90% 이상으로 지속됨",
    "normal": "감시 경고 해제",
    "failed": "자동 백업 실패 · 원본과 저장 공간 확인 필요",
    "full": "자동 백업 보관 한도 도달",
    "offline": "시세 수신 연결 끊김",
    "storage": "시세 수집 또는 관찰 오류",
    "exit": "앱 정상 종료",
    "lost": "독립 감시 응답 없음 · 거래 중지",
}


def _rss():
    if os.name == "nt":
        import ctypes as c
        class Counters(c.Structure):
            _fields_ = [("size", c.c_uint32), ("faults", c.c_uint32),
                        ("peak", c.c_size_t), ("rss", c.c_size_t), ("other", c.c_size_t * 6)]
        data = Counters()
        data.size = c.sizeof(data)
        if c.WinDLL("psapi").GetProcessMemoryInfo(c.c_void_p(-1), c.byref(data), data.size):
            return data.rss
    elif sys.platform.startswith("linux"):
        return int(Path("/proc/self/statm").read_text().split()[1]) * os.sysconf("SC_PAGE_SIZE")
    return None


class Resources:
    def __init__(self, folder):
        self.folder = folder
        self.previous = (time.monotonic(), time.process_time())
        self.last = {}

    def sample(self):
        now, cpu = time.monotonic(), time.process_time()
        elapsed = now - self.previous[0]
        if self.last and elapsed < 1:
            return self.last
        rate = round(100 * (cpu - self.previous[1]) / elapsed, 1) if elapsed >= .5 else None
        self.previous = now, cpu
        self.last = dict(cpu=rate, rss=None, free=None)
        with suppress(OSError, ValueError, AttributeError):
            self.last["rss"] = _rss()
        with suppress(OSError):
            if self.folder:
                self.last["free"] = shutil.disk_usage(self.folder).free
        return self.last


def _logpath(db, scope_id):
    if db == ":memory:":
        return None
    return Path(db).parent / ".argos-health" / (scope_id + ".json")


class Events:
    """Small local ring. Accept only known event codes, without exception text or identifiers."""
    def __init__(self, path, sound=False):
        self.path, self.sound = path, sound
        self.items = deque(maxlen=32)
        self.writable = path is not None
        if path:
            try:
                if path.parent.resolve() != path.parent or path.is_symlink():
                    raise ValueError
                if path.exists():
                    if path.stat().st_size > 8192 or path.stat().st_nlink != 1:
                        raise ValueError
                    self.items.extend((datetime.fromisoformat(stamp).isoformat(), code)
                                      for stamp, code in json.loads(path.read_text("utf8"))
                                      if code in NOTICES)
            except (OSError, TypeError, ValueError):
                self.writable = False

    def record(self, code):
        self.items.append((datetime.now(KST).isoformat(timespec="seconds"), code))
        if self.writable:
            tmp = self.path.with_suffix("." + secrets.token_hex(8) + ".tmp")
            try:
                self.path.parent.mkdir(exist_ok=True)
                if self.path.parent.resolve() != self.path.parent:
                    raise ValueError
                with tmp.open("x", encoding="utf8") as fp:
                    json.dump(list(self.items), fp)
                tmp.replace(self.path)
            except (OSError, ValueError):
                self.writable = False
        if self.sound and code not in ("start", "exit", "normal", "restart"):
            with suppress(ImportError, OSError, RuntimeError):
                import winsound
                winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)

    def state(self):
        return [dict(at=stamp, code=code, message=NOTICES[code]) for stamp, code in reversed(self.items)]


class Guard:
    """Child event and an independent deadline that cannot be cleared by the tray."""
    def __init__(self, channel, db, restart):
        self.channel = channel
        self.event = threading.Event()
        self.restart = restart
        self.resources = Resources(None if db == ":memory:" else Path(db).parent)
        self.ack = time.monotonic()
        self.last = 0
        self.events = []
        self.writable = self.lost = False
        self.ready = False

    def set(self):
        self.event.set()

    def clear(self):
        self.event.clear()

    def expired(self):
        if self.channel is not None:
            parent = mp.parent_process()
            self.lost |= (time.monotonic() - self.ack >= LEASE or
                          (parent is not None and not parent.is_alive()))
        return self.lost

    def is_set(self):
        return self.expired() or self.event.is_set()

    def pulse(self, issue=None):
        if self.channel is None:
            return True
        now = time.monotonic()
        if self.expired():
            return False
        try:
            if self.last and now - self.last < .5:
                return True
            self.last = now
            self.channel.send(("beat", now, self.resources.sample(), issue))
            # Only wait for one bounded acknowledgement. Never renew a lease after a stall.
            if not self.channel.poll(2):
                self.lost = True
                return False
            ack, self.events, self.writable = self.channel.recv()
            if ack != now or self.expired():
                self.lost = True
                return False
            self.ack, self.ready = now, True
            return True
        except (OSError, EOFError, ValueError):
            self.lost = True
            return False

    def state(self):
        return dict(enabled=self.channel is not None, healthy=self.ready and not self.expired(),
                    restarts=self.restart, events=self.events, recorded=self.writable,
                    age_ms=round(1000 * (time.monotonic()-self.ack)) if self.ready else None,
                    **self.resources.sample())


class Alerts:
    def __init__(self, events):
        self.events, self.alerts, self.busy_since = events, set(), None

    def update(self, sample, issue, now):
        current = set()
        if sample.get("free") is not None and sample["free"] < MIN_DISK:
            current.add("disk")
        if (sample.get("rss") or 0) >= HIGH_RSS:
            current.add("memory")
        if (sample.get("cpu") or 0) >= 90:
            if self.busy_since is None:
                self.busy_since = now
            elif now - self.busy_since >= 10:
                current.add("cpu")
        else:
            self.busy_since = None
        if issue in ("offline", "storage"):
            current.add(issue)
        for code in sorted(current - self.alerts):
            self.events.record(code)
        if self.alerts and not current:
            self.events.record("normal")
        self.alerts = current


def _watch(proc, conn, sound, existing, restart):
    events = existing
    alerts = None
    started = stalled = closing = False
    last = time.monotonic()
    while True:
        try:
            pending = conn.poll(.25)
        except (OSError, EOFError):
            break
        if pending:
            try:
                message = conn.recv()
            except (EOFError, OSError):
                break
            kind = message[0]
            if kind == "profile":
                if events is None:
                    events = Events(_logpath(*message[1:]), sound)
                alerts = Alerts(events)
            elif kind == "beat" and events is not None:
                if not started:
                    events.record("restart" if restart else "start")
                started = True
                if (time.monotonic()-message[1] >= LEASE or time.monotonic()-last >= LEASE) and not stalled:
                    events.record("stalled")
                    stalled = True
                last = time.monotonic()
                alerts.update(message[2], message[3], last)
                try:
                    conn.send((None if stalled else message[1], events.state(), events.writable))
                except (OSError, EOFError):
                    break
            elif kind == "closing":
                closing = True
            elif kind == "backup" and events and message[1] in ("failed", "full"):
                events.record(message[1])
            elif kind == "lost" and events:
                if not stalled:
                    events.record("lost")
                stalled = True
        elif not proc.is_alive():
            break
        if started and not closing and not stalled and time.monotonic()-last >= LEASE:
            events.record("stalled")
            stalled = True
    # Never launch a second writer over a stalled or shutting-down ledger.
    proc.join()
    failed = bool(proc.exitcode or stalled or not closing)
    if started and not closing and failed:
        if not stalled:
            events.record("crash")
        if restart:
            events.record("limit")
        return events, not restart
    if events and started:
        events.record("crash" if failed else "exit")
    return events, False


def launch(config, channel, restart):
    # A top-level importable target is also required for the packaged Windows process.
    from argos_app import serve
    with channel:
        try:
            serve(config, channel, restart)
        except Exception:
            # Let the parent see failure immediately even in a frozen windowed build.
            # Don't open a traceback dialog with process/profile details.
            raise SystemExit(1) from None


def supervise(entry, config):
    """A single bounded recovery after startup. Child is not daemonic: it runs isolated jobs."""
    context = mp.get_context("spawn")
    events = None
    for restart in (0, 1):
        reader, writer = context.Pipe()
        proc = context.Process(target=entry, args=(config, writer, restart), name="ARGOS-runtime")
        try:
            proc.start()
            writer.close()
            events, again = _watch(proc, reader, config["tray"], events, restart)
            if not again:
                return proc.exitcode
        finally:
            reader.close()
            writer.close()
            if proc.pid is not None:
                proc.join()
            proc.close()
        time.sleep(.5)
