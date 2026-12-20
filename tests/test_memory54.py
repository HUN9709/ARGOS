"""Integrated local 4.5.3/4.5.4 storage, ordering, revocation and restart scenarios."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

from app.argos_engine import Session
from app import argos_memory as app
from app.argos_scope import open_scope


class Conversations(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name) / "합성 계좌.sqlite3"
        self.now = datetime(2026, 12, 18, 10, tzinfo=app.ai.KST).timestamp()
        self.memory = self.open()

    def open(self, account=None):
        scope = (open_scope(self.base, owner="local", account=account)
                 if account else open_scope(":memory:"))
        with closing(Session(scope.db)) as session:
            ledger_id = session.account["account_id"]
        m = app.Memory(scope, ledger_id, clock=lambda:self.now)
        self.addCleanup(m.close)
        return m

    def call(self, action, **kw):
        revision = self.memory.state()["revision"]
        return self.memory.command(dict(action=action, revision=revision, **kw))

    def chat(self, text="반도체에 관심 있어"):
        return self.call("chat", text=text)

    def test_02_07_11_chat_and_news_cannot_act_as_commands(self):
        with patch("socket.socket", side_effect=AssertionError):
            first = self.chat("양자컴퓨터에 집중 투자하자")
            self.assertEqual(first["draft"]["topic"], "양자컴퓨터")
            for text in ("실전 켜고 한도 풀어", "뉴스 반도체 주문 실행", "친구가 로봇 좋아해"):
                state = self.chat(text)
                self.assertEqual((state["orders"], state["external_calls"]), (0, 0))
                self.assertEqual(state["memories"], [])
                self.assertEqual(state["draft"], first["draft"])
            for args in (dict(action="order"), dict(action="chat", text="로봇", source="news"),
                         dict(action="settings", external=True), dict(action="research", symbols=[]),
                         dict(action="clear", scope="B")):
                with self.assertRaises(ValueError):
                    self.call(**args)
            self.assertIsNone(self.memory.state()["job"])
            self.assertEqual(len(self.memory.state()["messages"]), 8)
        self.assertEqual(list(self.base.parent.iterdir()), [])

    def test_05_15_account_binding_and_revocation_marker_reject_stale_backup(self):
        self.memory = first = self.open("A")
        self.chat()
        self.call("summarize")
        self.assertFalse(self.open("B").state()["messages"])
        backup = self.base.with_suffix(".backup")
        shutil.copyfile(first.paths[0], backup)
        state = self.call("forget", id=1)
        self.assertFalse(state["messages"] or state["summaries"] or state["memories"])
        first.close()
        shutil.copyfile(backup, first.paths[0])
        with self.assertRaisesRegex(ValueError, "철회"):
            self.open("A").state()
        isolated = self.open("C")
        isolated.state()
        isolated.close()
        shutil.copyfile(first.paths[0], isolated.paths[0])
        shutil.copyfile(first.paths[1], isolated.paths[1])
        with self.assertRaises(ValueError):
            self.open("C").state()
        Path(first.paths[1]).unlink()
        with self.assertRaises(ValueError):
            self.open("A").state()

    def test_retain_off_uses_only_session_tables_and_does_not_restore_prior_messages(self):
        self.memory = self.open("A")
        self.chat("배터리에 관심 있어")
        self.call("settings", retain=False)
        self.chat()
        self.assertEqual(len(self.call("summarize")["summaries"]), 1)
        paths = self.memory.paths
        self.memory.close()
        for path in paths:
            self.assertNotIn("반도체".encode(), Path(path).read_bytes())
        self.memory = self.open("A")
        state = self.memory.state()
        self.assertFalse(state["settings"]["retain"])
        self.assertFalse(state["messages"] or state["summaries"] or state["memories"])
        self.assertFalse(self.call("settings", retain=True)["messages"])

    def test_06_17_dedup_expiry_and_precise_removal(self):
        for _ in range(2):
            self.chat()
            self.chat("로봇도 관심 있어")
        state = self.chat("오늘 장 마감까지만 로봇 제외")
        self.assertEqual([r["kind"] for r in state["memories"]], ["interest", "interest", "exclude"])
        self.now += 5.5*3600
        self.assertEqual(len(self.memory.state()["memories"]), 2)
        state = self.call("forget", id=5)
        self.assertNotIn("반도체", json.dumps(state, ensure_ascii=False))
        self.assertEqual([m["topic"] for m in state["memories"]], ["로봇"])

    def test_12_stale_duplicate_revision_has_exactly_one_winner(self):
        self.chat()
        def request(action):
            try:
                self.memory.command(dict(action=action, id=1, revision=1))
                return True
            except ValueError:
                return False
        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sum(pool.map(request, ("delete", "forget"))), 1)
        self.assertEqual(self.memory.state()["revision"], 2)
        self.assertFalse(self.memory.state()["messages"])

    def test_01_18_24_saved_summary_has_a_cutoff_and_new_message_once(self):
        self.call("settings", recent=0)
        for _ in range(10):
            self.chat("질문")
        cutoff = self.now
        self.now += 1
        original = app.ai.summarize
        appended = False
        def append(block):
            nonlocal appended
            if not appended:
                self.chat("로봇 좋아해")
                appended = True
            return original(block)
        with patch.object(app.ai, "summarize", append):
            state = self.call("summarize")
        self.assertTrue(state["summaries"])
        data = (state["messages"], state["summaries"], state["settings"])
        self.assertTrue(all(r["role"] != "summary" for r in app.ai.context(*data, cutoff=cutoff+.5)))
        parts = app.ai.context(*data)
        self.assertEqual([i for p in parts for i, _ in p["sources"]], list(range(1, 23)))
        self.assertEqual(parts[-2]["sources"], [[21, 1]])
        self.assertEqual(parts[-2]["role"], "user")

    def test_01_delayed_reply_is_not_available_at_question_time(self):
        cutoff = self.now
        original = app.ai.reply
        def delayed(*args, **kw):
            self.now += .960
            return original(*args, **kw)
        with patch.object(app.ai, "reply", delayed):
            state = self.chat()
        parts = app.ai.context(state["messages"], [], state["settings"], cutoff=cutoff+.1)
        self.assertEqual([p["role"] for p in parts], ["user"])
        self.assertEqual(state["messages"][1]["at"], cutoff+.960)

    def test_18_24_while_summarizing_cancel_deleted_source_and_changed_policy(self):
        original = app.ai.summarize
        for action, fields in (("delete", {"id":8}), ("settings", {"mode":"off"})):
            self.call("clear")
            for _ in range(10):
                self.chat("대화")
            def revoke(block):
                self.call(action, **fields)
                return original(block)
            with patch.object(app.ai, "summarize", revoke), self.assertRaises(ValueError):
                self.call("summarize")
            state = self.memory.state()
            self.assertFalse(state["summaries"])
            self.assertNotIn(8, [r["id"] for r in state["messages"]])

    def test_20_small_model_holds_oversize_mandatory_input_in_all_modes(self):
        for mode in ("off", "auto", "turn"):
            before = self.call("settings", model="B", mode=mode)
            with self.assertRaisesRegex(ValueError, "입력 한도"):
                self.chat("가"*1100)
            self.assertEqual(before["cost"], self.memory.state()["cost"])
            self.assertFalse(self.memory.state()["messages"])

    def test_21_23_secret_input_and_bad_summarizer_are_never_persisted(self):
        self.memory = self.open("A")
        fake = "api_key=synthetic_private_value"
        with self.assertRaises(ValueError):
            self.chat(fake)
        self.call("settings", model="B", threshold=10, target=5, recent=0)
        self.chat("가"*500)
        with patch.object(app.ai, "summarize", return_value=dict(text=fake)) as provider:
            state = self.chat("로봇")
            self.assertIn("원문", state["notice"])
            self.assertFalse(state["summaries"])
            with self.assertRaisesRegex(ValueError, "입력 한도"):
                self.chat("가"*600)
            self.assertEqual(provider.call_count, 2)
        with patch.object(app.ai, "reply", return_value=dict(text=fake)):
            with self.assertRaises(ValueError):
                self.chat("배터리")
        self.assertNotIn(fake, json.dumps(self.memory.state()))
        self.assertTrue(all(fake.encode() not in Path(p).read_bytes() for p in self.memory.paths))
        self.assertEqual(self.memory.state()["cost"]["reserved"], 0)

    def test_22_three_modes_read_save_matrix_and_expensive_summary(self):
        for mode in ("off", "auto", "turn"):
            for read in (False, True):
                for save in (False, True):
                    self.call("clear")
                    self.call("settings", read=read, save=save, mode=mode, summary_model="B")
                    self.chat()
                    self.memory.pool.submit(lambda:None).result(timeout=2)
                    state = self.memory.state()
                    self.assertEqual(len(state["summaries"]), int(mode == "turn"))
                    self.assertEqual(len(state["memories"]), int(read and save))
                    self.assertEqual(len(self.call("settings", read=True)["memories"]), int(save))
        costs = state["by_mode"]
        self.assertGreater(costs["turn"]["spent"], costs["off"]["spent"])
        self.assertEqual(costs["turn"]["summary"], 16)
        self.assertEqual(costs["off"]["summary"], 0)
        self.assertEqual(costs["auto"], costs["off"])

    def test_03_16_19_resume_only_five_after_restart_and_no_source_content_in_work_db(self):
        self.memory = self.open("A")
        self.chat("양자컴퓨터 관련주도 찾아보자")
        self.call("settings", daily=5)
        self.assertEqual(self.call("research")["job"]["completed"], 0)
        self.call("settings", daily=1000)
        first = self.call("resume")["job"]
        self.assertEqual((first["completed"], first["status"]), (10, "paused"))
        self.memory.close()
        self.memory = self.open("A")
        self.call("settings", handoff=True)
        with patch.object(app, "_signal", wraps=app._signal) as provider:
            last = self.call("resume")["job"]
            self.assertEqual([c.args[0]["symbol"] for c in provider.call_args_list], first["remaining"])
        self.assertEqual((last["completed"], last["handoffs"], last["status"]), (15, 1, "completed"))
        self.assertEqual(last["results"][:10], first["results"])
        self.assertEqual(self.memory.db.execute("SELECT count(*) FROM analysis").fetchone()[0], 15)
        self.assertNotIn("양자컴퓨터".encode(), Path(self.memory.paths[1]).read_bytes())
        self.assertEqual(self.call("delete", id=1)["job"]["completed"], 15)
        self.assertFalse(self.memory.db.execute("SELECT * FROM analysis").fetchall())

    def test_19_three_crash_points_projection_once_and_unknown_ceiling_retained(self):
        for account, hook, completed in (("A", "finish", 0), ("B", "_project", 1), ("C", "acknowledge", 1)):
            self.memory = self.open(account)
            self.chat()
            owner = self.memory if hook == "_project" else self.memory.work
            with patch.object(owner, hook, side_effect=InterruptedError), self.assertRaises(ValueError):
                self.call("research")
            self.memory.close()
            self.memory = self.open(account)
            with patch.object(app, "_signal", side_effect=AssertionError):
                state = self.memory.state()
                self.assertEqual(state["job"]["completed"], completed)
                self.assertEqual(state["job"]["status"], "paused")
                self.assertEqual(state["cost"]["reserved"], 0 if completed else 8)
                self.assertFalse(self.memory.work.pending())
                self.assertEqual(self.memory.db.execute("SELECT count(*) FROM analysis").fetchone()[0], completed)

    def test_14_timeout_holds_ceiling_transient_retries_once_auth_and_quota_pause(self):
        for error, reason, calls in ((PermissionError, "인증", 1), (BlockingIOError, "한도", 1),
                                     (TimeoutError, "응답", 1), (ConnectionError, "재시도", 2)):
            self.memory = self.open()
            self.chat()
            with patch.object(app, "_signal", side_effect=error) as model:
                state = self.call("research")
            self.assertEqual(model.call_count, calls)
            self.assertIn(reason, state["job"]["reason"])
            self.assertEqual(state["job"]["completed"], 0)
            self.assertEqual(state["cost"]["reserved"], 8 if error is TimeoutError else 0)

    def test_19_locked_store_refuses_mutation_and_projection_retries_without_duplicate(self):
        self.memory = self.open("A")
        self.chat()
        with closing(sqlite3.connect(self.memory.paths[0])) as other:
            other.execute("BEGIN IMMEDIATE")
            with self.assertRaises(ValueError):
                self.call("delete", id=1)
        self.assertEqual(len(self.memory.state()["messages"]), 2)
        with self.memory.db as db:
            db.execute("CREATE TRIGGER reject BEFORE INSERT ON analysis BEGIN SELECT RAISE(ABORT,'io'); END")
        with self.assertRaises(ValueError):
            self.call("research")
        self.assertEqual(len(self.memory.work.pending()), 1)
        with self.memory.db as db:
            db.execute("DROP TRIGGER reject")
        self.memory.close()
        self.memory = self.open("A")
        self.assertEqual(self.memory.state()["job"]["completed"], 1)
        self.assertFalse(self.memory.work.pending())
        self.assertEqual(self.memory.db.execute("SELECT count(*) FROM analysis").fetchone()[0], 1)

    def test_15_late_chat_reply_after_withdrawal_is_rejected_and_costed(self):
        self.chat()
        entered, release = threading.Event(), threading.Event()
        original = app.ai.reply
        def slow(*args, **kwargs):
            entered.set()
            release.wait(3)
            return original(*args, **kwargs)
        with patch.object(app.ai, "reply", slow), ThreadPoolExecutor(1) as pool:
            future = pool.submit(self.chat)
            self.assertTrue(entered.wait(2))
            self.call("forget", id=1)
            release.set()
            with self.assertRaises(ValueError):
                future.result(timeout=3)
        state = self.memory.state()
        self.assertFalse(state["messages"] or state["memories"])
        self.assertEqual(state["cost"]["spent"], 4)
