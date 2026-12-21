"""Offline tests for Windows credential and bounded research model integration."""
from concurrent.futures import ThreadPoolExecutor
import json
from threading import Event
import unittest
from unittest.mock import Mock, patch

from app import argos_jev as bridge
from app.argos_keys import KeyErrorLocal


KEY = "fake-local-research-key"
STAMP = 1_800_000_000_000
ANSWER = dict(action="HOLD", latency_ms=42)
SAVED = dict(ts=STAMP, **ANSWER)


class JevKeyTests(unittest.TestCase):
    def setUp(self):
        self.vault = self.enterContext(patch.object(bridge, "CredentialStore")).return_value
        self.dialog = self.enterContext(patch.object(bridge, "_paste_dialog"))
        self.key = bridge.JevKey("a"*64)
        self.stop = Event()

    def test_separate_target_key_roundtrip_and_delete(self):
        self.assertEqual(self.vault.target, "ARGOS/Research/Jev/"+"a"*64)
        self.vault.exists.return_value = True
        self.assertTrue(self.key.exists())
        self.dialog.return_value = KEY
        self.key.paste(self.stop)
        self.vault._api.assert_called_once()
        self.assertEqual(self.dialog.call_args.kwargs["service"], "TypeSafe Jev")
        self.assertEqual(self.dialog.call_args.kwargs["validate"](KEY), KEY)
        self.vault.write.assert_called_once_with(KEY, self.key._marker)
        self.vault.read.return_value = self.vault.write.call_args.args
        self.assertEqual(self.key.read(), KEY)
        self.key.show_paste()
        self.vault.show_paste.assert_called_once()
        self.key.delete()
        self.vault.delete.assert_called_once()

    def test_cancellation_before_and_during_dialog(self):
        self.stop.set()
        self.key.paste(self.stop)
        self.dialog.assert_not_called()
        self.stop.clear()
        self.dialog.side_effect = lambda *a, **k: self.stop.set() or KEY
        self.key.paste(self.stop)
        self.vault.write.assert_not_called()

    def test_invalid_marker_credentials_and_binding(self):
        for binding in (None, "", "x/other"):
            with self.assertRaises(KeyErrorLocal):
                bridge.JevKey(binding)
        for key in ("", "1234567", "a b c d e", "a"*513, None, self.key._marker):
            with self.assertRaises(KeyErrorLocal):
                self.key._validate(key)
        self.vault.read.return_value = KEY, "another-service"
        with self.assertRaises(KeyErrorLocal):
            self.key.read()
        self.vault.read.side_effect = KeyErrorLocal(KEY)
        with self.assertRaises(KeyErrorLocal) as error:
            self.key.read()
        self.assertNotIn(KEY, str(error.exception))
        self.assertIsNone(error.exception.__context__)


class ResponseTests(unittest.TestCase):
    def setUp(self):
        self.predict = self.enterContext(patch.object(bridge.jev, "predict", return_value=ANSWER))
        self.reader = Mock(return_value=KEY)

    def test_rule_and_empty_replay_never_use_provider(self):
        for mode in ("rule", "replay"):
            for text in ("", "  ", "[]"):
                source = bridge.Responses(mode, text, self.reader)
                self.assertIsNone(source(dict(ts=STAMP)))
                self.assertEqual((source.calls, source.answers), (0, []))
        self.reader.assert_not_called()
        self.predict.assert_not_called()

    def test_exact_replay_and_no_mutable_aliases(self):
        source = bridge.Responses("replay", json.dumps([SAVED]), self.reader)
        self.assertIsNone(source(dict(ts=STAMP-1)))
        self.assertIsNone(source(dict(ts=STAMP+1)))
        answer = source(dict(ts=STAMP))
        self.assertEqual(answer, ANSWER)
        answer["action"] = "SELL"
        source.answers[0]["latency_ms"] = 0
        self.assertEqual(source(dict(ts=STAMP)), ANSWER)
        self.assertEqual(source.answers, [SAVED])
        self.reader.assert_not_called()
        self.predict.assert_not_called()

    def test_replay_rejects_duplicate_keys_stamps_and_extra_data(self):
        errors = ["{", "{}", "null", "[null]", None, [SAVED],
                  '[{"ts":1,"ts":2,"action":"BUY","latency_ms":0}]', json.dumps([SAVED]*2)]
        for change in (dict(ts=True), dict(ts=1.2), dict(ts=0), dict(ts=2**53), dict(key=KEY),
                       dict(action="buy"), dict(action=None), dict(latency_ms=False),
                       dict(latency_ms=-1), dict(latency_ms=60_001), dict(latency_ms=1.0)):
            errors.append(json.dumps([dict(SAVED, **change)]))
        for text in errors:
            with self.assertRaises(ValueError) as error:
                bridge.Responses("replay", text)
            self.assertNotIn(KEY, str(error.exception))
            self.assertIsNone(error.exception.__context__)
        for mode, text in (("sandbox", ""), ("rule", json.dumps([SAVED])),
                           ("jev", json.dumps([SAVED]))):
            with self.assertRaises(ValueError):
                bridge.Responses(mode, text, self.reader)
        with self.assertRaises(ValueError):
            bridge.Responses("jev", "")

    def test_one_thousand_rows_and_latency_bounds(self):
        rows = [dict(SAVED, ts=STAMP+i, latency_ms=(i%2)*60_000) for i in range(1001)]
        source = bridge.Responses("replay", json.dumps(rows[:1000]))
        self.assertEqual(source(dict(ts=STAMP))["latency_ms"], 0)
        self.assertEqual(source(dict(ts=STAMP+999))["latency_ms"], 60_000)
        with self.assertRaises(ValueError):
            bridge.Responses("replay", json.dumps(rows))

    def test_ten_requests_including_concurrent_calls(self):
        source = bridge.Responses("jev", "", self.reader)
        frames = [dict(ts=STAMP+i) for i in range(16)]
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(source, frames))
        self.assertEqual(results.count(ANSWER), 10)
        self.assertEqual(results.count(None), 6)
        self.assertEqual((source.calls, self.reader.call_count, self.predict.call_count), (10, 10, 10))
        self.assertEqual(len(source.answers), 10)
        self.assertNotIn(KEY, json.dumps(source.answers))
        replay = bridge.Responses("replay", json.dumps(source.answers))
        self.assertEqual([replay(f) for f in frames], results)

    def test_cached_result_and_failure_budget(self):
        source = bridge.Responses("jev", "", self.reader)
        self.assertEqual(source(dict(ts=STAMP)), ANSWER)
        self.assertEqual(source(dict(ts=STAMP)), ANSWER)
        self.predict.assert_called_once_with(KEY, dict(ts=STAMP))
        self.predict.side_effect = ValueError(KEY)
        for i in range(1, 10):
            with self.assertRaises(ValueError) as error:
                source(dict(ts=STAMP+i))
            self.assertNotIn(KEY, str(error.exception))
            self.assertIsNone(error.exception.__context__)
        self.assertIsNone(source(dict(ts=STAMP+10)))
        self.assertEqual(source.calls, 10)
        self.assertEqual(source.answers, [SAVED])

    def test_missing_key_no_request_or_unexpected_result_saved(self):
        source = bridge.Responses("jev", "", self.reader)
        self.reader.side_effect = KeyErrorLocal(KEY)
        with self.assertRaises(ValueError) as error:
            source(dict(ts=STAMP))
        self.assertNotIn(KEY, str(error.exception))
        self.assertEqual(source.calls, 0)
        self.predict.assert_not_called()
        self.reader.side_effect = None
        self.predict.return_value = dict(ANSWER, raw=KEY)
        with self.assertRaises(ValueError):
            source(dict(ts=STAMP))
        self.assertEqual((source.calls, source.answers), (1, []))
