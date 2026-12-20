"""Offline durability tests for a full synthetic day and a silent connection."""
from contextlib import closing
from datetime import datetime, timedelta
import gc
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.argos_engine import Session
from app.argos_feed import Capture, Feed
from app.argos_feed_archive import Archive, tape
from app.argos_scope import open_scope


BASE = datetime.fromisoformat("2026-12-18T09:00:00+09:00")
CODE = "005930"
ACCOUNT = dict(positions={}, open_orders=[])


def at(ms):
    return (BASE + timedelta(milliseconds=ms)).isoformat()


def trade(n):
    t = 200 * (n - 1)
    return dict(kind="tick", symbol=CODE, occurred=at(t), collected=at(t+90),
                available=at(t+110), volume=1, cumulative=n, price=90000+n % 50)


def rows():
    yield dict(kind="subscribed", collected=at(-500))
    for n in range(1, 117002):
        tick = trade(n)
        yield tick
        if n == 99996:
            # 99998 duplicate, 99999 price correction, 100000 duplicate,
            # 100001 duplicate, 100002 second correction. All in an open bar.
            yield tick
            corrected = dict(tick, price=95000)
            yield corrected
            yield corrected
            yield corrected
            yield dict(corrected, price=96000)
    yield dict(kind="clock", collected=at(23402000))
    yield dict(kind="stop", collected=at(23403000))


def day(folder):
    start = time.perf_counter()
    path = folder / "test.sqlite3"
    plan = tape.plan(symbols=[CODE])
    snapshots = []

    def publish(report):
        if report["last_seq"] == 100000 or report["complete"]:
            snapshots.append(report)

    with closing(Archive(path, "synthetic")) as archive:
        capture = Capture(archive, "stream", plan, 2000, publish)
        for row in rows():
            capture.append(row)
        capture.save(True)
        boundary, end = snapshots
        assert boundary["segments"] == 1 and not boundary["complete"]
        assert end["segments"] == 2 and end["last_seq"] == 117009
        rid = end["run_id"]
        assert archive.conn.execute("SELECT first_seq,last_seq FROM segments WHERE id=? ORDER BY segment",
                                    (rid,)).fetchall() == [(1, 100000), (100001, 117009)]
        size = archive.storage()["bytes"]
        del capture
    gc.collect()
    recorded = time.perf_counter()
    with closing(Archive(path, "synthetic")) as archive:
        assert archive.read(rid, verify=True) == dict(end, verified=True)
    replayed = time.perf_counter()
    reference = tape.Projection(plan, 2000)
    writer = tape.Tape(plan)
    for row in rows():
        reference.accept(writer.append(row))
    for key, value in reference.snapshot().items():
        assert end["plan" if key == "subscriptions" else key] == value, key
    assert end["stats"]["duplicates"] == 3 and end["stats"]["corrections"] == 2
    assert len(end["decisions"]) == 78 and all(d["eligible"] for d in end["decisions"])
    assert sum(x["volume"] for x in end["bars"]) == 117000 and max(x["high"] for x in end["bars"]) == 96000
    assert end["stats"]["suggested_wait_ms"] == 110
    print(f"PASS 117009 events / 2 segments / 78 decisions / 117000 shares / {size} bytes / "
          f"write {recorded-start:.3f}s / replay {replayed-recorded:.3f}s / continuous match", flush=True)


class Synthetic:
    enabled = True

    def __init__(self):
        self.ready = Event()

    def exists(self):
        return True

    def read(self):
        return ()

    def authenticate(self):
        pass

    def stream(self, symbols, stop):
        yield dict(kind="subscribed", collected=at(-500))
        if stop.wait(.5):
            return
        self.sent = time.perf_counter()
        yield trade(1)
        self.ready.set()
        stop.wait(75)


def offline(path):
    client = Synthetic()
    scope = open_scope(path)
    with closing(Session(scope.db)) as session:
        return Feed(scope, session.account["account_id"], vault=client, client_factory=lambda: client), client


def interrupted(path):
    if path.name != "silent.sqlite3" or not path.parent.name.startswith("argos-522-") or path.exists():
        raise ValueError("Only a new disposable test ledger is allowed")
    feed, client = offline(path)
    with patch("app.argos_feed.now", return_value=at(1000)):
        feed.command(ACCOUNT, dict(action="stream", revision=0, wait_ms=2000, capacity=1, risk=[], symbols=[CODE]))
        assert client.ready.wait(3)
        while time.perf_counter() - client.sent < 1:
            state = feed.state(ACCOUNT)
            if state["report"]["last_seq"] == 2:
                break
            time.sleep(.005)
        delay = time.perf_counter() - client.sent
        assert delay <= 1 and state["report"]["stats"]["ticks"] == 1
        time.sleep(60)
        live = feed.state(ACCOUNT)
        assert live["busy"] and live["connected"] and live["report"] == state["report"]
        assert live["live"]["last_delay_ms"] == 90 and not live["live"]["order_enabled"]
        print(f"PASS 0.5s tick / flush {delay:.3f}s / 60s silence / abrupt exit", flush=True)
        os._exit(23)  # Only this isolated test child exits without cleanup.


def silent(folder):
    path = folder / "silent.sqlite3"
    child = subprocess.run([sys.executable, "-B", __file__, "--child", str(path)], timeout=85)
    assert child.returncode == 23
    feed, client = offline(path)
    with closing(feed):
        state = feed.state(ACCOUNT)
        report = state["report"]
        assert report["last_seq"] == 2 and not report["complete"] and not report["decisions"]
        assert not state["connected"] and not state["busy"] and not state["live"]["order_enabled"]
        assert feed.client is None and not client.ready.is_set()
        assert feed.archive.read(report["run_id"], verify=True) == dict(report, verified=True)
    print("PASS restart / only seq 1..2 verified / no decisions, reconnect or orders", flush=True)


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Assertions must be enabled.")
    if len(sys.argv) == 3 and sys.argv[1] == "--child":
        interrupted(Path(sys.argv[2]))
    else:
        with TemporaryDirectory(prefix="argos-522-") as temp:
            if "--silence-only" not in sys.argv:
                day(Path(temp))
            if "--day-only" not in sys.argv:
                silent(Path(temp))
