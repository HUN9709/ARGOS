"""5.1 composite gateway scenarios, using the same ledger and engine as the packaged app."""
from contextlib import closing
from http.client import HTTPConnection
import json
from pathlib import Path
import shutil
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from argos_app import LocalApp
from app.argos_gateway import Gateway
from app.argos_scope import open_scope


def ticket(**options):
    return dict(dict(symbol="005930", qty=4, side="BUY", price=90_000, scenario="normal"), **options)


class GatewayTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / "paper.sqlite3"
        self.start()
        self.send("enable")

    def start(self, account="default"):
        app = LocalApp(0, self.db, account=account)
        self.server = app
        self.g = app.gateway
        self.addCleanup(app.server_close)
        self.addCleanup(app.app.close)
        self.addCleanup(self.g.close)
        self.g.state()

    def restart(self, account="default"):
        self.g.close()
        self.server.app.close()
        self.server.server_close()
        self.start(account)

    def send(self, action, **kwargs):
        return self.g.command(dict(action=action, revision=self.g.revision, **kwargs))

    def submit(self, **kw):
        return self.send("submit", **ticket(**kw))["orders"][0]["request_id"]

    def step(self, n=1):
        return self.send("advance", seconds=n)

    def check_account(self):
        self.assertTrue(self.send("reconcile")["query_pending"])
        state = self.step()
        self.assertFalse(state["needs_reconcile"], state["history"][:3])
        self.assertTrue(state["can_enable"])
        self.assertFalse(state["enabled"])
        return state

    def test_clock_separates_submit_accept_fill_and_query(self):
        rid = self.submit()
        state = self.g.state()
        self.assertEqual(state["reserved"], 360360)
        self.assertEqual(state["orders"][0]["status"], "PENDING")
        self.assertFalse(state["can_send"])
        with self.assertRaises(ValueError):
            self.submit()
        state = self.step(10)
        self.assertEqual(state["history"][0]["at"], 1)
        self.assertEqual(state["orders"][0]["status"], "OPEN")
        self.assertTrue(state["can_send"])
        self.send("fill", request_id=rid, qty=1)
        state = self.check_account()
        self.assertEqual((state["cash"], state["reserved"], state["fees"]), (9909910, 270270, 90))
        self.assertEqual(state["counts"], dict(sent=1, fills=1, queries=1, duplicates=0))

    def test_late_fills_during_amend_and_cancel(self):
        rid = self.submit(qty=6)
        self.step()
        self.send("fill", request_id=rid, qty=1)
        self.assertEqual(self.send("amend", request_id=rid, price=89000)["reserved"], 450450)
        late = self.send("fill", request_id=rid, qty=1)
        self.assertEqual((late["reserved"], late["orders"][0]["status"]), (360360, "AMENDING"))
        amended = self.step()
        new, old = amended["orders"]
        self.assertEqual((new["parent_id"], old["status"], new["qty"]), (rid, "REPLACED", 4))
        self.assertNotEqual(new["broker_id"], old["broker_id"])
        self.assertEqual(amended["reserved"], 356356)
        self.send("cancel", request_id=new["request_id"])
        late = self.send("fill", request_id=new["request_id"], qty=2)
        self.assertEqual((late["reserved"], late["orders"][0]["status"]), (178178, "CANCELLING"))
        self.step()
        state = self.check_account()
        self.assertEqual((state["reserved"], state["positions"], state["fees"]), (0, {"005930": 4}, 358))
        self.assertEqual(state["orders"][0]["status"], "CANCELLED")

    def test_fully_filled_before_amend_or_cancel_confirmation(self):
        for action, args in (("amend", dict(price=89000)), ("cancel", {})):
            rid = self.submit(qty=2)
            self.step()
            self.send(action, request_id=rid, **args)
            self.send("fill", request_id=rid, qty=2)
            response = self.step()
            self.assertEqual(response["history"][0]["kind"], "rejected")
            self.assertEqual(response["orders"][0]["status"], "FILLED")
            self.assertEqual(self.check_account()["reserved"], 0)
            self.send("enable")

    def test_sale_reservations_costs_two_symbols_and_no_cross_account_writes(self):
        snapshot = self.server.app.ledger.statement()
        for symbol in ("005930", "000660"):
            rid = self.submit(symbol=symbol)
            self.step()
            self.send("fill", request_id=rid, qty=4)
        rid = self.submit(side="SELL", qty=3, price=100000)
        self.step()
        with self.assertRaises(ValueError):
            self.submit(side="SELL", qty=2)
        self.send("fill", request_id=rid, qty=2)
        state = self.check_account()
        self.assertEqual(state["positions"], {"005930":2, "000660":4})
        self.assertEqual(state["sellable"]["005930"], 1)
        self.assertEqual((state["fees"], state["taxes"]), (920, 400))
        self.assertEqual(self.server.app.ledger.statement(), snapshot)

    def test_unknown_three_outcomes_incomplete_query_never_releases_or_retries(self):
        for idx, (scenario, status, reserved) in enumerate([
            ("lost_absent", "REJECTED", 0), ("lost_open", "OPEN", 360360),
            ("lost_partial", "PARTIAL", 270270)
        ]):
            if idx:
                self.restart("profile" + str(idx))
                self.send("enable")
            self.submit(scenario=scenario)
            initial = self.step()
            self.assertEqual(initial["orders"][0]["status"], "UNKNOWN")
            with self.assertRaises(ValueError):
                self.submit()
            self.send("fault", code="incomplete")
            self.send("reconcile")
            incomplete = self.step()
            self.assertEqual(incomplete["reserved"], 360360)
            self.assertTrue(incomplete["needs_reconcile"])
            with self.assertRaises(ValueError):
                self.send("enable")
            self.send("reconnect")
            self.restart("profile" + str(idx) if idx else "default")
            for _ in range(2):
                state = self.check_account()
                self.assertEqual(state["orders"][0]["status"], status)
                self.assertEqual(state["reserved"], reserved)
                self.assertEqual(state["counts"]["sent"], 1)
                self.assertEqual(state["counts"]["fills"], int(scenario == "lost_partial"))

    def test_stopped_duplicate_notification_then_restart_and_repeat_query(self):
        rid = self.submit()
        self.step()
        self.server.enqueue("pause")
        with self.assertRaises(ValueError):
            self.submit()
        self.server._process_tray()
        self.send("fill", request_id=rid, qty=1)
        self.send("duplicate")
        self.restart()
        self.assertFalse(self.g.state()["can_enable"])
        self.send("duplicate")
        self.check_account()
        state = self.check_account()
        self.assertEqual(state["counts"], dict(sent=1, fills=1, duplicates=2, queries=2))
        self.assertEqual((state["cash"], state["available"], state["reserved"]), (9909910, 9639640, 270270))

    def test_disconnect_while_amending_replays_late_fill_then_confirmation(self):
        rid = self.submit()
        self.step()
        self.send("amend", request_id=rid, price=88000)
        self.send("fault", code="offline")
        self.send("fill", request_id=rid, qty=1)
        self.assertEqual(self.step()["reserved"], 360360)
        self.send("reconnect")
        state = self.check_account()
        self.assertEqual((state["reserved"], state["counts"]["fills"]), (264264, 1))
        self.assertEqual(state["orders"][0]["parent_id"], rid)

    def test_faults_and_late_old_query_cannot_unlock_new_connection(self):
        self.submit()
        self.step()
        for code in ("offline", "limited", "expired", "slow"):
            state = self.send("fault", code=code)
            self.assertFalse(state["can_send"])
            self.assertTrue(state["needs_reconcile"])
            before = state["last_good"]
            if code == "slow":
                self.send("reconcile")
                self.assertTrue(self.step(10)["query_pending"])
                self.assertTrue(self.step()["needs_reconcile"])
                self.send("reconcile")
            else:
                with self.assertRaises(ValueError):
                    self.send("reconcile")
            self.assertEqual(self.g.state()["last_good"], before)
            self.assertFalse(self.send("reconnect")["can_enable"])
            self.check_account()
            self.send("enable")
        self.assertTrue(self.step(10)["can_send"])
        self.assertEqual(self.g.state()["counts"]["sent"], 1)

    def test_damaged_query_is_atomic_even_after_accept_and_fill(self):
        self.submit(scenario="lost_partial")
        self.step()
        server = self.g.exercise.server
        for field, wrong in (("cash", 0), ("open_orders", []), ("quotes", {}), ("quote_at", -1),
                             ("processed", []), ("in_flight", ["R0001"]), ("seq", 0)):
            self.send("reconcile")
            advance = server.advance
            def damage(seconds):
                report, = advance(seconds)
                report[field] = wrong
                return [report]
            with patch.object(server, "advance", damage):
                state = self.step()
            self.assertTrue(state["needs_reconcile"], field)
            self.assertEqual(state["orders"][0]["status"], "UNKNOWN")
            self.assertEqual((state["reserved"], state["counts"]["fills"]), (360360, 0))
        self.assertEqual(self.check_account()["counts"]["fills"], 1)

    def test_coverage_held_pending_unknown_and_risk_survive_interest_removal(self):
        held = self.submit(qty=2)
        self.step()
        self.send("fill", request_id=held, qty=2)
        unknown = self.submit(symbol="000660", qty=1, scenario="lost_open")
        selected = self.send("watch", symbols=[], risk=[], capacity=2)
        self.assertEqual(set(selected["watch"]["subscribed"]), {"005930", "000660"})
        self.assertEqual(self.step()["orders"][0]["status"], "UNKNOWN")
        lost = self.send("watch", symbols=[], risk=[], capacity=1)
        self.assertTrue(lost["watch"]["missing"])
        self.send("reconcile")
        self.assertFalse(self.step()["can_enable"])
        self.send("watch", symbols=[], risk=[], capacity=2)
        self.check_account()
        self.send("enable")
        self.send("cancel", request_id=unknown)
        self.step(2)
        self.assertEqual(self.g.state()["watch"]["required"], ["005930"])
        lost = self.send("watch", symbols=[], risk=["000660"], capacity=1)
        self.assertFalse(lost["can_send"])
        self.assertEqual(lost["positions"], {"005930":2})
        self.assertEqual(lost["counts"]["sent"], 3)

    def test_unsubscribed_symbol_and_insufficient_coverage_are_blocked(self):
        self.send("watch", symbols=["005930"], risk=["000660"], capacity=1)
        with self.assertRaises(ValueError):
            self.submit()
        self.assertEqual(self.g.state()["counts"]["sent"], 0)
        self.send("watch", symbols=[], risk=["000660"], capacity=0)
        self.assertFalse(self.g.state()["enabled"])

    def test_interrupt_between_reservation_and_dispatch_rolls_back(self):
        self.g.exercise.ledger.before_commit = lambda _: self.server.app.interrupt.set()
        with self.assertRaises(ValueError):
            self.submit()
        state = self.g.state()
        self.assertEqual((state["orders"], state["reserved"], state["counts"]["sent"]), ([], 0, 0))
        self.assertFalse(state["enabled"])

    def test_late_heartbeat_cannot_restore_expired_authority(self):
        self.g.monitor.clock = lambda: 10**12
        self.g.tick()
        self.assertFalse(self.g.enabled)
        with self.assertRaises(ValueError):
            self.submit()

    def test_old_process_loses_authority_and_old_tab_cannot_submit(self):
        revision = self.g.revision
        self.step()
        with self.assertRaises(ValueError):
            self.g.command(dict(revision=revision, action="submit", **ticket()))
        with closing(Gateway(self.server.scope, self.server.app.account["account_id"],
                             self.server.app.interrupt)) as other:
            self.assertTrue(other.state()["needs_reconcile"])
            with self.assertRaises(sqlite3.DatabaseError):
                self.submit()
            self.assertFalse(self.g.enabled)
            self.assertEqual(other.state()["counts"]["sent"], 0)

    def test_inconsistent_cancel_is_quarantined_until_independent_lookup(self):
        rid = self.submit()
        self.step()
        self.send("cancel", request_id=rid)
        self.send("fill", request_id=rid, qty=1)
        server = self.g.exercise.server
        advance = server.advance
        def damage(seconds):
            event, = advance(seconds)
            return [dict(event, cancelled_qty=1)]
        with patch.object(server, "advance", damage):
            state = self.step()
        self.assertTrue(state["needs_reconcile"])
        self.assertEqual(state["reserved"], 270270)
        result = self.check_account()
        self.assertEqual(result["reserved"], 0)
        self.assertEqual(self.send("duplicate")["last_good"], result["last_good"])

    def test_bad_amend_cannot_reprice_the_original_reservation(self):
        rid = self.submit()
        self.step()
        self.send("amend", request_id=rid, price=89000)
        self.step()
        server = self.g.exercise.server
        advance = server.advance
        def damage(seconds):
            event, = advance(seconds)
            return [dict(event, remaining=1)]
        with patch.object(server, "advance", damage):
            state = self.step()
        self.assertTrue(state["needs_reconcile"])
        self.assertEqual(state["reserved"], 360360)
        self.assertEqual(self.check_account()["reserved"], 356356)

    def test_fault_while_committing_never_persists_half_a_request(self):
        with patch.object(self.g, "_save", side_effect=sqlite3.OperationalError):
            with self.assertRaises(sqlite3.DatabaseError):
                self.submit()
        self.restart()
        state = self.check_account()
        self.assertFalse(state["orders"])
        self.assertEqual(state["reserved"], 0)
        self.assertEqual(state["counts"]["sent"], 0)

    def test_profiles_and_broken_or_copied_archives_never_mix(self):
        old = self.g.path
        self.submit()
        self.restart("second")
        self.assertEqual(self.g.state()["orders"], [])
        self.assertNotEqual(old, self.g.path)
        new = self.g.path
        self.g.close()
        shutil.copyfile(old, new)
        with self.assertRaises(sqlite3.DatabaseError):
            self.g.state()
        with self.assertRaises(ValueError):
            open_scope(old)
        with closing(sqlite3.connect(old)) as conn, conn:
            conn.execute("UPDATE exercise SET payload='{}'")
        self.restart_clean_paper()

    def restart_clean_paper(self):
        with LocalApp(0, self.db) as server, closing(server.app), closing(server.gateway):
            with self.assertRaises(sqlite3.DatabaseError):
                server.gateway.state()
            self.assertEqual(server.app.state()["cash"], 10_000_000)

    def test_reject_untrusted_fields_live_attempts_and_boolean_numbers(self):
        for bad in (dict(action="live"), dict(action="advance", seconds=True),
                    dict(action="submit", **ticket(qty=True)), dict(action="submit", **ticket(price=0)),
                    dict(action="submit", **ticket(symbol="A005930")), dict(action="submit", **ticket(owner="me")),
                    dict(action="watch", symbols=[], risk=[], capacity=False), dict(action="fill", qty=1)):
            with self.assertRaises(ValueError):
                self.g.command(dict(revision=self.g.revision, **bad))
        self.assertEqual(self.g.state()["counts"]["sent"], 0)


class TransportTests(unittest.TestCase):
    def test_local_http_session_origin_revision_and_mode_isolation(self):
        with LocalApp(0) as server, closing(server.app), closing(server.gateway):
            self.assertTrue(server.scope.permits("gateway", "simulate"))
            self.assertFalse(server.scope.permits("gateway", "command"))
            self.assertFalse(server.scope.permits("research", "simulate"))
            def call(data=None, expected=200, **override):
                headers = {"Origin":server.url, "X-Argos-Session":server.token, "Content-Type":"application/json"}
                headers.update(override)
                with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=3)) as conn:
                    conn.request("GET" if data is None else "POST", "/gateway", data, headers)
                    server.handle_request()
                    response = conn.getresponse()
                    self.assertEqual(response.status, expected)
                    return json.loads(response.read())
            call(None,403, **{"X-Argos-Session":"wrong"})
            call("{}", 403, Origin="http://localhost")
            call("{}", 403, **{"Content-Type":"text/plain"})
            call('{"action":"pause","action":"enable","revision":1}', 400)
            before = call()
            request = json.dumps(dict(action="enable", revision=before["revision"]))
            self.assertTrue(call(request)["can_send"])
            self.assertEqual(call(request, 409)["state"]["counts"]["sent"], 0)
            self.assertFalse(server.app.state()["paper_enabled"])
            self.assertFalse(server.app.state()["live_enabled"])
