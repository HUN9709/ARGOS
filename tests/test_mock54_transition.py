"""Previous failed exercise remains intact. All account fixtures and signals are synthetic."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from app import argos_mock54 as m
from app.argos_mock_balance import Balance
from app.argos_scope import open_scope

if __package__:
    from . import test_mock54_session as fixture
else:
    import test_mock54_session as fixture


class TransitionTests(unittest.TestCase):
    def setUp(self):
        location = self.enterContext(TemporaryDirectory())
        self.scope = open_scope(Path(location)/"ledger.db")
        self.enterContext(patch.object(m, "now", return_value=fixture.AT))
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError))
        self.book = m.Book(self.scope, "ledger")
        self.before = m.balance(dict(fixture.BEFORE, account="old"))
        self.old = dict(rev=0, status="partial", before=self.before, after=self.before,
                        run_id="a"*32, reserved=0, filled=0, rejection_checked=True, orders=[
                            dict(request_id="one", status="rejected", operation="submit",
                                 filled=0, qty=1, order_id=None)])
        self.book.save(self.old)
        self.old["orders"][0]["run_id"] = self.old["run_id"]
        self.old.update(status="stopped", rejection_checked=False, run_id="b"*32)
        self.book.save(self.old)
        self.wire = Mock()
        self.wire.query.return_value = fixture.BEFORE.copy()
        self.wire.account.return_value = fixture.BEFORE["account"]
        self.wire.cash_capacity.return_value = 4
        self.wire.quote.return_value = fixture.QUOTE
        self.pair = ("test-key", "test-secret")
        self.tag = m.credential_tag(self.pair)
        feed = SimpleNamespace(vault=Mock(), active="idle")
        feed.vault.read.return_value = self.pair
        feed.vault.exists.return_value = True
        self.server = SimpleNamespace(scope=self.scope, app=SimpleNamespace(account=dict(account_id="ledger")),
                                      feed=feed, enqueue=Mock())

    def switch(self):
        return m.inspect_replacement(self.book, self.wire, "1234", self.tag)

    def test_append_once_preserves_old_ledger_and_rejects_concurrent_use(self):
        with self.book.connect() as db:
            rows = db.execute("select * from journal order by rev").fetchall()
        new = self.switch()
        self.wire.account.assert_called_once_with(expected_suffix="1234")
        self.assertEqual((new["transition"], new["rev"], new["orders"]), (2, 3, []))
        with self.book.connect() as db:
            self.assertEqual(rows, db.execute("select * from journal where rev<3 order by rev").fetchall())
        self.assertFalse(m.unused_resting_leg(new))
        with self.assertRaises(m.Halt):
            self.switch()
        with self.assertRaises(m.Halt):
            self.book.save(self.old)
        self.assertNotIn(new["session"], str(m.public(new)))
        self.assertNotIn(self.tag, str(m.public(new)))
        self.wire.send.assert_not_called()

    def test_reject_mismatch_history_exposure_and_out_of_window(self):
        for change in (dict(pending=[{}]), dict(history=[{}]), dict(account="old"),
                       dict(held=1), dict(available=1)):
            self.wire.query.return_value = {**fixture.BEFORE, **change}
            with self.assertRaises(m.Halt):
                self.switch()
        with patch.object(m, "now", return_value=m.END):
            with self.assertRaises(m.Halt):
                self.switch()
        self.assertEqual(self.old, self.book.read())
        self.wire.send.assert_not_called()

    def test_reject_incomplete_or_unrelated_prior_batch(self):
        for change in (dict(reserved=1), dict(filled=1), dict(status="blocked"), dict(after=None)):
            with self.assertRaises(m.Halt):
                m.checked_rejection(self.book, dict(self.old, **change))
        self.old["orders"][0]["request_id"] = "unrelated"
        self.book.save(self.old)
        with self.assertRaises(m.Halt):
            self.switch()
        self.wire.account.assert_not_called()

    def run_attempt(self, mode=m.APPROVAL):
        exercise = m.Exercise(self.server, mode)
        exercise.enabled = lambda: True
        exercise.watch = Mock()
        api = m.load("trading.kiwoom_mock54")
        with patch.object(m.adapter, "KiwoomMock"), patch.object(
                api.KiwoomMock54, "from_client", return_value=self.wire):
            exercise.run()
        self.wire.send.assert_not_called()
        return exercise

    def test_new_approval_one_use_and_no_auto_restart(self):
        self.switch()
        self.run_attempt(m.APPROVAL.split("/",1)[1]).watch.assert_not_called()
        self.run_attempt(m.RESTING_ONLY).watch.assert_not_called()
        ex = self.run_attempt()
        ex.watch.assert_called_once()
        self.assertFalse(ex.book.read().get("inspection"))
        self.run_attempt().watch.assert_not_called()
        self.run_attempt("inspect").watch.assert_not_called()
        self.assertFalse(ex.book.read().get("inspection"))

    def test_changed_key_or_cash_blocks_before_observation(self):
        before = self.switch()
        self.server.feed.vault.read.return_value = ("new-key", "new-secret")
        self.run_attempt().watch.assert_not_called()
        self.server.feed.vault.read.return_value = self.pair
        self.wire.query.return_value["cash"] -= 1
        self.run_attempt().watch.assert_not_called()
        self.assertEqual(before, self.book.read())

    def test_key_change_hides_previous_state_even_after_restart(self):
        feed = self.server.feed
        def read():
            return Balance(self.scope, "ledger", feed).state()
        self.assertEqual(read()["account_state"], "unverified")
        self.switch()
        self.assertEqual(read()["account_state"], "verified")
        feed.vault.read.return_value = ("new-key", "new-secret")
        state = read()
        self.assertEqual((state["account_state"],state["orders"],state["cash"]), ("unverified",[],None))
        service = Balance(self.scope, "ledger", feed)
        service.values, service.account = {"cash": 999}, "other"
        state = service.state()
        self.assertEqual((state["account_state"],state["orders"],state["cash"]), ("switched",[],999))
        service.reset()
        self.assertIsNone(service.state()["cash"])

    def test_delayed_pending_order_is_cancelled_only_once(self):
        ex = m.Exercise(self.server, m.APPROVAL)
        ex.state = {"orders":[dict(order_id="1", operation="submit", parent=None)]}
        ex.wire = self.wire
        ex.issue = Mock()
        self.wire.pending.side_effect = [[], [], [dict(order="1", qty=1, remaining=1,
                                                        symbol=m.SYMBOL, side="buy")]]
        ex.finish_orders()
        ex.issue.assert_called_once_with("cancel", 0, "1", "1")
