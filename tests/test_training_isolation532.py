"""5.3.2: real Studio children and a continuous offline feed on a disposable ledger."""
from contextlib import closing
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter, sleep
import unittest
from unittest.mock import patch

from app.argos_engine import Session
from app.argos_feed import Feed
from app.argos_observation import Observation
from app.argos_scope import open_scope
from app.argos_studio import Studio
from tools.verify_phase522 import CODE, Synthetic, at


def ms(start):
    return round((perf_counter() - start) * 1000, 2)


class Quotes(Synthetic):
    """Advance synthetic market time only when Feed has accepted the preceding tick."""
    stamp = at(-500)
    ticks = 0
    connections = 0

    def stream(self, symbols, stop):
        self.connections += 1
        yield dict(kind="subscribed", collected=self.stamp)
        while not stop.wait(.012):
            t = self.ticks * 20000
            yield dict(kind="tick", symbol=CODE, occurred=at(t), collected=at(t+90),
                       available=at(t+110), price=90000+self.ticks % 50, volume=1,
                       cumulative=self.ticks+1)
            self.ticks += 1
            self.stamp = at(t+110)


class TrainingIsolation(unittest.TestCase):
    def wait_for(self, condition):
        start = perf_counter()
        while not condition():
            self.assertLess(ms(start), 12000, "No progress in the isolated profile")
            sleep(.01)

    def test_worker_exit_stop_and_recovery_during_watch(self):
        folder = self.enterContext(TemporaryDirectory(prefix="argos-532-"))
        scope = open_scope(Path(folder) / "paper.sqlite3")
        session = self.enterContext(closing(Session(scope.db)))
        account = session.account
        ledger = account["account_id"]
        original = session.ledger.statement()
        client = Quotes()
        self.enterContext(patch("app.argos_feed.now", lambda: client.stamp))
        studio = self.enterContext(closing(Studio(scope, ledger)))
        feed = Feed(scope, ledger, vault=client, client_factory=lambda: client)
        watch = feed.observer = Observation(scope, ledger, feed)
        watch.research_active = lambda: bool(studio.thread and studio.thread.is_alive())
        self.enterContext(closing(watch))
        self.enterContext(closing(feed))
        stats = {}
        feed.command(account, dict(action="stream", revision=0, wait_ms=2000, capacity=1,
                                   risk=[], symbols=[CODE]))

        def next_decision(previous, after=0):
            def ready():
                state = watch.state()
                self.assertFalse(state["error"] or feed.error, (state["error"], feed.error))
                self.assertEqual(state["active"], "watch")
                report = state["report"]
                return report and report["last_seq"] > after and report["evaluation"]["valid"] > previous
            self.wait_for(ready)
            return watch.state()["report"]["evaluation"]["valid"]

        def continued(measures, start):
            # Do not count a pending decision from before the fault as progress.
            baseline = client.ticks
            self.wait_for(lambda: client.ticks > baseline)
            valid = next_decision(watch.state()["report"]["evaluation"]["valid"], feed.capture.writer.seq)
            measures.update(valid_after=valid, next_decision_ms=ms(start))

        next_decision(0)
        for trial in ("crash", "missing_input", "cancel", "recover"):
            measures = stats[trial] = {}
            if trial == "missing_input":
                # Valid identifiers for absent days cause the real child to reject the dataset.
                start = perf_counter()
                studio.command(dict(action="train", revision=studio.state()["revision"],
                                    source="archive", run_ids=[s*32 for s in "abc"], epochs=2,
                                    fee_bps=10, tax_bps=20, slippage_bps=5))
                studio.thread.join(10)
                measures["studio_done_ms"] = ms(start)
                state = studio.state()
                self.assertIn("기록이 세 개 이상", state["error"])
                self.assertFalse(state["busy"] or state["history"] or state["selected"])
                continued(measures, start)
                continue
            studio.command(dict(action="train", revision=studio.state()["revision"],
                                source="synthetic", run_ids=[], epochs=50, fee_bps=10,
                                tax_bps=20, slippage_bps=5))
            # 25 is the child's first seed, after input validation and feature generation.
            self.wait_for(lambda: studio.progress >= 25)
            job = studio.job
            child = job.process
            ticks = client.ticks
            self.wait_for(lambda: client.ticks >= ticks+2)
            start = perf_counter()
            live, observation = feed.state(account), watch.state()
            measures.update(monitor_ms=ms(start), progress=studio.progress, ticks=client.ticks-ticks)
            self.assertTrue(live["connected"] and observation["workers"]["research"])
            self.assertFalse(live["live"]["order_enabled"] or observation["order_enabled"])
            self.assertEqual(observation["active"], "watch")
            self.assertIs(studio.job, job)
            self.assertIs(job.process, child)
            self.assertEqual((job.kind, child.name), ("studio", "ARGOS-studio"))
            self.assertTrue(child.pid and child.pid != os.getpid() and child.is_alive())
            start = perf_counter()
            if trial == "crash":
                # The exact spawn handle owned by this test's Studio, never a PID lookup.
                child.terminate()
                measures["terminate_ms"] = ms(start)
            elif trial == "cancel":
                studio.command(dict(action="stop", revision=studio.state()["revision"]))
                measures["cancel_ack_ms"] = ms(start)
            else:
                watch.command(account, dict(action="stop", revision=observation["revision"]))
                measures["stop_ack_ms"] = ms(start)
                self.assertTrue(feed.cancel.is_set())
                feed.thread.join(10)
                watch.thread.join(15)
                self.assertFalse(feed.thread.is_alive() or watch.thread.is_alive())
                measures["drain_ms"] = ms(start)
            studio.thread.join(120 if trial == "recover" else 10)
            measures["studio_done_ms"] = ms(start)
            state = studio.state()
            self.assertFalse(studio.thread.is_alive() or state["busy"] or state["order_enabled"])
            self.assertFalse(job.expired.is_set())
            self.assertEqual(job.cancelled.is_set(), trial == "cancel")
            if trial != "recover":
                self.assertIn("완료하지 못했습니다" if trial == "crash" else "연구 작업 중지", state["error"])
                self.assertFalse(state["history"] or state["selected"])
                continued(measures, start)
            else:
                self.assertFalse(state["error"], state["error"])
                self.assertEqual(len(state["history"]), 1)
                self.assertEqual(len(state["report"]["results"]), 24)
                self.assertFalse(state["report"]["promoted"] or state["report"]["external_requests"])

        end, done = feed.state(account), watch.state()
        self.assertFalse(end["error"] or done["error"] or done["unsaved"] or done["busy"])
        tape, report = end["report"], done["report"]
        self.assertTrue(tape["complete"] and report["complete"])
        self.assertEqual(tape["last_seq"], report["last_seq"])
        self.assertEqual(client.connections, 1)
        self.assertEqual(tape["stats"]["ticks"], client.ticks)
        self.assertFalse(tape["stats"]["missing"] or tape["gaps"] or report["missed"])
        self.assertFalse(report["external_requests"] or report["observation_passed"]
                         or report["order_enabled"] or report["evaluation"]["external_requests"])
        self.assertGreaterEqual(report["evaluation"]["valid"], stats["cancel"]["valid_after"])
        self.assertEqual(report["evaluation"]["deferred"], 1)  # First bar has no prior bar.
        with closing(Observation(scope, ledger, feed)) as reopened:
            reopened.command(account, dict(action="verify", revision=0, run_id=tape["run_id"]))
            reopened.thread.join(15)
            replay = reopened.state()
            self.assertFalse(replay["busy"] or replay["error"], replay["error"])
            self.assertTrue(replay["report"]["verified"])
            self.assertEqual(replay["report"]["evaluation"], report["evaluation"])
            self.assertFalse(replay["report"]["external_requests"] or reopened.journal.used())
        self.assertEqual(original, session.ledger.statement())
        if os.getenv("ARGOS_REPORT_532") == "1":
            print(json.dumps(dict(stats, ticks=client.ticks, last_seq=tape["last_seq"],
                                  valid=report["evaluation"]["valid"], scheduled=report["evaluation"]["scheduled"])))
