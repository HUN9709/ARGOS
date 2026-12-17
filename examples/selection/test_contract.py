import json
import unittest
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

from demo import Candidate, Candidates, Observation, Recipe, consume, evaluate, parse_recipe


def recipe(name="recipe.json"):
    return parse_recipe(Path(__file__).with_name(name).read_text(encoding="utf-8"))


class SelectionTest(unittest.TestCase):
    def setUp(self):
        self.recipe = recipe()
        self.now = datetime(2026, 12, 17, 5, 30, tzinfo=timezone.utc)
        self.event = Observation("005930", self.now, 300, "Sample", "demo-001", "fixture",
                                 self.at(-2), self.now, "demo-cal-v1")
        self.candidate = Candidate("005930", "demo-001", "fixture", self.at(-2), self.now,
                                   self.at(2), True, self.at(900))
        self.pool = Candidates((self.candidate,))

    def at(self, seconds):
        return self.now + timedelta(seconds=seconds)

    def use(self, signal, seconds=8, **changes):
        fields = dict(symbol=self.event.symbol, at=self.at(seconds), forecast_start=self.now,
                      forecast_end=self.at(300), calibration_id=self.event.calibration_id)
        return consume(signal, self.pool, **{**fields, **changes})

    def run_adapter(self, adapter, clock=None):
        return evaluate(self.recipe, self.event, clock or (lambda: self.now),
                        {("openai", "gpt-demo"): adapter})

    def test_interchangeable_recipes(self):
        first, second = [
            evaluate(config, self.event, lambda: self.now)
            for config in (self.recipe, recipe("recipe-claude.json"))
        ]
        self.assertEqual((first.score, second.score), (0.8, 0.6))
        self.assertEqual((first.recipe_version, second.recipe_version), (1, 2))
        for signal in (first, second):
            self.assertEqual(signal.status, "ok")
            self.assertEqual(signal.symbol, self.event.symbol)
            self.assertEqual(signal.horizon_seconds, 300)
            self.assertEqual(signal.as_of, self.now.isoformat())
            json.dumps(asdict(signal), allow_nan=False)

    def test_provider_registration_and_zero_score(self):
        config = replace(self.recipe, provider="local", model="other")
        for score in (-1, -0.7, 0, 1):
            signal = evaluate(config, self.event, lambda: self.now,
                              {("local", "other"): lambda _: score})
            self.assertEqual((signal.status, signal.score), ("ok", score))

    def test_invalid_adapter_output(self):
        for value in (None, True, "1", [], {}, 1.1, -2, float("inf"), float("nan")):
            signal = self.run_adapter(lambda _: value)
            self.assertEqual((signal.status, signal.score), ("abstain", None))
            self.assertEqual(signal.reason, "invalid_score")

    def test_unavailable_never_falls_back_or_leaks_errors(self):
        missing = evaluate(replace(self.recipe, model="missing"), self.event, lambda: self.now)
        self.assertEqual((missing.status, missing.score), ("abstain", None))
        failed = self.run_adapter(Mock(side_effect=TimeoutError("secret")))
        self.assertEqual((failed.status, failed.score), ("abstain", None))
        self.assertNotIn("secret", repr(failed))

    def test_stale_or_future_input_skips_inference(self):
        adapter = Mock()
        for ttl in (60, 300, 600):
            self.recipe = replace(self.recipe, ttl_seconds=ttl)
            for age, reason in ((-1, "future_input"), (ttl, "expired")):
                signal = self.run_adapter(adapter, lambda: self.now + timedelta(seconds=age))
                self.assertEqual((signal.reason, signal.status), (reason, "abstain"))
        adapter.assert_not_called()

    def test_ttl_checked_after_inference(self):
        clock = Mock(side_effect=[self.now, self.now + timedelta(seconds=301)])
        signal = self.run_adapter(lambda _: 0.8, clock)
        self.assertEqual((signal.reason, signal.score), ("expired", None))

    def test_forecast_end_preempts_long_ttl(self):
        self.recipe = replace(self.recipe, ttl_seconds=600)
        adapter = Mock(return_value=0.8)
        for seconds in (300, 301):
            self.assertEqual(self.run_adapter(adapter, lambda: self.at(seconds)).reason,
                             "forecast_ended")
        adapter.assert_not_called()
        signal = self.run_adapter(adapter, Mock(side_effect=[self.now, self.at(300)]))
        self.assertEqual((signal.reason, signal.score), ("forecast_ended", None))

    def test_snapshot_membership_and_explicit_exclusions(self):
        excluded = replace(self.candidate, symbol="000660", eligible=False)
        pool = Candidates((self.candidate, excluded))
        self.assertIsNone(pool.eligible_at("000660", self.at(8)))
        self.assertIsNone(pool.eligible_at("005930", self.at(1)))
        self.assertEqual(pool.eligible_at("005930", self.at(2)), self.candidate)
        self.assertEqual(pool.eligible_at("005930", self.at(899)), self.candidate)
        self.assertIsNone(pool.eligible_at("005930", self.at(900)))
        with self.assertRaises(ValueError):
            Candidates((self.candidate, self.candidate))

    def test_recheck_cached_direction_and_independent_membership(self):
        for ttl, boundary, reason in ((60, 60, "expired"), (300, 300, "expired"),
                                      (600, 300, "forecast_ended")):
            signal = evaluate(replace(self.recipe, ttl_seconds=ttl), self.event,
                              Mock(side_effect=[self.now, self.at(8)]))
            self.assertEqual(signal.available_at, self.at(8).isoformat())
            self.assertEqual(self.use(signal, 7).reason, "not_available")
            self.assertEqual(self.use(signal, 8).score, 0.8)
            self.assertEqual(self.use(signal, boundary - 1).score, 0.8)
            result = self.use(signal, boundary)
            self.assertEqual((result.reason, result.score), (reason, None))
            self.assertIsNotNone(self.pool.eligible_at(signal.symbol, self.at(boundary)))
            self.assertEqual(self.use(signal, 900).reason, "not_eligible")
            self.assertEqual(signal.score, 0.8)

    def test_mismatched_evidence_forecast_calibration_and_corrupt_cache(self):
        signal = self.run_adapter(lambda _: 0.8)
        for changes in [dict(symbol="000660"), dict(event_id="wrong"), dict(source="other"),
                        dict(available_at=None), dict(as_of="bad"), dict(horizon_seconds=1),
                        dict(score=float("nan")), dict(contract="unknown")]:
            result = self.use(replace(signal, **changes))
            self.assertEqual((result.status, result.score), ("abstain", None))
        self.assertEqual(self.use(signal, forecast_start=self.at(1),
                                  forecast_end=self.at(301)).reason, "forecast_mismatch")
        self.assertEqual(self.use(signal, calibration_id="v2").reason, "calibration_mismatch")
        self.assertEqual(self.use(signal, at=self.now.replace(tzinfo=None)).reason, "invalid_clock")
        self.pool = Candidates((replace(self.candidate, candidate_expires_at=self.at(8)),))
        self.assertEqual(self.use(signal).reason, "not_eligible")

    def test_reject_duplicate_json_key(self):
        text = json.dumps(asdict(self.recipe))
        with self.assertRaises(ValueError):
            parse_recipe('{"provider":"other",' + text[1:])

    def test_config_and_input_validation(self):
        for changes in (dict(module="order"), dict(contract="signal.v0"), dict(provider=""),
                        dict(model=None), dict(ttl_seconds=False), dict(version=0),
                        dict(ttl_seconds=301), dict(ttl_seconds=300.0)):
            with self.assertRaises(ValueError):
                replace(self.recipe, **changes)
        with self.assertRaises(TypeError):
            Recipe(**asdict(self.recipe), api_key="not_allowed")
        for changes in (dict(symbol=""), dict(headline=""), dict(horizon_seconds=0),
                        dict(as_of=self.now.replace(tzinfo=None)), dict(source=""),
                        dict(event_id=""), dict(calibration_id=""), dict(collected_at=self.at(1)),
                        dict(published_at=self.at(1))):
            with self.assertRaises(ValueError):
                replace(self.event, **changes)
