"""Explicit one-shot Kiwoom mock market feed check. No balance reads, orders or retry."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sys
from tempfile import mkdtemp
from threading import Event, Timer
from time import monotonic

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.argos_keys import CredentialStore
from app.argos_modules import load
from app.argos_scope import policy
from argos_app import default_database
from tools.verify_intraday import existing_profile


def _mock():
    scope, ledger = existing_profile(default_database())
    binding = policy.fingerprint("feed.v1", scope.context("feed").namespace("history"), ledger)
    return load("data.kiwoom").KiwoomMock(*CredentialStore(binding, False).read())


def verify(seconds):
    if type(seconds) is not int or not 1 <= seconds <= 60:
        raise ValueError
    feed = load("data.book_feed")
    adapter = load("data.kiwoom")
    if feed.remaining(adapter._now()) <= seconds + 1:
        print("STOP outside regular continuous session")
        return 1
    path = Path(mkdtemp(prefix="argos-book-check-")) / "market.jsonl"
    counts = dict(tick=0,book=0)
    complete, delayed, repeats, gaps, skew = 0, 0, 0, 0, 0
    cumulative = None
    phase = "credential"
    try:
        client = _mock()
        phase = "mock-auth"
        client.authenticate()
        print("PASS Kiwoom mock authentication", flush=True)
        if feed.remaining(adapter._now()) <= seconds:
            raise adapter.KiwoomError("closed")
        phase = "KRX-0B-0D"
        stop = Event()
        timer = Timer(seconds, stop.set)
        timer.daemon = True
        deadline = monotonic() + seconds
        timer.start()
        try:
            with path.open("x", encoding="ascii", newline="\n") as out, closing(
                    feed.stream(client, ["005930"], stop)) as source:
                for row in source:
                    if stop.is_set() or monotonic() >= deadline:
                        break
                    kind = row["kind"]
                    if kind not in counts or row["symbol"] != "005930":
                        raise ValueError
                    common = ("kind","symbol","ts","exchange_ts")
                    if kind == "tick":
                        keys = common + ("side","price","volume","cumulative")
                        if cumulative is not None:
                            repeats += int(row["cumulative"] <= cumulative)
                            gaps += int(row["cumulative"] > cumulative + row["volume"])
                        cumulative = row["cumulative"]
                    else:
                        keys = common + ("bids","asks")
                        complete += int(len(row["bids"]) == len(row["asks"]) == 10)
                    if row.keys() != set(keys):
                        raise ValueError
                    skew += int(row["ts"] < row["exchange_ts"])
                    delayed = max(delayed, row["ts"] - row["exchange_ts"])
                    counts[kind] += 1
                    out.write(json.dumps(row,allow_nan=False,separators=(",",":")) + "\n")
        finally:
            stop.set()
            timer.cancel()
        phase = "replay"
        with path.open(encoding="ascii") as saved:
            replayed = [json.loads(line)["kind"] for line in saved]
        if any(replayed.count(kind) != n for kind, n in counts.items()):
            raise ValueError
        print("005930", counts, "full_books", complete, "max_time_difference_ms", delayed,
              "nonincreasing_cumulative", repeats, "cumulative_gaps", gaps, "clock_skews", skew, "bytes", path.stat().st_size)
        print("JSONL", path)
        if counts["tick"] and complete:
            print("PASS one-shot 0B + 0D normalized replay, no account request or order")
            return 0
        print("INCOMPLETE missing trades or full depth")
        return 1
    except adapter.KiwoomError as exc:
        print("FAIL", phase, exc.code, exc.provider_code)
    except Exception:
        print("FAIL", phase)
    if path.exists():
        print("partial JSONL",path)
    return 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--confirm-005930", required=True, action="store_true")
    parser.add_argument("--seconds", type=int, default=60, choices=range(1,61), metavar="1..60")
    args = parser.parse_args()
    raise SystemExit(verify(args.seconds))
