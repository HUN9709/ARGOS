import io
import json
import unittest

from monitor import Monitor, stream


A, B = "005930", "000660"


def event(code, key, seq, symbol=None):
    record = {"type": code, "incident_id": key, "seq": seq}
    if symbol is not None:
        record["symbol"] = symbol
    return json.dumps(record)


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.m = Monitor(diagnostics=True, clock=lambda: self.now, lease_seconds=5)
        self.m.heartbeat()
        self.assertTrue(self.m.resume())

    def emit(self, *args):
        return self.m.propose(event(*args))

    def allowed(self, symbol=A):
        return self.m.can_send(symbol, self.m.generation)

    def test_start_halt_resume_and_expiry(self):
        cold = Monitor()
        self.assertFalse(cold.resume())
        cold.heartbeat()
        self.assertFalse(cold.can_send(A, cold.generation))
        previous = self.m.generation
        self.m.pause()
        self.assertFalse(self.allowed())
        self.assertTrue(self.m.resume())
        self.assertFalse(self.m.can_send(A, previous))
        self.assertTrue(self.allowed())
        self.now = 5
        self.assertFalse(self.allowed())
        self.m.heartbeat()
        self.assertFalse(self.allowed())
        self.assertTrue(self.m.resume())
        self.now = 11
        self.m.heartbeat()
        self.assertFalse(self.allowed())

    def test_independent_locks_and_manual_restart(self):
        first = self.emit("order_unknown", "o", 1)
        self.assertIn("RECONCILE_ORDERS", first["actions"])
        self.assertNotIn("RESUBMIT", first["actions"])
        self.emit("feed_disconnected", "f", 1, A)
        self.emit("ledger_error", "l", 1)
        self.m.pause()
        self.emit("feed_reconciled", "f", 2, A)
        self.assertFalse(self.m.resume())
        self.assertFalse(self.allowed(B))
        self.assertEqual(len(self.m.snapshot()["locks"]), 3)
        self.emit("ledger_reconciled", "l", 2)
        self.assertFalse(self.m.resume())
        self.emit("order_reconciled", "o", 2)
        self.assertFalse(self.allowed())
        self.assertTrue(self.m.resume())
        self.assertTrue(self.allowed())

    def test_duplicates_stale_recovery_and_bounded_retries(self):
        first = self.emit("feed_disconnected", "f", 1, A)
        self.assertEqual(first["delay_seconds"], 1)
        self.assertIn("diagnosis", first)
        self.assertEqual(self.emit("feed_disconnected", "f", 1, A)["actions"], ["IGNORE_STALE"])
        rest = [self.emit("feed_disconnected", "f", n, A) for n in range(2, 6)]
        self.assertEqual([r.get("delay_seconds") for r in rest], [2, 4, None, None])
        self.assertIn("ALERT_OPERATOR", rest[-1]["actions"])
        self.assertTrue(all("diagnosis" not in r for r in rest))
        self.emit("feed_reconciled", "f", 3, A)
        self.emit("feed_reconciled", "stale", 7, A)
        self.m.resume()
        self.assertFalse(self.allowed())
        self.assertTrue(self.allowed(B))
        self.emit("feed_reconciled", "f", 6, A)
        self.assertFalse(self.allowed())
        self.m.resume()
        self.assertTrue(self.allowed())
        self.assertEqual(self.emit("feed_disconnected", "new", 1, A)["delay_seconds"], 1)
        self.emit("feed_reconciled", "f", 99, A)
        self.m.resume()
        self.assertFalse(self.allowed())

    def test_model_failures_are_distinct(self):
        self.emit("selection_error", "s", 1)
        self.assertTrue(self.m.snapshot()["candidates_blocked"])
        self.assertTrue(self.allowed())
        self.emit("trading_error", "t", 1, A)
        self.assertFalse(self.allowed())
        self.assertTrue(self.allowed(B))
        self.emit("risk_error", "r", 1)
        self.assertFalse(self.allowed(B))
        self.emit("risk_recovered", "r", 2)
        self.m.resume()
        self.assertFalse(self.allowed())
        self.assertTrue(self.allowed(B))
        self.emit("selection_recovered", "s", 2)
        self.emit("trading_recovered", "t", 2, A)
        self.m.resume()
        self.assertFalse(self.m.snapshot()["candidates_blocked"])
        self.assertTrue(self.allowed())

    def test_two_unknown_orders_and_conflicting_sequence(self):
        self.emit("order_unknown", "a", 1)
        self.emit("order_unknown", "b", 1)
        self.emit("order_reconciled", "a", 2)
        self.assertFalse(self.m.resume())
        self.assertFalse(self.allowed())
        self.assertEqual(self.emit("order_reconciled", "b", 1)["type"], "invalid")
        self.m.confirm_input_review()
        self.assertFalse(self.m.resume())
        self.emit("order_reconciled", "b", 2)
        self.assertTrue(self.m.resume())
        self.assertTrue(self.allowed())

    def test_diagnostic_allowlist_and_no_recursion(self):
        line = event("selection_error", "secret", 1)
        self.assertNotIn("diagnosis", Monitor().propose(line))
        result = self.m.propose(line)
        self.assertNotIn("secret", json.dumps(result))
        self.assertEqual(set(result["diagnosis"]), {"module", "error_code", "recipe_version", "retry_count"})
        self.assertEqual(self.emit("diagnosis_error", "d", 1)["actions"], ["ALERT_OPERATOR"])
        malicious = json.loads(line, strict=True)
        malicious["token"] = "secret"
        result = self.m.propose(json.dumps(malicious))
        self.assertNotIn("secret", json.dumps(result))
        self.assertNotIn("diagnosis", result)

    def test_reject_ambiguous_json_and_wrong_scope(self):
        self.emit("order_unknown", "o", 1)
        duplicate = '{"type":"order_unknown","type":"order_reconciled","incident_id":"o","seq":2}'
        for line in [duplicate, event("feed_reconciled", "o", 2, A), event("feed_disconnected", "f", 1),
                     event("order_reconciled", "o", True), '{"type":"resume"}']:
            self.assertEqual(self.m.propose(line)["type"], "invalid")
        self.emit("order_reconciled", "o", 3)
        self.assertFalse(self.m.resume())
        self.m.confirm_input_review()
        self.assertFalse(self.allowed())
        self.assertTrue(self.m.resume())

    def test_stream_continues_after_bad_input(self):
        source = io.BytesIO(b'\xff\n{"type":["secret"]}\n' + event("ledger_error", "l", 1).encode())
        out = io.StringIO()
        stream(source, out, diagnostics=True)
        self.assertNotIn("secret", out.getvalue())
        records = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual([r["type"] for r in records], ["invalid", "invalid", "ledger_error"])
        self.assertTrue(all("BLOCK_NEW_ORDERS" in r["actions"] for r in records))


if __name__ == "__main__":
    unittest.main()
