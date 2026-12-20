"""Credential ingress and the read-only loopback API. No real keys, Windows dialogs or network."""
from contextlib import closing
from http.client import HTTPConnection
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from threading import Event

from argos_app import LocalApp
from app.argos_feed import Feed
from app.argos_keys import CredentialStore, KeyErrorLocal, read_pair
from app.argos_scope import open_scope


class KeyTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.key = self.root/"12345678_appkey.txt"
        self.key.write_text("demo_key_123\n", encoding="utf-8-sig")
        self.other = self.root/"12345678_secretkey.txt"
        self.other.write_text("demo_secret_123\r\n", encoding="utf-8")

    def test_role_and_pair_check_for_both_kiwoom_names(self):
        for name in ("12345678_secretkey.txt","12345678_appsecret (1).txt"):
            other = self.root/name
            other.write_bytes(self.other.read_bytes())
            self.assertEqual(read_pair(self.key, other), ("demo_key_123", "demo_secret_123"))
        for name in ("12345679_appsecret.txt", "12345678_appkey.txt","password.txt"):
            with self.assertRaises(KeyErrorLocal) as failure:
                read_pair(self.key, self.root/name)
            self.assertNotIn("123456", str(failure.exception))
        with self.assertRaises(KeyErrorLocal):
            read_pair(self.other, self.key)

    def test_cancel_never_replaces_and_bad_files_do_not_leak(self):
        store = CredentialStore("test",False)
        stop = Event()
        stop.set()
        with patch.object(store, "_api"), patch.object(store, "write") as write, \
                patch("app.argos_keys._select", return_value=self.key):
            with self.assertRaises(KeyErrorLocal):
                store.register(stop)
            write.assert_not_called()
        for raw in (b"", b"abc def 1234", b"demo_key_123", b"\0" * 20, b"x" * 4096, b"\xff\xfe"):
            self.other.write_bytes(raw)
            with self.assertRaises(KeyErrorLocal) as failure:
                read_pair(self.key, self.other)
            self.assertNotIn(str(self.root), str(failure.exception))

    def test_memory_cannot_read_real_credentials_or_use_archive_as_an_account(self):
        v = CredentialStore("memory", True)
        self.assertFalse(v.exists())
        with self.assertRaises(KeyErrorLocal):
            v.read()
        with self.assertRaises(ValueError):
            open_scope(self.root/"paper.sqlite3.feed.sqlite3")

    def test_paste_cannot_open_in_memory_or_write_after_shutdown(self):
        store = CredentialStore("test", True)
        stop = Event()
        with patch("app.argos_keys._paste_dialog") as dialog, patch.object(store, "write") as write:
            with self.assertRaises(KeyErrorLocal):
                store.paste(stop, "test")
            dialog.assert_not_called()
            def closing_dialog(*args):
                stop.set()
                return ("demo_key_123", "demo_secret_123")
            dialog.side_effect = closing_dialog
            with patch.object(store, "_api"):
                for _ in range(2):
                    with self.assertRaises(KeyErrorLocal):
                        store.paste(stop, "test")
            dialog.assert_called_once_with(stop, "test", store._show)
            write.assert_not_called()

    def test_target_separated_by_profile_and_physical_ledger(self):
        with TemporaryDirectory() as tmp:
            p = Path(tmp)/"paper.sqlite3"
            default, named = open_scope(p), open_scope(p, account="test")
            self.assertEqual(len({Feed(s,i).vault.target for s in (default,named) for i in ("A","B")}),4)


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.app = LocalApp(0)
        self.addCleanup(self.app.server_close)
        self.addCleanup(self.app.app.close)
        self.addCleanup(self.app.feed.close)

    def call(self, body=None, expected=200, route="/feed", **headers):
        server = self.app
        opts = {"Origin":server.url, "X-Argos-Session":server.token, "Content-Type":"application/json"}
        opts.update(headers)
        if isinstance(body,dict):
            body = json.dumps(body)
        with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=4)) as conn:
            conn.request("GET" if body is None else "POST", route, body, opts)
            server.handle_request()
            reply = conn.getresponse()
            self.assertEqual(reply.status, expected)
            return json.loads(reply.read())

    def test_dashboard_offers_navigation_without_a_token_or_a_feed_command(self):
        server = self.app
        with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=4)) as conn:
            conn.request("GET", "/dashboard.html")
            server.handle_request()
            page = conn.getresponse().read().decode()
        self.assertIn('data-launcher="app"', page)
        self.assertIn('href="/#feed"', page)
        self.assertNotIn(server.token, page)
        self.assertNotIn("구현 예정인 로컬 보안 설정", page)
        self.assertIsNone(server.feed.thread)
        self.assertIsNone(server.feed.registered)

    def test_session_origin_content_type_and_action_boundaries(self):
        self.call(None,403, **{"X-Argos-Session":"wrong"})
        self.call("{}",403, Origin="https://example.org")
        self.call("{}",403, **{"Content-Type":"text/plain"})
        self.call('{"action":"register","action":"stop"}',400)
        self.call(None, 400, "/feed?account=other")
        for action in ("register", "paste", "delete", "buy", "cancel", "amend", "live"):
            self.call(dict(action=action, revision=0),409)
        self.assertFalse(self.app.scope.permits("feed","command"))
        self.assertFalse(self.app.scope.permits("research","collect"))
        self.assertFalse(self.app.scope.permits("feed","simulate"))
        self.assertFalse(self.app.scope.permits("gateway","collect"))
        self.assertFalse(self.call()["can_register"])

    def test_credentials_paths_urls_and_secrets_are_never_browser_inputs(self):
        body = dict(action="history", symbols=["005930"], risk=[], capacity=1, wait_ms=2000, revision=0)
        with patch.object(self.app.feed.vault, "read") as read:
            for key in ("secretkey","appkey","token","path","endpoint","mode","account"):
                result = self.call(dict(body, **{key:"never-echo-test-value"}),409)
                self.assertNotIn("never-echo",json.dumps(result))
            self.call(body,409)
            read.assert_not_called()

    def test_paste_request_only_opens_local_dialog_and_invalidates_cached_client(self):
        feed = self.app.feed
        feed.client = object()
        pair = ("demo_key_123", "demo_secret_123")
        with patch.object(feed.vault, "enabled", True), patch.object(feed.vault, "_api"), \
                patch.object(feed.vault, "exists", side_effect=[False, True]), \
                patch("app.argos_keys._paste_dialog", return_value=pair) as dialog, \
                patch.object(feed.vault, "write") as write, patch.object(feed, "factory") as connect:
            body = dict(action="paste", revision=self.call()["revision"])
            for key in ("appkey", "secretkey", "account", "path", "endpoint"):
                reply = self.call(dict(body, **{key: pair[0]}), 409)
                self.assertNotIn(pair[0], json.dumps(reply))
            dialog.assert_not_called()
            first = self.call(body, 202)
            feed.thread.join(3)
            saved = self.call()
            dialog.assert_called_once_with(feed.cancel, feed.account, feed.vault._show)
            write.assert_called_once_with(*pair)
            self.assertTrue(saved["registered"])
            self.assertFalse(saved["busy"] or saved["connected"] or saved["error"])
            self.assertIsNone(feed.client)
            connect.assert_not_called()
            for value in pair:
                self.assertNotIn(value, json.dumps([first, saved]))

    def test_busy_paste_blocks_other_key_actions_and_cancel_preserves_key(self):
        feed = self.app.feed
        release = Event()
        def cancel_dialog(*args):
            release.wait(4)
            raise KeyErrorLocal("등록을 취소했습니다.")
        with patch.object(feed.vault, "enabled", True), patch.object(feed.vault, "_api"), \
                patch.object(feed.vault, "exists", return_value=True), \
                patch("app.argos_keys._paste_dialog", side_effect=cancel_dialog), \
                patch.object(feed.vault, "write") as write, patch.object(feed.vault, "delete") as delete:
            try:
                self.call(dict(action="paste", revision=self.call()["revision"]), 202)
                busy = self.call()
                self.assertEqual(busy["active"], "paste")
                for action in ("paste", "register", "delete"):
                    self.call(dict(action=action, revision=busy["revision"]), 409)
            finally:
                release.set()
                feed.thread.join(3)
            after = self.call()
            self.assertIn("취소", after["error"])
            self.assertTrue(after["registered"])
            write.assert_not_called()
            delete.assert_not_called()

    def test_show_and_cancel_only_target_the_current_paste_worker(self):
        feed = self.app.feed
        shown = Event()

        def existing_window(stop, account, show):
            if show.wait(3):
                shown.set()
            stop.wait(3)
            raise KeyErrorLocal("등록을 취소했습니다.")

        with patch.object(feed.vault, "enabled", True), patch.object(feed.vault, "_api"), \
                patch.object(feed.vault, "exists", return_value=True), \
                patch("app.argos_keys._paste_dialog", side_effect=existing_window) as dialog, \
                patch.object(feed.vault, "write") as write, patch.object(feed, "factory") as factory:
            revision = self.call()["revision"]
            for action in ("show_paste", "cancel_paste"):
                self.call(dict(action=action, revision=revision), 409)
            opened = self.call(dict(action="paste", revision=revision), 202)
            worker = feed.thread
            try:
                revision = opened["revision"]
                self.call(dict(action="show_paste", revision=revision, hwnd=99), 409)
                self.assertFalse(shown.is_set())
                restored = self.call(dict(action="show_paste", revision=revision), 202)
                self.assertTrue(shown.wait(2))
                self.assertIs(feed.thread, worker)
                self.assertEqual(restored["active"], "paste")
                self.call(dict(action="cancel_paste", revision=revision), 409)
                self.assertFalse(feed.cancel.is_set())
                self.call(dict(action="cancel_paste", revision=restored["revision"]), 202)
                self.assertTrue(feed.cancel.is_set())
            finally:
                feed.cancel.set()
                worker.join(3)
            done = self.call()
            self.assertFalse(done["busy"])
            self.assertTrue(done["registered"])
            self.call(dict(action="show_paste", revision=done["revision"]), 409)
            dialog.assert_called_once()
            write.assert_not_called()
            factory.assert_not_called()

    def test_read_only_demo_replay_conflict_and_reopen(self):
        paper = self.app.app.ledger.statement()
        self.assertIsNone(self.call()["report"])
        body = dict(action="demo", scenario="gap", symbols=["005930","000660"], risk=[],
                    capacity=2, wait_ms=2000, revision=0)
        self.call(body,202)
        self.app.feed.thread.join(timeout=3)
        state = self.call()
        self.assertEqual(state["report"]["stats"]["gaps"],1)
        self.assertEqual(state["report"]["last_seq"], 31)
        self.assertEqual(state["report"]["segments"], 1)
        self.assertEqual(sum(d["reason"] == "gap" for d in state["report"]["decisions"]), 2)
        self.assertFalse(state["live"]["order_enabled"] or state["storage"]["automatic_delete"])
        rid = state["recent"][0]["run_id"]
        self.call(body,409)
        self.call(dict(action="verify", revision=state["revision"], run_id=rid),202)
        self.app.feed.thread.join(timeout=3)
        self.assertTrue(self.call(route="/feed?run_id="+rid)["report"]["verified"])
        self.assertEqual(paper, self.app.app.ledger.statement())
        self.assertFalse(self.app.gateway.enabled)
        self.assertIsNone(self.app.gateway.db)

    def test_silent_subscription_survives_browser_disconnect_with_no_orders(self):
        feed = self.app.feed
        paper = self.app.app.ledger.statement()
        ready, calls = Event(), []

        class Silent:
            def authenticate(self):
                pass

            def stream(self, symbols, stop):
                calls.append(list(symbols))
                yield dict(kind="subscribed", collected="2026-12-18T09:00:00+09:00")
                ready.set()
                stop.wait(5)

        with patch.object(feed.vault, "exists", return_value=True), \
                patch.object(feed.vault, "read", return_value=()), patch.object(feed, "factory", Silent), \
                patch("app.argos_feed.now", return_value="2026-12-18T09:00:01+09:00"):
            self.call(dict(action="stream", symbols=["005930"], risk=[], capacity=1, wait_ms=2000, revision=0),202)
            self.assertTrue(ready.wait(3))
            # Each request above and below closes its loopback HTTP connection.
            active = self.call()
            self.assertTrue(active["live"]["subscribed"])
            self.assertIsNone(active["live"]["last_delay_ms"])
            self.assertIsNone(active["live"]["last_tick_at"])
            self.assertTrue(active["live"]["last_saved_at"])
            self.assertFalse(active["live"]["order_enabled"])
            self.assertEqual(self.call()["report"]["run_id"], active["report"]["run_id"])
            self.call(dict(action="stop", revision=active["revision"]),202)
            feed.thread.join(3)
            self.assertFalse(self.call()["live"]["subscribed"])
        self.assertEqual(calls, [["005930"]])
        self.assertEqual(paper, self.app.app.ledger.statement())
        self.assertFalse(self.app.gateway.enabled)
