"""Reopen four disposable Windows tray profiles and reconcile local mock orders.

No browser, real profile, keys, account API or outside server. Only the test
binary in the new temporary directory receives a tray or local HTTP command.
"""
from argparse import ArgumentParser
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import socket
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic, sleep

from verify_windows import Client, CMD_EXIT, CMD_PAUSE, EXE, HOST, check, tray_command, tray_window


@contextmanager
def start(binary, db):
    folder = binary.parent
    check(not tray_window(binary), "test instance still open")
    with socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind((HOST, 0))
        port = sock.getsockname()[1]
    env = dict(os.environ, LOCALAPPDATA=str(folder), TEMP=str(folder), TMP=str(folder))
    args = [binary, "--db", db, "--port", str(port), "--tray", "--no-auto-backup"]
    proc = subprocess.Popen(args, env=env, cwd=folder, creationflags=subprocess.CREATE_NO_WINDOW)
    api = Client(port)
    try:
        state = api.connect(proc, db)
        check(tray_window(binary) and state["tray"] and state["mode"] == "off", "tray or mode")
        check(not state["live_enabled"] and state["count"] == 0, "unexpected paper activity")
        gateway = api.fetch("/gateway")
        check(gateway["environment"] == "local-mock" and not gateway["enabled"], "unexpected gateway")
        yield api, gateway
        check(not api.fetch("/state")["count"], "changed paper ledger")
    finally:
        if proc.poll() is None and tray_window(binary):
            tray_command(binary, CMD_EXIT)
        check(proc.wait(timeout=20) == 0 and not tray_window(binary), "test shutdown")


def verify(binary, scenario, expected, reserved, fills):
    db = binary.parent / (scenario + ".sqlite3")
    original = dict(symbol="005930", qty=4, side="BUY", price=90_000, scenario=scenario)
    with start(binary, db) as (api, state):
        state = api.gateway(state, "enable")
        sent = api.gateway(state, "submit", **original)
        rid = sent["orders"][0]["request_id"]
        state = api.gateway(sent, "advance", seconds=1)
        if scenario == "normal":
            check(state["orders"][0]["status"] == "OPEN", "no original acknowledgement")
            tray_command(binary, CMD_PAUSE)
            deadline = monotonic() + 5
            while state["enabled"] and monotonic() < deadline:
                sleep(.05)
                state = api.fetch("/gateway")
            check(not state["enabled"], "tray stop failed")
            state = api.gateway(state, "fill", request_id=rid, qty=1)
            state = api.gateway(state, "duplicate")
            check(state["counts"]["fills"] == 1 and state["reserved"] == reserved, "late fill")
        else:
            check(state["orders"][0]["status"] == "UNKNOWN", "unknown response")
            state = api.gateway(state, "fault", code="incomplete")
            state = api.gateway(state, "reconcile")
            state = api.gateway(state, "advance", seconds=1)
            check(state["needs_reconcile"] and state["reserved"] == 360_360, "premature release")
            state = api.gateway(state, "reconnect")
        api.gateway(state, "submit", expected=409, **original)
        before = api.fetch("/gateway")
        check(before["counts"]["sent"] == 1, "submit during lock")

    with start(binary, db) as (api, state):
        check(state["needs_reconcile"] and state["reserved"] == before["reserved"], "recovery lock")
        api.gateway(state, "submit", expected=409, **original)
        if scenario == "normal":
            state = api.gateway(state, "duplicate")
        for _ in range(2):
            state = api.gateway(state, "reconcile")
            state = api.gateway(state, "advance", seconds=1)
            check(not state["needs_reconcile"] and not state["enabled"], "reconciliation")
            check(len(state["orders"]) == 1 and state["orders"][0]["request_id"] == rid, "order")
            check(state["orders"][0]["status"] == expected, "outcome")
            check(state["counts"]["sent"] == 1 and state["counts"]["fills"] == fills, "repeated order")
            check(state["cash"] == 10_000_000 - fills * 90_090 and state["fees"] == 90 * fills, "cash")
            check(state["reserved"] == reserved and state["available"] == state["cash"] - reserved, "hold")
            check(state["positions"].get("005930", 0) == fills, "position")
        print("PASS", scenario, expected, "cash", state["cash"], "reserved", reserved, "resend 0", flush=True)


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--exe", type=Path, default=EXE)
    data = parser.parse_args().exe.read_bytes()
    print("Argos.exe SHA256", hashlib.sha256(data).hexdigest(), flush=True)
    with TemporaryDirectory(prefix="argos-455-release-") as temp:
        path = Path(temp).resolve() / "Argos.exe"
        path.write_bytes(data)
        verify(path, "normal", "PARTIAL", 270_270, 1)
        verify(path, "lost_absent", "REJECTED", 0, 0)
        verify(path, "lost_open", "OPEN", 360_360, 0)
        verify(path, "lost_partial", "PARTIAL", 270_270, 1)
