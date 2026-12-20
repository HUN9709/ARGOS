"""Windows release smoke test. Run python -B tools/verify_windows.py after building Argos.exe.

Requires an interactive Windows desktop for the tray icon. Two real 122-second
quiet periods verify execution without a browser. Neither process opens a live
account or the user's default paper database.
"""
import argparse
from contextlib import closing, contextmanager
import ctypes as C
from ctypes import wintypes as W
import hashlib
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
import time


EXE = Path(__file__).resolve().parents[1] / "Argos.exe"
QUIET_SECONDS = 122
WM_COMMAND = 0x0111
CMD_PAUSE, CMD_EXIT = 1002, 1003
HOST = "127.0.0.1"


def check(condition, reason):
    if not condition:
        raise AssertionError(reason)


def test_window(exe, window_class, title=None):
    """Only the window owned by this unique copy, including PyInstaller's child."""
    user = C.WinDLL("user32", use_last_error=True)
    kernel = C.WinDLL("kernel32", use_last_error=True)
    find = user.FindWindowExW
    find.argtypes = W.HWND, W.HWND, W.LPCWSTR, W.LPCWSTR
    find.restype = W.HWND
    user.GetWindowThreadProcessId.argtypes = W.HWND, C.POINTER(W.DWORD)
    kernel.OpenProcess.argtypes = W.DWORD, W.BOOL, W.DWORD
    kernel.OpenProcess.restype = W.HANDLE
    kernel.QueryFullProcessImageNameW.argtypes = W.HANDLE, W.DWORD, W.LPWSTR, C.POINTER(W.DWORD)
    kernel.CloseHandle.argtypes = (W.HANDLE,)
    hwnd = None
    # Named or disposable account windows include a profile label. Match the exact test binary below.
    while hwnd := find(None, hwnd, window_class, title):
        pid = W.DWORD()
        if not user.GetWindowThreadProcessId(hwnd, C.byref(pid)):
            continue
        handle = kernel.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
        if handle:
            try:
                buf = C.create_unicode_buffer(32768)
                size = W.DWORD(len(buf))
                if kernel.QueryFullProcessImageNameW(handle, 0, buf, C.byref(size)):
                    if Path(buf.value).resolve() == exe.resolve():
                        return hwnd
            finally:
                kernel.CloseHandle(handle)
    return None


def tray_window(exe):
    return test_window(exe, "ARGOS.Paper.Tray")


def tray_command(exe, command):
    hwnd = tray_window(exe)
    check(hwnd and command in (CMD_PAUSE, CMD_EXIT), "No matching test tray window")
    post = C.WinDLL("user32", use_last_error=True).PostMessageW
    post.argtypes = W.HWND, W.UINT, W.WPARAM, W.LPARAM
    if not post(hwnd, WM_COMMAND, command, 0):
        raise C.WinError(C.get_last_error())


class Client:
    def __init__(self, port):
        self.port = port
        self.token = ""

    def fetch(self, path, body=None, expected=200):
        headers = {"X-Argos-Session": self.token,
                   "Origin": f"http://{HOST}:{self.port}", "Content-Type": "application/json"}
        with closing(HTTPConnection(HOST, self.port, timeout=3)) as conn:
            conn.request("GET" if body is None else "POST", path, body, headers)
            response = conn.getresponse()
            data = response.read()
            check(response.status == expected, f"{path}: expected {expected}, got {response.status}")
            return data if path == "/" else json.loads(data)

    def connect(self, proc, db):
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            check(proc.poll() is None, f"Argos.exe exited during startup ({proc.returncode})")
            if db.is_file():
                try:
                    page = self.fetch("/")
                except OSError:
                    pass
                else:
                    match = re.search(rb'name="argos-session" content="([A-Za-z0-9_-]{32,})"', page)
                    check(match, "No session token in launcher page")
                    self.fetch("/state", expected=403)
                    self.token = match[1].decode("ascii")
                    return self.fetch("/state")
            time.sleep(0.15)
        raise TimeoutError("Argos.exe did not initialise its isolated database and HTTP server")

    def command(self, state, action, expected=200, **fields):
        body = json.dumps(dict(action=action, revision=state["revision"], **fields))
        return self.fetch("/command", body, expected)["state"]

    def gateway(self, state, action, expected=200, **fields):
        body = json.dumps(dict(action=action, revision=state["revision"], **fields))
        return self.fetch("/gateway", body, expected)


@contextmanager
def launch(directory, binary, tray):
    directory.mkdir()
    exe = directory / "Argos.exe"
    db = directory / "paper.sqlite3"
    exe.write_bytes(binary)
    with socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind((HOST, 0))
        port = sock.getsockname()[1]
    api = Client(port)
    args = [exe, "--tray" if tray else "--headless", "--db", db, "--port", str(port)]
    env = dict(os.environ, LOCALAPPDATA=str(directory), TEMP=str(directory), TMP=str(directory))
    proc = subprocess.Popen(args, cwd=directory, env=env, creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        state = api.connect(proc, db)
        check(state["tray"] is tray and bool(tray_window(exe)) is tray, "Wrong tray mode")
        check(state["mode"] == "off" and not state["live_enabled"], "Unexpected startup mode")
        check(state["storage"] == "disk" and state["count"] == 0, "Expected new paper account")
        yield proc, exe, db, api, state
    finally:
        if proc.poll() is None:
            try:
                if tray and tray_window(exe):
                    tray_command(exe, CMD_EXIT)
                elif api.token:
                    api.command(api.fetch("/state"), "exit")
            except (OSError, AssertionError):
                pass
            proc.wait(timeout=15)


def stored(db, actions):
    """Read the committed ledger before any HTTP request could trigger a tick."""
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        rows = conn.execute(
            "SELECT symbol, action, f.qty FROM fills f JOIN orders o USING(request_id) ORDER BY f.id"
        ).fetchall()
        check(rows == [("005930", side, 1) for side in actions], f"Unexpected fills: {rows}")


def verify(exe_path=EXE):
    check(os.name == "nt", "Windows is required")
    binary = exe_path.read_bytes()  # Pin both test processes to the same build.
    print("Argos.exe SHA256", hashlib.sha256(binary).hexdigest(), flush=True)
    with TemporaryDirectory(prefix="argos-release-") as tmp:
        root = Path(tmp).resolve()
        with (
            launch(root / "tray", binary, True) as (proc, exe, db, api, state),
            launch(root / "headless", binary, False) as (idle, *unused),
        ):
            idle_start = time.monotonic()
            print("PASS isolated tray + headless startup, authentication required", flush=True)
            state = api.command(state, "paper")
            check(state["paper_enabled"], "Failed to enable paper")
            bench = api.gateway(api.fetch("/gateway"), "enable")
            test_order = dict(symbol="005930", side="BUY", qty=3, price=90000, scenario="normal")
            bench = api.gateway(bench, "submit", **test_order)
            bench = api.gateway(bench, "advance", seconds=1)
            request_id = bench["orders"][0]["request_id"]
            order = dict(symbol="005930", qty=1, delay=30)
            actions = []
            for action in ("buy", "sell"):
                state = api.command(state, action, **order)
                check(state["pending"] and state["pending"]["action"] == action,
                      "Order was not scheduled")
                check(state["count"] == len(actions), "Scheduled order executed immediately")
                print(f"Waiting {QUIET_SECONDS}s without UI requests after {action}", flush=True)
                until = time.monotonic() + QUIET_SECONDS
                if action == "buy":
                    check(idle.wait(timeout=140) == 0, "Headless exit failed")
                    elapsed = time.monotonic() - idle_start
                    check(119 <= elapsed <= 140, f"Headless idle exit at {elapsed:.1f}s")
                    print(f"PASS headless timeout at {elapsed:.1f}s", flush=True)
                time.sleep(max(0, until - time.monotonic()))
                check(proc.poll() is None and tray_window(exe), "Tray app unexpectedly exited")
                actions.append(action)
                stored(db, actions)
                state = api.fetch("/state")
                check(state["paper_enabled"] and not state["pending"], "Lost paper mode or pending")
                check(state["count"] == len(actions), "Unexpected receipt count")
                check(api.fetch("/gateway")["can_send"], "Lost mock gateway heartbeat without a UI")
                print(f"PASS {action} committed before HTTP poll, paper still on", flush=True)

            state = api.command(state, "buy", **order)
            tray_command(exe, CMD_PAUSE)
            deadline = time.monotonic() + 5
            while state["paper_enabled"] and time.monotonic() < deadline:
                time.sleep(.1)
                state = api.fetch("/state")
            check(state["mode"] == "off" and not state["pending"], "Tray pause did not cancel")
            bench = api.fetch("/gateway")
            check(not bench["enabled"], "Tray pause did not stop the gateway")
            api.gateway(bench, "submit", expected=409, **test_order)
            bench = api.gateway(bench, "fill", request_id=request_id, qty=1)
            bench = api.gateway(bench, "duplicate")
            check(bench["counts"]["sent"] == bench["counts"]["fills"] == 1
                  and bench["reserved"] == 180180 and bench["cash"] == 9909910,
                  "Late gateway fill after tray pause was not reconciled exactly once")
            print("PASS tray gateway pause, late fill once, duplicate ignored", flush=True)
            state = api.command(state, "buy", expected=409, **order)
            state = api.command(state, "live", expected=409)
            check(not state["live_enabled"], "Live trading unexpectedly enabled")
            state = api.command(state, "paper")
            api.command(state, "buy", **order)
            tray_command(exe, CMD_EXIT)
            check(proc.wait(timeout=15) == 0 and not tray_window(exe), "Tray exit failed")
            stored(db, actions)
            print("PASS pause, disabled orders, live rejection, tray exit and pending cancellation")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("exe", type=Path, nargs="?", default=EXE, help="Argos.exe release to verify")
    verify(parser.parse_args().exe)
