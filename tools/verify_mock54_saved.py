"""Reopen a completed mock exercise. No network order capability in this tool."""
from argparse import ArgumentParser
from contextlib import closing
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools import verify_phase532_live as tray
from tools.verify_mock54_ui import run as ui
from tools.verify_intraday import existing_profile, Journal, verify
from app.argos_mock54 import Book, public, pack


def check(value, reason):
    if not value:
        raise ValueError(reason)


def reopen(require_match):
    db = tray.default_database()
    scope, ledger = existing_profile(db)
    book = Book(scope, ledger)
    before = book.read()
    check(before and before["orders"], "empty")
    # A later watch may have ended without submitting a new order.
    rid = before["orders"][-1].get("run_id") or before["run_id"]
    if require_match:
        check(before["status"] == "matched" and not before["reserved"], "balance")
    with tray.app() as (api, hwnd, count):
        check(api.fetch("/mock54") == public(before), "projection")
        check("mock54" not in api.fetch("/scope"), "reactivated")
        api.fetch("/mock54", "{}", expected=403)
        check(api.fetch("/feed")["active"] == "idle", "feed")
        obs = api.fetch("/observation")
        check(not obs["busy"] and not obs["order_enabled"], "busy")
        tray.post(api, "/observation", obs, "verify", run_id=rid)
        done = tray.idle(api, "/observation", 90)
        check(not done["error"] and done["report"]["verified"] and
              done["report"]["run_id"] == rid, "review")
        ui("matched" if require_match else "review")
        check(tray.locked(api) == count and public(before) == api.fetch("/mock54"), "change")
    check(pack(before) == pack(book.read()), "mutation")
    report = verify(db, rid)
    check(tray.confirmed(report), "replay")
    with closing(Journal(scope, ledger, readonly=True)) as records:
        saved = records.read(rid)["report"]
        row, = [r for r in saved["evaluation"]["rows"] if r["decision_id"] == before["decision_id"]]
    check(row["cutoff_seq"] == before["cutoff"] and row["action"] == "buy" and
          row["valid"] and row["approved"] >= 2, "decision")
    for item in before["orders"]:
        if item["decision_id"] == row["decision_id"]:
            continue
        check(before.get("resting_only") and item == before["orders"][0] and
              item["status"] == "rejected" and item["run_id"] != rid, "binding")
        check(tray.confirmed(verify(db, item["run_id"])), "first replay")
        with closing(Journal(scope, ledger, readonly=True)) as records:
            first = records.read(item["run_id"])["report"]
            prior, = [r for r in first["evaluation"]["rows"] if r["decision_id"] == item["decision_id"]]
        check(prior["action"] == "buy" and prior["valid"] and prior["completed_at"] < row["occurred"],
              "first binding")
    check(len(set(o["request_id"] for o in before["orders"])) == len(before["orders"]), "requests")
    tray.log(replay=True, locked=True, fresh=True, mutations_at_restart=0,
             scheduled=report["scheduled"], valid=report["valid"], ticks=report["stats"]["ticks"],
             signal_at=row["occurred"], completed=row["completed_at"], cutoff=row["cutoff_seq"],
             qty_before_limit=row["approved"], external_actions=len(before["orders"]),
             operations=[(o["operation"], o["status"], o["sent_at"], o["price"], o.get("execution"))
                         for o in before["orders"]])


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--exe", type=Path, required=True)
    parser.add_argument("--review", action="store_true")
    args = parser.parse_args()
    tray.EXE = args.exe.resolve()
    try:
        reopen(not args.review)
    except Exception as exc:
        tray.failure(exc)
        raise SystemExit(1) from None
