"""Opt-in Windows tray check on the existing local profile, with no brokerage orders.

Run the read-only verify_phase532_ui.py probe separately before and after
the quiet period. This launcher alone does not attest what the browser showed.
"""
import argparse
from contextlib import contextmanager
import ctypes as C
from ctypes import wintypes as W
import json
import socket
import subprocess
import sys
from pathlib import Path
from time import monotonic, sleep
import traceback

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.verify_windows import Client, EXE, HOST, CMD_EXIT, check, tray_command, tray_window
from tools.run_intraday import DEFAULT_PORT, LIMIT, SYMBOL, WAIT_MS, _enough, _now, _window, default_database
from tools.verify_intraday import verify


def log(**values):
    print(_now().strftime("%H:%M:%S"), json.dumps(values, ensure_ascii=False), flush=True)


def rss(hwnd):
    class Counters(C.Structure):
        _fields_ = [("cb", W.DWORD), ("faults", W.DWORD), ("peak", C.c_size_t),
                    ("working_set", C.c_size_t), ("other", C.c_size_t * 6)]
    pid = W.DWORD()
    C.windll.user32.GetWindowThreadProcessId(W.HWND(hwnd), C.byref(pid))
    kernel = C.WinDLL("kernel32")
    kernel.OpenProcess.restype = W.HANDLE
    handle = kernel.OpenProcess(0x410, False, pid.value)
    check(handle, "process")
    try:
        data = Counters()
        data.cb = C.sizeof(data)
        check(C.windll.psapi.GetProcessMemoryInfo(W.HANDLE(handle), C.byref(data), data.cb), "memory")
        return round(data.working_set / 1048576, 2)
    finally:
        kernel.CloseHandle(W.HANDLE(handle))


def post(api, path, state, action, **fields):
    check((path, action) in {("/feed", "stream"), ("/feed", "stop"), ("/observation", "stop"),
                             ("/observation", "verify"), ("/studio", "train"), ("/studio", "stop")},
          "unexpected command")
    if action == "stream":
        check(fields == dict(symbols=[SYMBOL], risk=[], capacity=1, wait_ms=WAIT_MS), "scope")
    if action == "train":
        check(fields.get("source") == "synthetic" and fields.get("run_ids") == [], "training data")
    data = json.dumps(dict(revision=state["revision"], action=action, **fields))
    return api.fetch(path, data, expected=202)


def idle(api, path, limit=35):
    end = monotonic() + limit
    while monotonic() < end:
        status = api.fetch(path)
        if not status["busy"]:
            return status
        sleep(.1)
    raise TimeoutError(path)


def locked(api):
    state = api.fetch("/state")
    check(state["tray"] and state["mode"] == "off" and not state["live_enabled"], "mode")
    check(not api.fetch("/gateway")["enabled"], "gateway")
    return state["count"]


def preflight(feed, obs):
    check(feed["environment"] == "kiwoom-mock" and feed["registered"] and
          set(feed["required"]) <= {SYMBOL} and not feed["busy"] and not feed["connected"] and
          not feed["live"]["order_enabled"] and not obs["order_enabled"] and not obs["busy"], "feed")


@contextmanager
def app():
    check(default_database().is_file() and not tray_window(EXE), "profile")
    with socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind((HOST, DEFAULT_PORT))
    proc = subprocess.Popen([EXE, "--tray", "--no-auto-backup"], cwd=EXE.parent,
                            creationflags=subprocess.CREATE_NO_WINDOW)
    api = Client(DEFAULT_PORT)
    hwnd = None
    try:
        try:
            api.connect(proc, default_database())
        finally:
            if proc.poll() is None:
                hwnd = tray_window(EXE)
        check(hwnd and proc.poll() is None, "tray")
        count = locked(api)
        feed, obs = api.fetch("/feed"), api.fetch("/observation")
        preflight(feed, obs)
        log(tray=True, registered=True, locked=True, idle=True, rss_mib=rss(hwnd),
            feed_bytes=feed["storage"]["bytes"])
        yield api, hwnd, count
    finally:
        if hwnd and proc.poll() is None and hwnd == tray_window(EXE):
            tray_command(EXE, CMD_EXIT)
            check(proc.wait(timeout=40) == 0, "exit")


def exercise(api):
    studio = api.fetch("/studio")
    check(not studio["busy"] and not studio["order_enabled"], "studio")
    start, unchanged = monotonic(), False
    post(api, "/studio", studio, "train", source="synthetic", run_ids=[], epochs=50,
         fee_bps=2, tax_bps=18, slippage_bps=5)
    try:
        sleep(.4)
        before = monotonic()
        obs = api.fetch("/observation")
        status = api.fetch("/feed")
        elapsed = monotonic() - before
    finally:
        busy = api.fetch("/studio")
        if busy["busy"]:
            stop = monotonic()
            post(api, "/studio", busy, "stop")
            done = idle(api, "/studio")
            unchanged = done["selected"] == studio["selected"] and done["history"] == studio["history"]
            log(stop_ms=round((monotonic()-stop)*1000), studio_ms=round((stop-start)*1000),
                unchanged=unchanged)
    ok = busy["busy"] and obs["workers"]["research"] and obs["busy"] and status["live"]["subscribed"]
    log(concurrent=ok, monitor_ms=round(elapsed*1000), progress=busy["progress"])
    return ok and unchanged


def collect(api, hwnd):
    feed = api.fetch("/feed")
    prev = (feed["report"] or {}).get("run_id")
    start = monotonic()
    next_log, peak, unsaved, slowest = 0, 0, 0, 0
    rid, training, quiet_ticks = None, None, None
    quiet_start = None
    quiet_ok = False
    samples = 0
    rss_min = float("inf")
    ready = False
    ready_since = None
    post(api, "/feed", feed, "stream", symbols=[SYMBOL], risk=[], capacity=1, wait_ms=WAIT_MS)
    try:
        while monotonic() - start < LIMIT:
            t = monotonic()
            age = t - start
            check(hwnd == tray_window(EXE), "tray changed")
            mem = rss(hwnd)
            peak, rss_min = max(peak, mem), min(rss_min, mem)
            feed, obs = api.fetch("/feed"), api.fetch("/observation")
            slowest = max(slowest, round((monotonic()-t)*1000))
            samples += 1
            live, snap = feed["live"], feed["report"]
            check(not live["order_enabled"] and not obs["order_enabled"] and not obs["error"], "observer")
            check(feed["active"] == "stream" and not feed["error"], "stream")
            if not snap or snap["run_id"] == prev:
                sleep(.5)
                continue
            check(snap["plan"]["active"] == [SYMBOL], "scope")
            if not rid:
                rid = snap["run_id"]
                log(run_id=rid)
            check(snap["run_id"] == rid, "identity")
            ticks = snap["stats"]["ticks"]
            unsaved = max(unsaved, obs["unsaved"])
            ready = _enough(obs["report"], rid)
            if t >= next_log or ready and ready_since is None:
                log(seconds=int(age), subscribed=live["subscribed"], ticks=ticks, seq=snap["last_seq"],
                    cutoffs=len(snap["decisions"]), missed=snap["stats"]["missing"], unsaved=obs["unsaved"],
                    rss_mib=mem, feed_bytes=feed["storage"]["bytes"], last_delay=live["last_delay_ms"],
                    ready=ready)
                next_log = t + 60
            if training is None and ticks and live["subscribed"] and age >= 35:
                training = False
                try:
                    training = exercise(api)
                except Exception as exc:
                    failure(exc)
            if age >= 210 and quiet_start is None and live["subscribed"]:
                quiet_start, quiet_ticks = monotonic(), ticks
                log(quiet_start=True, ticks=ticks)
                sleep(min(125, max(0, LIMIT - age)))
                continue
            if quiet_ticks is not None:
                seconds = monotonic() - quiet_start
                quiet_ok = ticks > quiet_ticks and seconds >= 122 and live["subscribed"]
                log(quiet_s=round(seconds, 2), added=ticks-quiet_ticks, same_run=True, quiet_ok=quiet_ok)
                quiet_ticks = None
            # Leave enough time to inspect the final live decision in the UI.
            if ready and ready_since is None:
                ready_since = t
            if ready and quiet_start is not None and age >= 610 and t - ready_since >= 30:
                break
            sleep(min(4, max(0, LIMIT-(monotonic()-start))))
    finally:
        status = api.fetch("/observation")
        stop = monotonic()
        if status["active"] == "watch":
            post(api, "/observation", status, "stop")
        elif api.fetch("/feed")["active"] == "stream":
            post(api, "/feed", api.fetch("/feed"), "stop")
        feed, obs = idle(api, "/feed"), idle(api, "/observation")
        log(stop_ms=round((monotonic()-stop)*1000), samples=samples, max_poll_ms=slowest,
            min_rss_mib=rss_min, peak_rss_mib=peak, max_unsaved=unsaved, unsaved=obs["unsaved"],
            feed_bytes=feed["storage"]["bytes"], elapsed_s=round(monotonic()-start, 1))
    check(rid and not obs["error"] and not feed["error"] and not obs["unsaved"]
          and feed["report"]["complete"] and obs["report"]["complete"]
          and obs["report"]["run_id"] == rid == feed["report"]["run_id"]
          and obs["report"]["last_seq"] == feed["report"]["last_seq"], "seal")
    return rid, ready and quiet_ok and training


def confirmed(report):
    # A normal stop records the open bar in interruptions. Only gaps measure disconnects.
    return (report["phase53_passed"] and report["phase523_passed"] and report["restart_verified"]
            and report["no_send"] and not report["gaps"] and not report["stats"]["missing"]
            and not report["decision_differences"])


def run():
    check(_window(_now()), "market window")
    with app() as (api, hwnd, count):
        rid, passed = collect(api, hwnd)
        check(locked(api) == count, "receipts")
    with app() as (api, hwnd, after):
        obs = api.fetch("/observation")
        check(count == after and obs["report"]["run_id"] == rid, "restore")
        post(api, "/observation", obs, "verify", run_id=rid)
        result = idle(api, "/observation", 90)
        check(not result["error"] and result["report"]["verified"] and locked(api) == count, "replay")
    report = verify(default_database(), rid)
    log(**{k: report[k] for k in ("phase523_passed", "phase53_passed", "valid_before_stop",
                                   "restart_verified", "decision_differences", "external_requests", "no_send")})
    check(passed and confirmed(report), "criteria")


def failure(exc):
    log(error=type(exc).__name__, lines=[f"{Path(f.filename).name}:{f.lineno}"
                                        for f in traceback.extract_tb(exc.__traceback__)[-4:]])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kiwoom-mock", action="store_true", required=True)
    parser.parse_args()
    try:
        run()
    except Exception as exc:
        failure(exc)
        raise SystemExit(1) from None
