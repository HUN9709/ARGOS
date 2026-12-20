"""Real loopback History.command and backup/restore, with a fake Kiwoom transport."""
from contextlib import closing
from copy import deepcopy
import sqlite3
from threading import Event
import unittest
from unittest.mock import patch

from argos_app import LocalApp
from app import argos_backup as backup, argos_history_kiwoom as api
from app.argos_history_store import parse_csv, snapshot_digest
from app.argos_keys import CredentialStore
from app.argos_scope import AppScope
if __package__:
    from . import test_history_http as local, test_history_kiwoom as broker
else:
    import test_history_http as local, test_history_kiwoom as broker


START = dict(symbols=[broker.SYMBOL], start=broker.DAY, end=broker.DAY,
             interval="1m", max_pages=1, confirmed=True)


class BulkApp(unittest.TestCase):
    # Share the existing local server fixture without inheriting its test suite.
    close = local.HistoryHTTP.close
    request = local.HistoryHTTP.request
    job = local.HistoryHTTP.job
    tearDown = local.HistoryHTTP.tearDown

    def setUp(self):
        self.enterContext(patch.object(CredentialStore, "exists", return_value=False))
        self.enterContext(patch.object(api.kiwoom, "_now", return_value=broker.NOW))
        self.enterContext(patch.object(api.kiwoom.KiwoomMock, "_pace"))
        self.http = self.enterContext(patch.object(api.kiwoom, "HTTPSConnection"))
        local.HistoryHTTP.setUp(self)
        self.attach()

    def attach(self):
        self.app.feed.client = api.kiwoom.KiwoomMock(broker.KEY, broker.SECRET)

    def backup_and_restart(self, stage_name, expected_chunks):
        path, scope = self.app.studio.path, self.app.scope
        self.close()
        saved = backup.create(scope)
        stage = self.path.parent/stage_name
        backup.recover(scope, saved["id"], stage)
        self.assertTrue(backup.verify_stage(scope, saved["id"], stage)["staged"])
        self.assertEqual(path.read_bytes(), (stage/path.name).read_bytes())
        with closing(sqlite3.connect((stage/path.name).as_uri()+"?mode=ro",uri=True)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM history_bulk_jobs").fetchone(), (1,))
            self.assertEqual(db.execute("SELECT count(*) FROM history_bulk_rows").fetchone(), (expected_chunks,))
        self.app = LocalApp(0, self.path)

    def test_pause_backup_restart_resume_export_and_restore_complete(self):
        before = deepcopy(self.app.app.account)
        rows = broker.session(1)
        first = broker.response(broker.chart(rows[:210]), key="private-continuation")
        self.http.return_value.getresponse.side_effect = [broker.response(broker.AUTH), first]
        state = self.job("bulk", **START)
        pending = state["last"]["job"]
        self.assertEqual((pending["status"], pending["rows"], pending["pages"]), ("paused", 210, 1))
        self.assertFalse(state["datasets"] or state["last"]["summary"])
        self.assertFalse(self.app.feed.backfill)
        self.request(local.EXPORT+pending["id"], expected=409)
        self.backup_and_restart("중지 복구 검증", 1)
        restored = self.request()
        self.assertEqual(restored["jobs"], [pending])
        self.assertFalse(restored["datasets"] or restored["last"])
        self.assertIsNone(self.app.feed.client)
        for changes in (dict(confirmed=False), dict(symbols=START["symbols"]), dict(parent=None)):
            body = dict(action="bulk", job_id=pending["id"], revision=restored["revision"],
                        confirmed=True, max_pages=1)
            self.request(body=dict(body, **changes), expected=409)
        self.assertEqual(self.http.call_count, 2)
        self.keys.assert_not_called()
        self.attach()
        self.http.return_value.getresponse.side_effect = [broker.response(broker.AUTH),
                                                        broker.response(broker.chart(rows))]
        state = self.job("bulk", job_id=pending["id"], confirmed=True, max_pages=1)
        self.assertEqual(self.http.call_count, 4)
        self.assertEqual(self.http.return_value.request.call_args.args[3]["next-key"], "")
        info = state["last"]["summary"]
        done = state["jobs"][0]
        self.assertEqual((done["status"], done["pages"], done["duplicates"]), ("complete",2,210))
        self.assertEqual((done["dataset_id"], info["count"]), (info["id"],390))
        self.assertTrue(info["coverage"]["complete"])
        raw = self.request(local.EXPORT+info["id"])
        self.assertEqual(snapshot_digest(parse_csv(raw.decode("utf-8-sig"))), info["digest"])
        self.assertEqual(self.app.app.account, before)
        for value in (broker.KEY, broker.SECRET, broker.TOKEN, "private-continuation"):
            self.assertNotIn(value, str(state)+str(restored))
            self.assertNotIn(value.encode(), self.app.studio.path.read_bytes())
        self.backup_and_restart("완료 복구 검증", 0)
        self.assertEqual(self.request()["datasets"], [info])
        self.assertEqual(self.request()["jobs"], [done])
        self.assertEqual(self.request(local.EXPORT+info["id"]), raw)
        self.assertEqual(self.http.call_count, 4)

    def test_permission_approval_and_feed_lock_rejected_before_any_call(self):
        body = dict(action="bulk", revision=0, **START)
        with patch.object(AppScope, "permits", side_effect=lambda purpose, op: purpose=="research"):
            self.request(body=body, expected=403)
        for change in (dict(confirmed=1), dict(confirmed=False), dict(order=True), dict(token="x"),
                       dict(revision=1), dict(max_pages=1001)):
            self.request(body=dict(body, **change), expected=409)
        with patch.object(self.app.feed, "active", "stream"):
            self.request(body=body, expected=409)
        self.assertFalse(self.request()["jobs"])
        self.http.assert_not_called()

    def test_concurrent_feed_and_second_history_blocked_cancel_stages_prior_page_only(self):
        entered, release = Event(), Event()
        def page(client, symbol, end, size, cursor, cancel):
            if not cursor:
                return [broker.bar("0902")], "continue"
            entered.set()
            if not release.wait(8):
                raise AssertionError
            return [broker.bar()], ""

        with patch.object(api, "_page", side_effect=page):
            try:
                started = self.request(body=dict(START, action="bulk", revision=0, max_pages=3), expected=202)
                self.assertTrue(entered.wait(5))
                self.assertTrue(self.app.feed.backfill)
                revision = started["revision"]
                self.request(body=dict(START, action="bulk", revision=revision), expected=409)
                self.request(body=dict(START, action="kiwoom", revision=revision), expected=409)
                feed = self.app.feed
                with self.assertRaisesRegex(ValueError, "기존 시세 작업"):
                    feed.command(self.app.app.account, dict(action="history", revision=feed.revision,
                                 symbols=START["symbols"], risk=[], capacity=1, wait_ms=0))
                self.request(body=dict(action="cancel", revision=revision), expected=202)
            finally:
                release.set()
            self.app.history.thread.join(8)
        state = self.request()
        self.assertFalse(self.app.feed.backfill or state["busy"] or state["error"] or state["datasets"])
        self.assertIn("중지", state["message"])
        self.assertEqual((state["jobs"][0]["status"], state["jobs"][0]["rows"]), ("paused",1))
        self.http.assert_not_called()

    def test_rate_error_is_not_retried_and_conflicts_do_not_publish_partial_data(self):
        first = broker.response(broker.chart([broker.bar("0901")]), key="continuation")
        self.http.return_value.getresponse.side_effect = [broker.response(broker.AUTH), first,
                                                        broker.response({},429)]
        state = self.job("bulk", failed=True, **dict(START,max_pages=3))
        self.assertFalse(state["datasets"] or self.app.feed.backfill)
        self.assertEqual(self.http.call_count, 3)
        pending = state["jobs"][0]
        self.assertEqual((pending["rows"], pending["pages"]), (1,1))
        conflict = broker.response(broker.chart([broker.bar("0901", trde_qty="1"),broker.bar()]))
        self.http.return_value.getresponse.side_effect = [conflict]
        retry = self.job("bulk", failed=True, job_id=pending["id"], confirmed=True, max_pages=1)
        self.assertIn("거래량", retry["error"])
        self.assertEqual(retry["jobs"], [pending])
        self.assertFalse(retry["datasets"] or self.app.feed.backfill)
        self.assertEqual(self.http.call_count, 4)


if __name__ == "__main__":
    unittest.main()
