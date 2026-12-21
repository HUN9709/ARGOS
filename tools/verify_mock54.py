"""Monitor one explicitly requested acceptance session without showing account IDs or credentials."""
import argparse
from pathlib import Path
import subprocess
import sys
import time
import json

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.argos_mock54 import (APPROVAL, Book, credential_tag, inspect_replacement,
                              load, now, window, END, safe_error)
from app.argos_feed import CredentialStore, policy
from tools.verify_intraday import existing_profile
from tools.run_intraday import default_database, _exclusive
from tools.verify_windows import tray_window, CMD_PAUSE, tray_command


def out(**values):
    print(now().strftime("%H:%M:%S"), json.dumps(values, ensure_ascii=False), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--exe", type=Path)
    parser.add_argument("--mode", choices=("inspect", "status", "reconcile", "watch", "switch"), required=True)
    parser.add_argument("--approval")
    args = parser.parse_args()
    scope, ledger = existing_profile(default_database())
    book = Book(scope, ledger)
    before = book.read()
    if args.mode == "status":
        return show(before)
    if args.mode == "switch":
        if args.approval or args.exe or not window(now()):
            parser.error("Only a new read-only account inspection is permitted")
        # Use stdin so neither the account nor its suffix appears in process arguments.
        suffix = input("Expected last four digits of the eight-digit mock account: ").strip()
        with _exclusive():
            binding = policy.fingerprint("feed.v1", scope.context("feed").namespace("history"), ledger)
            pair = CredentialStore(binding, False).read()
            wire = load("trading.kiwoom_mock54").KiwoomMock54(*pair)
            result = inspect_replacement(book, wire, suffix, credential_tag(pair))
        out(transition=True, verified=True, previous_preserved=result["transition"],
            empty_history=True, empty_pending=True, capacity_ok=True)
        return show(result)
    if args.mode == "watch":
        if not args.exe or args.approval != APPROVAL or not window(now()) or not before or (
                not before.get("transition") or not before.get("session") or
                not before.get("inspection") or before["orders"] or before.get("fault")):
            parser.error("Check the accepted scope and inspect this mock profile first")
    if args.mode != "reconcile" and before and before["orders"]:
        parser.error("Previous orders exist. Only reconcile is allowed")
    with _exclusive():
        pass
    command = [args.exe.resolve()] if args.exe else [sys.executable, "-B", ROOT/"argos_app.py"]
    command.extend(["--tray", "--no-auto-backup", "--mock54",
                    args.approval if args.mode == "watch" else args.mode])
    out(mode=args.mode, scope="kiwoom-mock", symbol="005930")
    proc = subprocess.Popen(command, cwd=ROOT, creationflags=subprocess.CREATE_NO_WINDOW)
    last = (before or {}).get("rev", 0)
    next_log = time.monotonic() + 60
    while proc.poll() is None:
        time.sleep(.5)
        current = book.read()
        if current and (current["rev"] != last or time.monotonic() >= next_log):
            show(current)
            last = current["rev"]
            next_log = time.monotonic() + 60
        if args.mode == "watch" and now() >= END and tray_window(args.exe.resolve()):
            tray_command(args.exe.resolve(), CMD_PAUSE)
    final = book.read()
    if proc.returncode or not final or final["rev"] <= (before or {}).get("rev", 0):
        out(error="no-new-record", rc=proc.returncode)
        return 1
    return show(final)


def show(row):
    if not row:
        out(status="empty")
        return 1
    out(status=row["status"], reason=row.get("fault"), revision=row["rev"],
        operations=[(o["operation"], o["status"], o["price"], o.get("execution")) for o in row["orders"]],
        rejection_tags=[o.get("reason_code") for o in row["orders"] if o["status"] == "rejected"],
        confirmed=row.get("filled"), fees=row.get("fees"), reserved=row.get("reserved"),
        inspection=bool(row.get("inspection")), started=row["started"], last_ok=row.get("last_ok"))
    return 0 if row["status"] == "matched" or row.get("inspection") else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        out(error=safe_error(exc))
        raise SystemExit(1) from None
