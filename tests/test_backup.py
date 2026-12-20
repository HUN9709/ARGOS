"""Automated and manual snapshots. All files and profile data are temporary synthetic fixtures."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from app import argos_backup as backup
from argos_app import LocalApp
from app.argos_engine import Session
from app.argos_keys import CredentialStore
from app.argos_memory import Memory
from argos_replay import replay
from app.argos_scope import open_scope


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory()))
        self.db = self.base / "모의.sqlite3"
        self.scope = open_scope(self.db)
        self.stage = self.base / "복구"
        with closing(Session(self.db)) as paper:
            self.ledger_id = paper.account["account_id"]
        self.enterContext(patch.object(CredentialStore, "read", side_effect=AssertionError("no key access")))

    def memory(self, action="chat", **options):
        with closing(Memory(self.scope, self.ledger_id)) as mem:
            mem.command(dict(action=action, revision=mem.state()["revision"], **options))

    def test_desktop_shutdown_10_databases_and_alias_round_trip_no_secret_files(self):
        for options in ({}, dict(owner="team", account="alpha")):
            with self.subTest(options=options):
                out = self.base / ("별칭" if options else "기본")
                with LocalApp(0, self.db, auto_backup=True, **options) as app:
                    scope = app.scope
                    self.assertEqual(scope, backup.profile(self.db, **options))
                    app.app.command("paper", app.app.revision)
                    app.app.command("buy", app.app.revision, symbol="005930", qty=1, staged=True)
                    app.memory.command(dict(action="chat", revision=0, text="반도체에 관심 있어"))
                    app.gateway._open()
                    app.observation.command(app.account_view(), dict(action="demo", scenario="normal", revision=0))
                    app.observation.thread.join(15)
                    self.assertFalse(app.observation.error or app.observation.thread.is_alive())
                    app.diagnostics._record(dict(run_id="b"*32), b"{}")
                    app.comparisons.request()
                    app.lab._write("test", failure="synthetic")
                    replay(db=scope.db)
                    sibling = Path(str(scope.db) + ".appkey.txt")
                    sibling.write_text("do-not-copy", encoding="utf8")
                    app.app.exiting = True
                    app.run(False)
                status = backup.status(scope)
                self.assertEqual((status["status"], status["count"]), ("saved", 1))
                name = status["latest"]
                row = backup.verify(scope, name)
                self.assertEqual(row["files"], 10)
                original = {path.name: path.read_bytes() for path, _ in backup._sources(scope).values()}
                backup.recover(scope, name, out)
                restored = backup.verify_stage(scope, name, out)
                self.assertEqual(restored["bytes"], row["bytes"])
                self.assertEqual({p.name: p.read_bytes() for p in out.rglob("*") if p.is_file()}, original)
                self.assertEqual({p.name: p.read_bytes() for p, _ in backup._sources(scope).values()}, original)
                manifest = (backup._root(scope)/name/"manifest.json").read_text("ascii")
                for secret in (str(self.base), "do-not-copy", "반도체", self.ledger_id):
                    self.assertNotIn(secret, manifest + json.dumps(status))
                self.assertFalse(list(out.rglob("*.txt")))
                self.assertEqual(backup.automatic(scope)["status"], "unchanged")
                with closing(Session(scope.db)) as reopened:
                    state = reopened.state()
                    self.assertEqual((state["mode"], state["reserved"]), ("off", 90_000))

    def test_none_temporary_or_disabled_does_not_write(self):
        names = set(self.base.iterdir())
        self.assertEqual(backup.automatic(open_scope(":memory:"))["status"], "temporary")
        self.assertEqual(backup.automatic(self.scope, enabled=False)["status"], "disabled")
        self.assertEqual(names, set(self.base.iterdir()))

    def test_automatic_rotation_only_discards_old_verified_automatic_copies(self):
        manual = backup.create(self.scope)
        with patch.object(backup, "KEEP_AUTO", 2):
            for _ in range(4):
                with closing(Session(self.db)) as paper:
                    paper.command("cash", paper.revision, amount=1)
                self.assertEqual(backup.automatic(self.scope)["status"], "saved")
        self.assertEqual(len(backup.catalog(self.scope)), 3)
        self.assertFalse(backup.verify(self.scope, manual["id"])["auto"])

    def test_bad_payload_and_forged_manifest_paths_rejected_before_publish(self):
        name = backup.create(self.scope)["id"]
        folder = backup._root(self.scope) / name
        ledger = folder / "ledger.sqlite3"
        data = ledger.read_bytes()
        ledger.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
        with self.assertRaises(backup.BackupError):
            backup.recover(self.scope, name, self.stage)
        self.assertFalse(self.stage.exists())
        ledger.write_bytes(data)
        meta = folder / "manifest.json"
        info = json.loads(meta.read_bytes())
        info["files"]["../../outside"] = info["files"]["ledger"]
        raw = backup._encode(info)
        meta.write_bytes(raw)
        with self.assertRaises(backup.BackupError):
            backup.verify(self.scope, name)
        forged = hashlib.sha256(raw).hexdigest()
        folder.rename(folder.parent / forged)
        with self.assertRaises(backup.BackupError):
            backup.verify(self.scope, forged)
        for bad in ("..", "0"*64 + "/file", "c:" + "a"*64, "a"*63):
            with self.assertRaises(backup.BackupError):
                backup.verify(self.scope, bad)
        self.assertEqual(backup.status(self.scope)["status"], "failed")

    def test_missing_source_recovery_and_no_overwrite_or_mixed_stage(self):
        name = backup.create(self.scope)["id"]
        before = self.db.read_bytes()
        self.db.unlink()
        scope = backup.profile(self.db)
        with self.assertRaises(backup.BackupError):
            backup.recover(scope, name, self.db)
        backup.recover(scope, name, self.stage)
        self.assertFalse(self.db.exists())
        self.assertEqual((self.stage / self.db.name).read_bytes(), before)
        with self.assertRaises(backup.BackupError):
            backup.recover(scope, name, self.stage)
        (self.stage / "other.sqlite3").write_text("unrelated", encoding="utf8")
        with self.assertRaises(backup.BackupError):
            backup.verify_stage(scope, name, self.stage)
        self.assertEqual((self.stage / "other.sqlite3").read_bytes(), b"unrelated")

    def test_revoked_pair_does_not_return_and_ledger_only_recovery_is_explicit(self):
        self.memory(text="양자컴퓨터에 관심 있어")
        name = backup.create(self.scope)["id"]
        self.memory("clear")
        with self.assertRaisesRegex(backup.BackupError, "철회"):
            backup.recover(self.scope, name, self.stage)
        self.assertFalse(self.stage.exists())
        result = backup.recover(self.scope, name, self.stage, without_memory=True)
        self.assertEqual(result["files"], 1)
        self.assertTrue(backup.verify_stage(self.scope, name, self.stage, without_memory=True)["staged"])
        self.assertEqual([p.name for p in self.stage.iterdir()], [self.db.name])
        with self.assertRaises(backup.BackupError):
            backup.verify_stage(self.scope, name, self.stage)

    def test_newer_snapshot_witnesses_revocation_after_both_live_files_rolled_back(self):
        self.memory(text="양자컴퓨터에 관심 있어")
        old = backup.create(self.scope)["id"]
        self.memory("clear")
        new = backup.create(self.scope)["id"]
        for kind in ("memory", "work"):
            shutil.copyfile(backup._root(self.scope) / old / (kind + ".sqlite3"),
                            Path(str(self.db) + "." + kind + ".sqlite3"))
        self.assertEqual(backup.verify(self.scope, new)["id"], new)
        with self.assertRaisesRegex(backup.BackupError, "후속 백업"):
            backup.recover(self.scope, old, self.stage)
        self.assertFalse(self.stage.exists())

    def test_one_damaged_backup_never_hides_other_points_or_gets_silently_removed(self):
        good = backup.create(self.scope)["id"]
        old = backup.automatic(self.scope)["latest"]
        damaged = backup._root(self.scope) / old / "ledger.sqlite3"
        damaged.write_bytes(b"broken")
        status = backup.automatic(self.scope)
        self.assertEqual((status["status"], status["count"]), ("failed", 2))
        self.assertEqual(backup.verify(self.scope, good)["id"], good)
        self.assertEqual(backup.verify(self.scope, status["latest"])["files"], 1)
        self.assertEqual(damaged.read_bytes(), b"broken")

    def test_lone_work_db_and_mismatched_pair_refused(self):
        self.memory(text="반도체에 관심 있어")
        work = Path(str(self.db) + ".work.sqlite3")
        with closing(sqlite3.connect(work)) as db, db:
            db.execute("UPDATE marker SET epoch='different'")
        self.assertEqual(backup.automatic(self.scope)["status"], "failed")
        work.unlink()
        self.assertEqual(backup.automatic(self.scope)["status"], "failed")
        self.assertEqual(backup.catalog(self.scope), [])

    def test_profile_confusion_and_copied_archive_are_rejected(self):
        a = open_scope(self.db, owner="alice", account="one")
        b = open_scope(self.db, owner="alice", account="two")
        replay(db=a.db)
        name = backup.create(a)["id"]
        shutil.copytree(backup._root(a) / name, backup._root(b, create=True) / name)
        with self.assertRaises(backup.BackupError):
            backup.verify(b, name)
        shutil.copyfile(str(a.db) + ".replay.sqlite3", str(b.db) + ".replay.sqlite3")
        with self.assertRaises(backup.BackupError):
            backup.create(b)

    def test_partial_write_and_space_failure_never_expose_incomplete_results(self):
        previous = backup.create(self.scope)["id"]
        original = self.db.read_bytes()
        with patch.object(backup.shutil, "copyfileobj", side_effect=OSError):
            self.assertEqual(backup.automatic(self.scope)["status"], "failed")
            with self.assertRaises(OSError):
                backup.recover(self.scope, previous, self.stage)
        with patch.object(backup, "RESERVE", 2**63):
            self.assertEqual(backup.automatic(self.scope)["status"], "full")
        self.assertEqual(backup.verify(self.scope, previous)["id"], previous)
        self.assertEqual(self.db.read_bytes(), original)
        self.assertFalse(self.stage.exists() or list(self.base.rglob(".pending-*")))

    def test_corrupt_ledger_activity_rejected_even_when_sqlite_is_healthy(self):
        with closing(Session(self.db)) as app:
            app.command("cash", app.revision, amount=5)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("DELETE FROM paper_activity WHERE version IS NOT NULL")
        self.assertEqual(backup.automatic(self.scope)["status"], "failed")
        self.assertFalse(backup.catalog(self.scope))

    def test_busy_and_hardlinked_archive_fail_closed(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("BEGIN EXCLUSIVE")
            self.assertEqual(backup.automatic(self.scope)["status"], "failed")
        hardlink = self.base / "linked.sqlite3"
        hardlink.hardlink_to(self.db)
        self.assertEqual(backup.automatic(self.scope)["status"], "failed")
        self.assertFalse(backup.catalog(self.scope))

    def test_cli_round_trip_and_redacted_error(self):
        command = [sys.executable, "-B", str(Path(__file__).resolve().parents[1] / "tools" / "backup.py"),
                   "--db", str(self.db)]

        def run(*args):
            result = subprocess.run(command + list(args), timeout=20, capture_output=True, check=True)
            self.assertNotIn(self.ledger_id.encode(), result.stdout)
            return json.loads(result.stdout)

        name = run("create")["id"]
        self.assertEqual(run("list")[0]["id"], name)
        self.assertEqual(run("verify", name)["files"], 1)
        self.assertTrue(run("recover", name, "--into", str(self.stage))["staged"])
        self.assertTrue(run("verify-stage", name, "--into", str(self.stage))["staged"])
        result = subprocess.run(command + ["verify", "private-value"], timeout=20, capture_output=True)
        self.assertEqual(result.returncode, 1)
        self.assertNotIn(b"private-value", result.stderr)
        self.assertNotIn(b"Traceback", result.stderr)
