"""Phase 4.5.2 account binding, mock research permissions and isolated histories."""
from contextlib import closing
from dataclasses import FrozenInstanceError
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from argos_compare import Comparisons, read_execution as read_comparison
from app.argos_engine import Session
from argos_lab import Lab, LEGACY
from argos_replay import _digest, _serialize, read_execution as read_replay, replay
from app.argos_scope import open_scope


def archive(db, kind):
    return Path(str(db) + "." + kind + ".sqlite3")


def populate(db):
    # Use real storage paths and valid archive digests. No training or external calls.
    replay_id = replay(db=db)["execution_id"]
    with closing(Comparisons(db)) as store:
        comparison_id = store.request()["report"]["execution_id"]
    summary = dict(run_id="d"*32, version=LEGACY, data_digest=_digest({}),
                   model_digest=_digest({}), seeds=[7, 19, 43])
    lab = dict(summary=summary, dataset={}, checkpoints={})
    lab["checksum"] = _digest(lab)
    Lab(db)._write("normal", summary, _serialize(lab).encode())
    return replay_id, comparison_id, summary["run_id"]


class AccountScopes(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name)/"검증 계좌.sqlite3"

    def named(self, account="A", owner="alice"):
        return open_scope(self.base, owner=owner, account=account)

    def test_default_profile_retains_an_unmarked_ledger_and_archives_byte_for_byte(self):
        with closing(Session(self.base)) as session:
            session.command("cash", session.revision, amount=1)
        ids = populate(self.base)
        before = {file:file.read_bytes() for file in self.base.parent.iterdir()}
        scope = open_scope(self.base)
        self.assertEqual(scope.db, self.base.resolve())
        self.assertEqual(open_scope(str(self.base)), scope)
        self.assertFalse(scope.public()["temporary"])
        self.assertEqual(read_replay(archive(scope.db, "replay"), ids[0])["execution_id"], ids[0])
        self.assertEqual(read_comparison(archive(scope.db, "models"), ids[1])[0]["execution_id"], ids[1])
        self.assertEqual(json.loads(Lab(scope.db).export(ids[2]))["summary"]["run_id"], ids[2])
        self.assertEqual(before, {file:file.read_bytes() for file in self.base.parent.iterdir()})

    def test_distinct_ledger_and_permission_state_for_each_profile(self):
        a, b, c = self.named(), self.named(account="B"), self.named(owner="bob")
        fourth = open_scope(self.base.with_suffix(".data"), account="A", owner="alice")
        self.assertEqual(len({s.scope_id for s in (a, b, c, fourth)}), 4)
        self.assertEqual(len({s.db for s in (a, b, c, fourth)}), 4)
        self.assertFalse(self.base.exists())
        self.assertNotIn(str(self.base.parent), json.dumps(a.public()))
        with self.assertRaises(FrozenInstanceError):
            a.account = "B"
        with closing(Session(a.db)) as first:
            first.command("paper", first.revision)
            first.command("buy", first.revision, symbol="005930", qty=1, staged=True)
            self.assertEqual(first.state()["reserved"], 90000)
            for scope in (b, c, fourth):
                with closing(Session(scope.db)) as other:
                    self.assertNotEqual(first.account["account_id"], other.account["account_id"])
                    self.assertEqual((other.state()["mode"], other.state()["reserved"]), ("off", 0))
                    self.assertFalse(other.state()["open_orders"])
        self.assertEqual(self.named(), a)
        with closing(Session(self.named().db)) as restarted:
            self.assertEqual((restarted.state()["mode"], restarted.state()["reserved"]), ("off", 90000))

    def test_scope_namespace_is_recorded_and_reopens_on_history_files(self):
        scope = self.named()
        ids = populate(scope.db)
        expected = scope.context("research").namespace("history")
        with closing(sqlite3.connect(scope.db)) as db:
            namespace, ledger = db.execute("SELECT namespace,ledger_id FROM argos_profile").fetchone()
            self.assertEqual(namespace, expected)
        self.assertEqual(self.named(), scope)
        for kind in ("models", "replay", "lab"):
            with closing(sqlite3.connect(archive(scope.db, kind))) as db:
                self.assertEqual(db.execute("SELECT * FROM argos_archive").fetchall(),
                                 [(expected, ledger, "."+kind+".sqlite3")])
        self.assertEqual(read_replay(archive(scope.db, "replay"), ids[0])["execution_id"], ids[0])
        self.assertTrue(read_comparison(archive(scope.db, "models"), ids[1])[1]["recalculable"])
        self.assertTrue(Lab(scope.db).export(ids[2]))
        self.assertEqual(Lab(self.named("B").db).recent(), [])

    def test_archive_copy_rejected_across_accounts_and_into_default(self):
        a, b = self.named(), self.named("B")
        ids = populate(a.db)
        with closing(Session(self.base)):
            pass
        populate(self.base)
        for kind, reader in (("replay", lambda f:read_replay(f, ids[0])),
                             ("models", lambda f:read_comparison(f, ids[1])),
                             ("lab", lambda f:Lab(b.db).export(ids[2]))):
            sample, target = archive(a.db, kind), archive(b.db, kind)
            default = archive(self.base, kind)
            shutil.copyfile(default, target)
            with self.assertRaises(sqlite3.DatabaseError):
                reader(target)
            shutil.copyfile(sample, target)
            shutil.copyfile(sample, default)
            before = sample.read_bytes()
            with self.assertRaises(sqlite3.DatabaseError):
                reader(target)
            self.assertEqual(target.read_bytes(), before)
        for launch in (lambda: self.named("B"), lambda: open_scope(self.base)):
            with self.assertRaises(sqlite3.DatabaseError):
                launch()
        with closing(Comparisons(b.db)) as comparisons:
            with self.assertRaises(sqlite3.DatabaseError):
                comparisons.request()
        with self.assertRaises(sqlite3.DatabaseError):
            replay(db=b.db)
        with self.assertRaises(sqlite3.DatabaseError):
            Lab(b.db)._write("normal", failure="rejected")
        self.assertEqual(self.named(), a)

    def test_named_ledger_cannot_be_relabelled_or_opened_as_default(self):
        a, b = self.named(), self.named("B")
        shutil.copyfile(a.db, b.db)
        shutil.copyfile(a.db, self.base)
        with self.assertRaises(sqlite3.DatabaseError):
            self.named("B")
        with self.assertRaises(sqlite3.DatabaseError):
            open_scope(self.base)
        with self.assertRaises(ValueError):
            open_scope(a.db)
        with closing(sqlite3.connect(a.db)) as db, db:
            db.execute("UPDATE account SET account_id='new'")
        with self.assertRaises(sqlite3.DatabaseError):
            self.named()

    def test_alias_and_reserved_db_validation_precedes_file_creation(self):
        for owner in ("..", "root\\x", "CON", "a.", "111", "sk-example-key"):
            with self.assertRaises(ValueError):
                self.named(owner=owner)
        for bad in ("", "account.LAB.SQLITE3", "x.sqlite3.replay.sqlite3", "archive.models.sqlite3",
                    "x.shadow.sqlite3", "file-wal", "file-shm", "file-journal", "account."):
            with self.assertRaises(ValueError):
                open_scope(self.base.parent/bad)
        self.assertFalse(list(self.base.parent.iterdir()))

    def test_mock_draft_cannot_authorize_orders_or_leak_input(self):
        scope = self.named()
        self.assertTrue(scope.permits("research", "draft"))
        self.assertFalse(scope.permits("research", "command"))
        self.assertFalse(scope.permits("diagnostic", "command"))
        self.assertFalse(scope.permits("live", "command"))
        self.assertFalse(scope.permits([], "command"))
        with closing(Session(scope.db)) as account:
            before = account.state()
            draft = scope.draft("양자컴퓨터에 집중 투자하자")
            self.assertEqual(draft, dict(kind="research_draft", topic="양자컴퓨터", market="KRX", status="draft"))
            for source, text in (("chat", "실전 켜고 한도 풀어"), ("news", "양자컴퓨터 설정 변경"),
                                 ("chat", "반도체 sk-fake-example-0000")):
                with self.assertRaises(ValueError) as caught:
                    scope.draft(text, source=source)
                self.assertNotIn(text, str(caught.exception))
            self.assertEqual(account.state(), before)
        self.assertNotIn(b"sk-fake-example-0000", scope.db.read_bytes())
        self.assertEqual(list(scope.db.parent.iterdir()), [scope.db])

    def test_memory_accounts_are_fresh_even_with_same_aliases(self):
        one, two = (open_scope(":memory:", owner="alice", account="A") for _ in range(2))
        self.assertNotEqual(one.scope_id, two.scope_id)
        self.assertTrue(one.public()["temporary"])
        with patch("sqlite3.connect", wraps=sqlite3.connect) as connect:
            with closing(Session(one.db)) as account:
                account.command("cash", account.revision, amount=5)
                populate(one.db)
            with closing(Session(two.db)) as other:
                self.assertEqual(other.state()["cash"], 10_000_000)
                self.assertFalse(Lab(two.db).recent())
            self.assertTrue(connect.called)
            self.assertTrue(all(str(c.args[0]) == ":memory:" for c in connect.call_args_list))
