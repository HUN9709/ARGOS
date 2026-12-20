"""Full compressed synthetic KRX day through Feed, Observation.watch and a fresh process."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import perf_counter, sleep
from unittest.mock import patch

if __package__:
    from .verify_phase522 import CODE, Synthetic, at, rows
else:
    from verify_phase522 import CODE, Synthetic, at, rows

from app.argos_engine import Session
from app.argos_feed import Feed
from app.argos_feed_archive import pack
from app.argos_observation import Observation
from app.argos_scope import open_scope


def _digest(value):
    return hashlib.sha256(pack(value)).hexdigest()


def _summary(samples):
    ordered = sorted(samples)
    return dict(samples=len(samples), p95_ms=ordered[(95 * len(samples) - 1) // 100], max_ms=max(samples))


def _profile_record(path):
    """Sample the recorder and its own workers when the optional psutil tool is present."""
    try:
        import psutil
    except ImportError:
        return dict(_record(path), peak_rss_bytes=None)
    process, stop, samples = psutil.Process(), Event(), []

    def sample():
        while not stop.is_set():
            total = process.memory_info().rss
            for child in process.children(recursive=True):
                try:
                    total += child.memory_info().rss
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
            samples.append(total)
            stop.wait(.05)

    sampler = Thread(target=sample, daemon=True)
    sampler.start()
    try:
        metrics = _record(path)
    finally:
        stop.set()
        sampler.join()
    return dict(metrics, peak_rss_bytes=max(samples), rss_samples=len(samples))


def _check_observation(report):
    assert not report["order_enabled"] and not report["observation_passed"]
    assert not report["assessment"]["live"] and not report["assessment"]["passed"]
    assert not report["external_requests"] and not report["evaluation"]["external_requests"]
    assert report["rehearsal"] is None
    assert report["assessment"]["pairs"] == 77
    e = report["evaluation"]
    assert (e["scheduled"], e["valid"], e["deferred"], e["approved"]) == (78, 77, 1, 0)
    assert all(r["action"] == "keep" for r in e["rows"][1:])


def _record(path):
    if path.name != "paper.sqlite3" or not path.parent.name.startswith("argos-53-day-") or path.exists():
        raise ValueError("Only a new temporary test ledger is permitted")
    scope = open_scope(path)
    client = Synthetic()
    stamp = [at(-500)]
    calls, elapsed, lag, batches = [], [], [], []
    peak = 0

    def stream(symbols, stop):
        nonlocal peak
        calls.append(symbols)
        for event in rows():
            if event["kind"] == "clock":
                # The real idle timer freezes the final bucket. Only Feed.stop ends the tape.
                stamp[0] = event["collected"]
                client.ready.set()
                stop.wait(150)
                return
            yield event
            stamp[0] = event.get("available", event["collected"])
            peak = max(peak, feed.unsaved)

    with closing(Session(scope.db)) as session:
        account = session.account
        original = session.ledger.statement()
        feed = Feed(scope, account["account_id"], vault=client, client_factory=lambda: client)
        observer = feed.observer = Observation(scope, account["account_id"], feed)
        save = observer.journal.save

        def measured_save(entry):
            save(entry)
            report = entry["report"]
            if not report["complete"]:
                batches.append(report["last_seq"])
                elapsed.append(report["elapsed_ms"])
                lag.append(report["lag_ms"])

        with closing(observer), closing(feed), patch.object(client, "stream", stream), \
                patch.object(observer.journal, "save", measured_save), patch("app.argos_feed.now", lambda: stamp[0]):
            start = perf_counter()
            feed.command(account, dict(action="stream", revision=0, wait_ms=2000, capacity=1,
                                       risk=[], symbols=[CODE]))
            assert client.ready.wait(70), feed.error
            last_tick = perf_counter()
            while perf_counter() - last_tick < 120:
                state = observer.state()
                assert state["active"] == "watch" and not state["error"], state["error"]
                before = state["report"]
                if before and before["evaluation"]["scheduled"] == 78:
                    break
                sleep(.025)
            else:
                raise AssertionError("Last observation did not complete before stop")
            confirmed = perf_counter()
            _check_observation(before)
            assert not before["complete"] and before["last_seq"] == 117008
            assert state["unsaved"] == 0 and calls == [[CODE]]
            live = feed.state(account)
            assert live["connected"] and live["busy"] and not live["live"]["order_enabled"]
            assert len(live["report"]["decisions"]) == 78
            stamp[0] = at(23403000)
            feed.command(account, dict(action="stop", revision=live["revision"]))
            feed.thread.join(10)
            observer.thread.join(20)
            assert not feed.thread.is_alive() and not observer.thread.is_alive()
            end = feed.state(account)
            finished = observer.state()
            assert not end["error"] and not finished["error"], (end["error"], finished["error"])
            final = end["report"]
            report = finished["report"]
            _check_observation(report)
            assert final["complete"] and report["complete"] and not finished["busy"]
            assert final["last_seq"] == report["last_seq"] == 117009 and final["segments"] == 2
            assert final["stats"]["duplicates"] == 3 and final["stats"]["corrections"] == 2
            assert not final["gaps"] and final["stats"]["missing"] == 0
            assert all(d["eligible"] for d in final["decisions"]) and finished["unsaved"] == 0
            assert not observer.journal.used() and original == session.ledger.statement()
            assert pack(before["evaluation"]) == pack(report["evaluation"])
            assert batches == sorted(set(batches)) and batches[-1] == 117008
            result = dict(run_id=final["run_id"], digest=_digest(report["evaluation"]),
                          events=final["last_seq"], segments=final["segments"],
                          duplicates=final["stats"]["duplicates"], corrections=final["stats"]["corrections"],
                          feed_bytes=end["storage"]["bytes"], observation_bytes=Path(observer.journal.path).stat().st_size,
                          input_ms=round(1000 * (last_tick - start), 2),
                          final_observation_wait_ms=round(1000 * (confirmed - last_tick), 2),
                          stop_ms=round(1000 * (perf_counter() - confirmed), 2),
                          before_stop=before["evaluation"]["scheduled"], valid=report["evaluation"]["valid"],
                          pairs=report["assessment"]["pairs"], deferred=report["evaluation"]["deferred"],
                          decision_work=_summary(elapsed), queue_wait=_summary(lag),
                          peak_unsaved_after_append=peak, unsaved_before_stop=state["unsaved"],
                          unsaved_at_end=finished["unsaved"], missing=final["stats"]["missing"],
                          gaps=len(final["gaps"]), external_requests=report["external_requests"])
    return result


def _restart(path, metrics):
    scope = open_scope(path)
    client = Synthetic()
    with closing(Session(scope.db)) as session:
        account = session.account
        original = session.ledger.statement()
        feed = Feed(scope, account["account_id"], vault=client, client_factory=lambda: client)
        observer = feed.observer = Observation(scope, account["account_id"], feed)
        with closing(observer), closing(feed):
            assert not feed.state(account)["connected"] and not observer.state()["busy"]
            assert not session.modes.snapshot()["live_enabled"]
            start = perf_counter()
            observer.command(account, dict(action="verify", revision=0, run_id=metrics.pop("run_id")))
            observer.thread.join(60)
            state = observer.state()
            metrics["replay_ms"] = round(1000 * (perf_counter() - start), 2)
            assert not state["busy"] and not state["error"], state["error"]
            report = state["report"]
            _check_observation(report)
            assert report["verified"] and _digest(report["evaluation"]) == metrics.pop("digest")
            assert not observer.journal.used() and session.ledger.statement() == original
            assert feed.client is None and not client.ready.is_set()
            metrics.update(replay_differences=0, live=report["assessment"]["live"],
                           intraday_passed=report["assessment"]["passed"],
                           observation_passed=report["observation_passed"],
                           observation_bytes_after_replay=Path(observer.journal.path).stat().st_size)
    return metrics


def main():
    if not __debug__:
        raise SystemExit("Assertions must be enabled.")
    if len(sys.argv) == 3 and sys.argv[1] == "--record":
        print(json.dumps(_profile_record(Path(sys.argv[2]))))
        return
    with TemporaryDirectory(prefix="argos-53-day-") as folder:
        path = Path(folder) / "paper.sqlite3"
        child = subprocess.run([sys.executable, "-B", __file__, "--record", str(path)],
                               stdout=subprocess.PIPE, check=True, timeout=240)
        print(json.dumps(_restart(path, json.loads(child.stdout)), indent=2))


if __name__ == "__main__":
    main()
