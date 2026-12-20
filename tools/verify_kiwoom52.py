"""Explicit one-shot mock-only connectivity check. No key registration, files or orders."""
from argparse import ArgumentParser
from contextlib import closing
from pathlib import Path
import re
import sys
from threading import Event, Timer

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.argos_keys import read_pair
from app.argos_modules import load

adapter = load("data.kiwoom")
tapes = load("data.quote_tape")


def downloads(folder):
    # Refuse ambiguous selections. Never print candidate names, identifiers or file content.
    def one(role):
        matches = [p for p in folder.glob("*.txt") if re.fullmatch(
            r"[0-9-]{5,24}_" + role + r"(?: ?\(\d+\))?\.txt", p.name, re.I)]
        if len(matches) != 1:
            raise ValueError
        return matches[0]
    return read_pair(one("appkey"), one("(?:secretkey|appsecret)"))


def probe(pair):
    client = adapter.KiwoomMock(*pair)
    client.authenticate()
    print("PASS mock OAuth", flush=True)
    plan = tapes.plan(symbols=["005930", "000660"], capacity=2)
    tests = 0
    try:
        rows = []
        for code in plan["active"]:
            bars = client.bars(code)
            if not bars:
                raise adapter.KiwoomError("response")
            rows.extend(bars)
        replayed = tapes.replay(plan, tapes.normalize(plan, rows))
        if not replayed["bars"] or any(b["eligible"] for b in replayed["bars"]):
            raise ValueError
        print("PASS ka10080 closed bars", len(replayed["bars"]), "eligible=0", flush=True)
        tests += 1
    except adapter.KiwoomError as exc:
        print("FAIL ka10080", exc.code, flush=True)
    stop = Event()
    timer = Timer(18, stop.set)
    timer.start()
    try:
        subscribed, count = False, 0
        with closing(client.stream(plan["active"], stop)) as stream:
            for row in stream:
                if row["kind"] == "subscribed":
                    subscribed = True
                    print("PASS mock KRX 0B registration", flush=True)
                    timer.cancel()
                    timer = Timer(4, stop.set)
                    timer.start()
                else:
                    count += 1
                    if count >= 5:
                        break
        print("trades observed", count, flush=True)
        tests += int(subscribed)
    except adapter.KiwoomError as exc:
        print("FAIL mock KRX 0B", exc.code, flush=True)
    finally:
        timer.cancel()
    return 0 if tests == 2 else 1


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--mock-from-downloads", action="store_true", required=True,
                        help="Use one confirmed mock key pair from Downloads for this run only.")
    parser.parse_args()
    try:
        result = probe(downloads(Path.home() / "Downloads"))
    except adapter.KiwoomError as exc:
        print("FAIL mock OAuth", exc.code, exc.provider_code)
        result = 1
    except Exception:
        print("FAIL local validation; check for exactly one matching mock pair")
        result = 1
    raise SystemExit(result)
