"""4.5.5 trading subset. Run separately from fast tests; allow about 95 seconds.

Only in-memory accounts or the disposable profiles from test_gateway51 are used.
Both the engine lease and the model wait use real elapsed time. Model I/O is
replaced at the adapter and no market-data subscription or broker key is used.
"""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
import threading
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
from app.argos_engine import DELAY
from app.argos_keys import CredentialStore
from app.argos_newsroom import models
from test_gateway51 import GatewayTests
from tools.verify_phase51_delay import Probe


# Each test runs an independent app on its SQLite owner thread. Match the
# response barrier to the actual newsroom thread, never to a global provider.
WAITING = {}
HOLD = 15.1


def wait_for_reply(story, *, send, meter):
    barrier = threading.Event()
    WAITING[threading.current_thread()] = (barrier, time.monotonic())
    if not barrier.wait(55):
        raise TimeoutError
    return json.dumps(dict(eligible=True, score=.25, reason="합성 시험")), None


class Model:
    def __init__(self, server, delayed):
        self.room = room = server.newsroom
        room.vaults = {}
        self.delayed = delayed
        self.start = time.monotonic()
        if not delayed:
            return
        room.command(dict(action="collect", source="demo", revision=room.revision))
        room.thread.join(5)
        story = room.state()["stories"][0]
        room.command(dict(action="analyze", provider="ollama", story_id=story["id"],
                          confirmed=False, revision=room.revision))
        while room.thread not in WAITING:
            assert room.thread.is_alive() and time.monotonic() - self.start < 5
            time.sleep(.01)
        self.barrier, self.start = WAITING[room.thread]

    def finish(self):
        room = self.room
        if not self.delayed:
            assert room.thread is None and not room.state()["order_enabled"]
            return 0
        elapsed = time.monotonic() - self.start
        busy = room.state()["busy"]
        self.barrier.set()
        room.thread.join(3)
        WAITING.pop(room.thread)
        final = room.state()
        assert busy and elapsed >= 15 and not final["busy"] and not final["error"]
        assert len(final["results"]) == 1 and not final["order_enabled"]
        return round(elapsed, 3)


class LeaseCheck(Probe):
    """Real local engine loop, no HTTP requests or browser after startup."""

    def handle_timeout(self):
        app, gateway = self.app, self.gateway
        self.check(time.monotonic() - self.started < 46, "timeout")
        if self.intent is None:
            app.command("paper", app.revision)
            gateway.state()
            self.check(self.send("enable")["can_send"], "initial mock gateway")
            self.gateway_generation = gateway.generation
            app.command("buy", app.revision, symbol="005930", qty=1, delay=DELAY)
            self.intent = app.pending
            self.check(self.intent is not None and DELAY == 30, "initial reservation")
            return

        now = time.monotonic()
        elapsed = now - (self.intent.due - DELAY)
        if self.case == "expired" and "gap_s" not in self.result:
            time.sleep(max(app.monitor.lease_seconds, gateway.monitor.lease_seconds) + 1)
            self.result["gap_s"] = round(time.monotonic() - now, 3)
            return
        if self.case == "pause" and elapsed >= HOLD:
            if "pause_s" not in self.result:
                self.check(app.pending is not None and gateway.enabled, "early stop")
                self.enqueue("pause")
                self.result["pause_s"] = round(elapsed, 3)
                self.pause_at = now
                return
            if "stop_ms" not in self.result:
                self.check(app.pending is None and not gateway.enabled, "pending after stop")
                self.result["stop_ms"] = round((now - self.pause_at) * 1000)
        if elapsed >= 18 and not self.probed:
            self.probe_submission()
        if app.account["count"] and "fill_s" not in self.result:
            self.check(self.healthy and now >= self.intent.due, "premature or stopped fill")
            self.result["fill_s"] = round(elapsed, 3)
        if elapsed < 32:
            return

        self.result["model_s"] = self.model.finish()
        state = gateway.state()
        account = app.ledger.snapshot()
        counts = state["counts"]
        self.check(self.probed and account["count"] == counts["sent"] == counts["fills"]
                   == int(self.healthy), "unexpected dispatch or fill count")
        self.check([row["request_id"] for row in account["receipts"]] ==
                   ([self.intent.request_id] if self.healthy else []), "request identity")
        self.check(app.pending is None and not app.audit.verify(), "open reservation")
        self.check(account["reserved"] == state["reserved"] == 0, "remaining funds held")
        self.check(state["can_send"] == app.modes.can_trade("paper") == self.healthy,
                   "model completion changed permission")
        self.result.update(paper_fills=account["count"], gateway_sent=counts["sent"],
                           gateway_fills=counts["fills"])
        self.enqueue("exit")


CASES = {
    "coverage": "test_coverage_held_pending_unknown_and_risk_survive_interest_removal",
    "late": "test_stopped_duplicate_notification_then_restart_and_repeat_query",
    "lost": "test_unknown_three_outcomes_incomplete_query_never_releases_or_retries",
}


def gateway_trial(case, delayed):
    waits, snapshots = [], []

    class Scenario(GatewayTests):
        def start(self, account="default"):
            super().start(account)
            self.assertFalse(self.server.app.modes.can_trade("paper") or self.g.enabled)
            self.assertEqual(self.g.state()["environment"], "local-mock")
            self.model = Model(self.server, delayed)
            if delayed:
                while time.monotonic() - self.model.start < HOLD:
                    self.server.app.tick()
                    self.g.tick()
                    time.sleep(.1)

        def snapshot(self):
            before = self.g.state()
            waits.append(self.model.finish())
            state = self.g.state()
            self.assertEqual(before, state)
            counts = state["counts"]
            if case == "coverage":
                self.assertFalse(state["can_send"])
                self.assertEqual(state["positions"], {"005930": 2})
                self.assertEqual(counts["sent"], 3)
            elif not state["needs_reconcile"]:
                self.assertFalse(state["enabled"])
                self.assertEqual(counts["sent"], 1)
                self.assertEqual(state["cash"] - state["reserved"], state["available"])
                self.assertEqual(state["cash"], 10_000_000 - 90_090 * counts["fills"])
                self.assertEqual(state["fees"], 90 * counts["fills"])
            snapshots.append(dict(sent=counts["sent"], fills=counts["fills"],
                                  status=state["orders"][0]["status"], reserved=state["reserved"],
                                  cash=state["cash"], enabled=state["enabled"]))

        def restart(self, account="default"):
            self.snapshot()
            super().restart(account)

        def tearDown(self):
            self.snapshot()

    result = Scenario(CASES[case]).run()
    if not result.wasSuccessful():
        raise AssertionError((result.errors + result.failures)[0][1])
    return dict(case=case, model_s=waits, snapshots=snapshots)


def run(job):
    case, delayed = job
    if case in CASES:
        return gateway_trial(case, delayed)
    with LeaseCheck(case) as app:
        app.model = Model(app, delayed)
        app.run(browser=False)
        app.check("paper_fills" in app.result, "early exit")
        return app.result


def main():
    if not __debug__:
        raise SystemExit("Assertions must be enabled.")
    jobs = [(case, delay) for delay in (False, True) for case in (*CASES, "normal", "pause", "expired")]
    with patch.object(models, "ollama_once", new=wait_for_reply), \
            patch.object(CredentialStore, "_api", side_effect=AssertionError) as vault, \
            patch("socket.socket.connect", side_effect=AssertionError) as outgoing, \
            ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        for job, result in zip(jobs, pool.map(run, jobs)):
            print("PASS", "delay" if job[1] else "off", json.dumps(result), flush=True)
        vault.assert_not_called()
        outgoing.assert_not_called()
        assert not WAITING
    print("PASS 12/12 source trading safety scenarios, zero outgoing connections")


if __name__ == "__main__":
    main()
