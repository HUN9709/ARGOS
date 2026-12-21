"""5.7.8/14 app integration. Fake credentials, 0B/0D frames and model transport only."""
from datetime import datetime, timedelta
from importlib.util import find_spec
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import Mock, patch

from app import argos_depth as desk, argos_storage
from app.argos_keys import CredentialStore, KeyErrorLocal
from argos_app import LocalApp


OPEN = datetime.fromisoformat("2026-12-18T10:01:00.250+09:00")
PAIR = ("fixture-mock-key", "fixture-mock-secret")
MODEL_KEY = "fixture-model-key"
STREAM = dict(symbols=["005930"], seconds=60, confirmed=True)
FAST = dict(context_s=0, decision_s=1, window=2, bar="tick", size=1, latency_ms=0, qty=2)


def quotes(symbol, n, instant):
    at = instant.strftime("%H%M%S")
    price = 71000 + 100*n
    depth = {"21": at}
    for i in range(10):
        depth.update({str(41+i): str(price+100+i*100), str(51+i): str(price-i*100),
                      str(61+i): "10", str(71+i): "80"})
    trade = {"20": at, "10": str(price), "15": "+8", "13": str((n+1)*8)}
    return {"data": [dict(type="0D", item=symbol, values=depth),
                     dict(type="0B", item=symbol, values=trade)]}


@unittest.skipUnless(find_spec("_duckdb"), "Parquet integration needs _duckdb")
class DepthStreamTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.object(CredentialStore, "_api", side_effect=KeyErrorLocal("disabled")))
        self.enterContext(patch.object(desk.kiwoom, "_request", side_effect=AssertionError))
        self.enterContext(patch.object(desk.kiwoom, "_socket", side_effect=AssertionError))
        self.connection = self.enterContext(patch.object(desk.jev, "HTTPSConnection"))
        self.clock = self.enterContext(patch.object(desk.kiwoom, "_now", return_value=OPEN))
        self.disk = self.enterContext(patch.object(argos_storage.shutil, "disk_usage",
                                                  return_value=Mock(free=100*argos_storage.GB)))
        self.app = LocalApp(0, self.root/"test.sqlite3")
        for closer in (self.app.app.close, self.app.gateway.close, self.app.feed.close, self.app.server_close):
            self.addCleanup(closer)
        self.feed, self.depth = self.app.feed, self.app.depth
        self.assertFalse(self.depth.default)
        self.depth.default = True
        self.feed.vault = Mock(spec_set=["exists", "read", "enabled"])
        self.feed.vault.exists.return_value = True
        self.feed.vault.read.return_value = PAIR
        self.client = Mock(spec_set=["authenticate", "_stream_quotes"])
        self.client._stream_quotes.side_effect = self.events
        self.feed.factory = Mock(return_value=self.client)
        self.depth.key = Mock(spec_set=["exists", "read", "paste", "delete"])
        self.depth.key.exists.return_value = True
        self.depth.key.read.return_value = MODEL_KEY
        self.count, self.pause, self.failure = 24, False, None
        self.waiting = Event()
        self.released = Event()

    def events(self, symbols, stop, *, depth_parser):
        try:
            yield dict(kind="subscribed")
            for n in range(self.count):
                instant = OPEN + timedelta(seconds=n)
                self.clock.return_value = instant
                for symbol in symbols:
                    yield from depth_parser(quotes(symbol,n,instant), symbols, instant)
            if self.failure:
                raise self.failure
            if self.pause:
                self.waiting.set()
                self.depth.stop.wait(5)
        finally:
            self.released.set()

    def command(self, action, **payload):
        body = dict(action=action, revision=self.depth.state()["revision"], **payload)
        self.depth.command(body)
        return body

    def finish(self, *, error=False):
        self.depth.thread.join(10)
        self.assertFalse(self.depth.thread.is_alive())
        state = self.depth.state()
        self.assertFalse(state["busy"] or self.feed.backfill or state["order_enabled"])
        self.assertEqual(bool(state["error"]), error, state["error"])
        for secret in (*PAIR, MODEL_KEY):
            self.assertNotIn(secret, json.dumps(state))
        return state

    def capture(self, **options):
        self.command("stream", **dict(STREAM, **options))
        return self.finish()

    def analyze(self, ids, model, text="", *, error=False):
        self.command("analyze", ids=ids, config=FAST, model=model, answers=text, confirmed=model=="jev")
        return self.finish(error=error)

    def test_profile_consent_session_and_feed_reservation_before_secret_access(self):
        for invalid in (dict(symbols=[]), dict(symbols=["005930"]*2), dict(symbols=["005930_NX"]),
                        dict(confirmed=1), dict(seconds=True), dict(seconds=9), dict(seconds=23401)):
            with self.assertRaises(ValueError):
                self.command("stream", **dict(STREAM, **invalid))
        self.depth.default = False
        with self.assertRaises(ValueError):
            self.command("stream", **STREAM)
        self.depth.default = True
        self.feed.vault.exists.return_value = False
        with self.assertRaises(ValueError):
            self.command("stream", **STREAM)
        self.feed.vault.exists.return_value = True
        self.clock.return_value = OPEN.replace(hour=15,minute=20)
        with self.assertRaises(ValueError):
            self.command("stream", **STREAM)
        self.clock.return_value = OPEN
        with patch.object(self.feed, "backfill", True):
            with self.assertRaises(desk.Conflict):
                self.command("stream", **STREAM)
            self.assertTrue(self.feed.backfill)
        self.assertEqual(self.depth.state()["revision"], 0)
        self.feed.vault.read.assert_not_called()
        self.feed.factory.assert_not_called()

    def test_authentication_two_symbols_and_independent_parquet_replay(self):
        state = self.capture(symbols=["005930", "000660"])
        self.feed.vault.read.assert_called_once_with()
        self.feed.factory.assert_called_once_with(*PAIR)
        self.client.authenticate.assert_called_once_with()
        self.assertEqual([c[0] for c in self.client.method_calls], ["authenticate", "_stream_quotes"])
        self.assertEqual(state["progress"], dict(ticks=48,books=48))
        self.assertTrue(self.released.is_set())
        self.assertEqual({b["symbol"] for b in state["batches"]}, {"005930","000660"})
        data = self.depth.store.load()
        for batch in state["batches"]:
            self.assertEqual((batch["source"],batch["ticks"],batch["books"]), ("kiwoom",24,24))
            rows = self.depth.store.read(data,[batch["id"]])
            self.assertEqual(len(rows), 48)
            self.assertEqual({r["symbol"] for r in rows}, {batch["symbol"]})
            self.assertEqual(rows[0]["bids"][9], [70100,80])
            self.assertEqual(rows[-1]["cumulative"], 192)
        self.depth.key.read.assert_not_called()
        self.connection.assert_not_called()

    def test_manual_stop_flushes_and_releases_reservation(self):
        self.pause = True
        self.command("stream", **STREAM)
        self.assertTrue(self.waiting.wait(5))
        self.assertTrue(self.feed.backfill)
        self.assertEqual(self.depth.state()["active"], "stream")
        with self.assertRaises(desk.Conflict):
            self.command("stream", **STREAM)
        self.command("stop")
        state = self.finish()
        self.assertTrue(self.released.is_set())
        self.assertEqual(state["batches"][0]["ticks"], self.count)
        self.assertEqual(state["batches"][0]["books"], self.count)
        self.client.authenticate.assert_called_once_with()

    def test_deadline_stops_admission_before_timer_wakes(self):
        elapsed = iter([0., 0., 0., 0., 0., 60.])
        with patch.object(desk, "monotonic", side_effect=lambda: next(elapsed, 60.)):
            state = self.capture()
        self.assertEqual(state["progress"], dict(ticks=1, books=1))
        self.assertEqual(state["batches"][0]["ticks"], 1)
        self.assertTrue(self.released.is_set())
        self.assertTrue(self.depth.stop.is_set())

    def test_capacity_guard_before_credential_read(self):
        self.disk.return_value.free = 1
        with self.assertRaises(ValueError):
            self.command("stream", **STREAM)
        self.feed.vault.read.assert_not_called()
        self.feed.factory.assert_not_called()
        self.assertFalse(self.feed.backfill)
        self.assertEqual(self.depth.state()["revision"], 0)

    def test_empty_connection_and_auth_errors_do_not_publish_batches_or_retry(self):
        self.count = 0
        self.command("stream", **STREAM)
        self.assertEqual(self.finish(error=True)["batches"], [])
        self.client.authenticate.side_effect = desk.kiwoom.KiwoomError("auth")
        self.command("stream", **STREAM)
        self.assertEqual(self.finish(error=True)["batches"], [])
        self.assertEqual(self.client.authenticate.call_count, 2)
        self.client._stream_quotes.assert_called_once()

    def test_key_failure_isolated_and_recovery_needs_new_command(self):
        self.feed.vault.read.side_effect = KeyErrorLocal(PAIR[0])
        original = self.command("stream", **STREAM)
        self.assertEqual(self.finish(error=True)["batches"], [])
        self.feed.factory.assert_not_called()
        self.feed.vault.read.side_effect = None
        with self.assertRaises(desk.Conflict):
            self.depth.command(original)
        self.assertEqual(len(self.capture()["batches"]), 1)

    def test_disconnect_flushes_received_data_without_resubscription(self):
        self.failure = desk.kiwoom.KiwoomError("network")
        self.command("stream", **STREAM)
        state = self.finish(error=True)
        self.assertEqual(state["batches"][0]["books"], self.count)
        self.client._stream_quotes.assert_called_once()
        self.assertTrue(self.released.is_set())

    def test_writer_failure_releases_feed_and_leaves_no_partial_catalog(self):
        with patch.object(desk.tape, "write", side_effect=OSError(PAIR[1])):
            self.command("stream", **STREAM)
            state = self.finish(error=True)
        self.assertEqual(state["batches"], [])
        self.assertEqual(list(self.root.rglob("*.parquet")), [])
        self.assertEqual(len(self.capture()["batches"]), 1)

    def test_jev_key_dialog_and_confirmed_delete_local_only(self):
        self.command("jev_key")
        self.finish()
        self.depth.key.paste.assert_called_once_with(self.depth.stop)
        with self.assertRaises(ValueError):
            self.command("jev_delete", confirmed=False)
        self.command("jev_delete", confirmed=True)
        self.depth.key.delete.assert_called_once()
        self.depth.key.read.assert_not_called()
        self.connection.assert_not_called()
        self.feed.vault.read.assert_not_called()

    def test_raw_provider_value_error_not_returned_by_worker(self):
        self.client.authenticate.side_effect = ValueError("인증 거절 " + PAIR[1])
        self.command("stream", **STREAM)
        state = self.finish(error=True)
        self.assertNotIn("인증 거절", state["error"])
        self.assertEqual(state["batches"], [])
        self.client._stream_quotes.assert_not_called()

    def test_folder_picker_exceptions_do_not_disclose_private_paths(self):
        raw = "열기 오류 C:/private/" + MODEL_KEY
        original = self.depth.store.view
        with patch.object(self.depth.store, "view", side_effect=lambda d: dict(original(d), can_choose=True)), \
                patch("app.argos_depth_folder.choose", side_effect=ValueError(raw)):
            self.command("folder")
            state = self.finish(error=True)
        self.assertNotIn("C:/private", state["error"])
        self.assertIsNone(self.depth.store.load()["folder"])

    def test_vault_read_paste_and_delete_failures_are_redacted(self):
        secret = "저장 오류 " + MODEL_KEY
        self.depth.key.exists.side_effect = RuntimeError(secret)
        self.assertFalse(self.depth.state()["jevenabled"])
        self.depth.key.paste.side_effect = ValueError(secret)
        self.command("jev_key")
        self.finish(error=True)
        for exc in (ValueError, OSError, KeyErrorLocal, RuntimeError):
            self.depth.key.delete.side_effect = exc(secret)
            with self.assertRaises((ValueError, RuntimeError)) as error:
                self.command("jev_delete", confirmed=True)
            self.assertNotIn(MODEL_KEY, str(error.exception))
            self.assertIsNone(error.exception.__context__)

    def test_storage_path_exception_is_redacted_on_both_public_methods(self):
        path = "저장소 C:/private/" + PAIR[1]
        with patch.object(self.depth.store, "load", side_effect=ValueError(path)):
            with self.assertRaises(RuntimeError) as read:
                self.depth.state()
            with self.assertRaises(ValueError) as action:
                self.depth.command(dict(action="demo",revision=0))
        for exc in (read.exception, action.exception):
            self.assertNotIn("C:/private", str(exc))
            self.assertNotIn(PAIR[1], str(exc))
            self.assertIsNone(exc.__context__)

    def test_jev_limit_saved_response_replay_and_confirmation(self):
        batch = self.capture()["batches"][0]["id"]
        body = dict(ids=[batch], config=FAST, model="jev", answers="", confirmed=True)
        with self.assertRaises(ValueError):
            self.command("analyze", **dict(body, confirmed=False))
        self.depth.key.exists.return_value = False
        with self.assertRaises(ValueError):
            self.command("analyze", **body)
        self.depth.key.exists.return_value = True
        self.depth.key.read.assert_not_called()
        reply = self.connection.return_value.getresponse.return_value.__enter__.return_value
        reply.status = 200
        reply.headers.get_content_type.return_value = "application/json"
        answer = dict(type="choice", choice="BUY", confidence=.8,
                      probabilities={"BUY": .8, "SELL": .1, "HOLD": .1})
        reply.read.return_value = json.dumps(dict(model=desk.jev.MODEL, answers={"action": answer},
                                                   usage=dict(input_tokens=200,output_tokens=2))).encode()
        with patch.object(desk.jev.ssl, "SSLContext"):
            job = self.command("analyze", **body)
            model = self.finish()["result"]
        self.assertEqual((model["calls"], len(model["answers"]), self.connection.call_count), (10,10,10))
        self.assertEqual(model["version"], "jev-1.16.0")
        self.assertFalse(model["order_enabled"])
        self.assertEqual(self.depth.key.read.call_count, 10)
        with self.assertRaises(desk.Conflict):
            self.depth.command(job)
        self.depth.key = None
        state = self.analyze([batch], "replay", json.dumps(model["answers"]))
        replay = state["result"]
        self.assertEqual(replay["calls"], 0)
        self.assertEqual(replay["comparison"], model["comparison"])
        self.assertEqual(replay["answers"], model["answers"])
        self.assertTrue(state["batches"][0]["protected"])
        self.assertEqual(self.connection.call_count, 10)

    def test_jev_provider_error_and_replay_mismatch_do_not_create_results(self):
        record = self.capture()["batches"][0]
        ids = [record["id"]]
        self.connection.side_effect = RuntimeError(MODEL_KEY)
        with patch.object(desk.jev.ssl, "SSLContext"):
            state = self.analyze(ids, "jev", error=True)
        self.assertEqual(state["runs"], [])
        self.connection.assert_called_once()
        row = dict(ts=record["start"]-1, action="HOLD", latency_ms=0)
        with self.assertRaises(ValueError):
            self.command("analyze", ids=ids,config=FAST,model="replay",answers=json.dumps([row,row]),confirmed=False)
        mismatch = self.analyze(ids, "replay", json.dumps([row]), error=True)
        self.assertEqual(mismatch["runs"], [])
        self.assertIsNone(mismatch["result"])
        self.assertFalse(mismatch["batches"][0]["protected"])
        self.connection.assert_called_once()
