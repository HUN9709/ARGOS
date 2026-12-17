"""Offline stock-selection contract demo. The two adapters only read fixtures."""
import argparse
import json
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Mapping, Optional, Protocol, Tuple

TTL_SECONDS = (60, 300, 600)


def utc(value):
    return isinstance(value, datetime) and value.utcoffset() == timedelta(0)


def nonempty(value):
    return isinstance(value, str) and bool(value.strip())


@dataclass(frozen=True)
class Recipe:
    module: str
    version: int
    provider: str
    model: str
    contract: str
    ttl_seconds: int

    def __post_init__(self):
        if self.module != "selection" or self.contract != "signal.v1":
            raise ValueError("Unsupported module or contract")
        if type(self.version) is not int or self.version <= 0:
            raise ValueError("Expected a positive integer version")
        if type(self.ttl_seconds) is not int or self.ttl_seconds not in TTL_SECONDS:
            raise ValueError("Unsupported TTL")
        for value in (self.provider, self.model):
            if not nonempty(value):
                raise ValueError("Expected a provider and model")


def parse_recipe(text: str) -> Recipe:
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Duplicate field")
            result[key] = value
        return result

    return Recipe(**json.loads(text, object_pairs_hook=unique))


@dataclass(frozen=True)
class Observation:
    symbol: str
    as_of: datetime
    horizon_seconds: int
    headline: str
    event_id: str
    source: str
    published_at: datetime
    collected_at: datetime
    calibration_id: str

    def __post_init__(self):
        if not all(map(nonempty, (self.symbol, self.headline, self.event_id,
                                  self.source, self.calibration_id))):
            raise ValueError("Missing evidence or calibration")
        if not all(map(utc, (self.published_at, self.collected_at, self.as_of))) or not (
                self.published_at <= self.collected_at <= self.as_of):
            raise ValueError("Invalid evidence timeline")
        if type(self.horizon_seconds) is not int or self.horizon_seconds <= 0:
            raise ValueError("Invalid horizon")


@dataclass(frozen=True)
class Candidate:
    symbol: str
    event_id: str
    source: str
    published_at: datetime
    collected_at: datetime
    available_at: datetime
    eligible: bool
    candidate_expires_at: datetime

    def __post_init__(self):
        if type(self.eligible) is not bool or not all(map(nonempty, (
                self.symbol, self.event_id, self.source))):
            raise ValueError("Invalid candidate")
        times = self.published_at, self.collected_at, self.available_at, self.candidate_expires_at
        if not all(map(utc, times)) or not (
                self.published_at <= self.collected_at <= self.available_at < self.candidate_expires_at):
            raise ValueError("Invalid candidate timeline")


@dataclass(frozen=True)
class Candidates:
    """One point-in-time snapshot. Explicit exclusions are retained for replay."""
    entries: Tuple[Candidate, ...]
    contract: str = "candidates.v1"

    def __post_init__(self):
        if self.contract != "candidates.v1" or not isinstance(self.entries, tuple) or not all(
                isinstance(row, Candidate) for row in self.entries):
            raise ValueError("Invalid snapshot")
        if len({row.symbol for row in self.entries}) != len(self.entries):
            raise ValueError("Ambiguous candidate")

    def eligible_at(self, symbol: str, at: datetime) -> Optional[Candidate]:
        if not utc(at):
            return None
        return next((row for row in self.entries if row.symbol == symbol and row.eligible
                     and row.available_at <= at < row.candidate_expires_at), None)


class SelectionPort(Protocol):
    def __call__(self, observation: Observation) -> float:
        """Return one advisory score in [-1, 1]. Raise if unavailable."""
        ...


@dataclass(frozen=True)
class Signal:
    symbol: str
    as_of: str
    horizon_seconds: int
    status: str
    score: Optional[float]
    reason: str
    recipe_version: int
    provider: str
    model: str
    contract: str
    event_id: str
    source: str
    published_at: str
    collected_at: str
    available_at: Optional[str]
    forecast_start: str
    forecast_end: str
    expires_at: str
    calibration_id: str


# Artificial formats to demonstrate translation. No SDK, HTTP or credentials.
def openai_fixture(observation: Observation) -> float:
    response = {"scores": {observation.symbol: 80}}
    return response["scores"][observation.symbol] / 100


def anthropic_fixture(observation: Observation) -> float:
    response = {"signals": [{"ticker": observation.symbol, "tilt": 0.6}]}
    return response["signals"][0]["tilt"]


Registry = Mapping[tuple, SelectionPort]
FIXTURES: Registry = {
    ("openai", "gpt-demo"): openai_fixture,
    ("anthropic", "claude-demo"): anthropic_fixture,
}


def valid_score(score):
    return type(score) in (float, int) and -1 <= score <= 1


def stale_reason(now, start, expires, end):
    if not utc(now):
        return "invalid_clock"
    if now < start:
        return "future_input"
    if now >= expires:
        return "expired"
    if now >= end:
        return "forecast_ended"
    return None


def evaluate(recipe: Recipe, observation: Observation, clock: Callable[[], datetime],
             adapters: Registry = FIXTURES) -> Signal:
    start = observation.as_of
    end = start + timedelta(seconds=observation.horizon_seconds)
    expires = start + timedelta(seconds=recipe.ttl_seconds)
    began = clock()
    finished = None

    def result(reason, score=None):
        return Signal(
            observation.symbol, start.isoformat(), observation.horizon_seconds,
            "abstain" if score is None else "ok", score, reason, recipe.version,
            recipe.provider, recipe.model, recipe.contract, observation.event_id,
            observation.source, observation.published_at.isoformat(),
            observation.collected_at.isoformat(), finished.isoformat() if utc(finished) else None,
            start.isoformat(), end.isoformat(), expires.isoformat(), observation.calibration_id)

    reason = stale_reason(began, start, expires, end)
    if reason:
        return result(reason)
    adapter = adapters.get((recipe.provider, recipe.model))
    if adapter is None:
        return result("unavailable")
    try:
        score = adapter(observation)
    except Exception:
        # Never forward raw vendor errors to the decision log.
        return result("adapter_error")
    finished = clock()
    reason = stale_reason(finished, start, expires, end)
    if reason:
        return result(reason)
    if finished < began:
        return result("invalid_clock")
    if not valid_score(score):
        return result("invalid_score")
    return result("accepted", float(score))


def consume(signal: Signal, candidates: Candidates, *, symbol: str, at: datetime,
            forecast_start: datetime, forecast_end: datetime, calibration_id: str) -> Signal:
    """Validate a cached direction against a trading proposal at the decision cutoff."""
    def abstain(reason):
        return replace(signal, status="abstain", score=None, reason=reason)

    if not all(map(utc, (at, forecast_start, forecast_end))):
        return abstain("invalid_clock")
    candidate = candidates.eligible_at(symbol, at)
    if candidate is None:
        return abstain("not_eligible")
    if signal.symbol != symbol or signal.event_id != candidate.event_id or (
            signal.source != candidate.source or signal.published_at != candidate.published_at.isoformat()
            or signal.collected_at != candidate.collected_at.isoformat()):
        return abstain("evidence_mismatch")
    if signal.contract != "signal.v1" or signal.status != "ok" or not valid_score(signal.score):
        return abstain("invalid_signal")
    try:
        origin, start, end, ready, expires = map(datetime.fromisoformat, (
            signal.as_of, signal.forecast_start, signal.forecast_end, signal.available_at,
            signal.expires_at))
    except (TypeError, ValueError):
        return abstain("invalid_signal")
    if (not all(map(utc, (origin, start, end, ready, expires))) or
            not candidate.collected_at <= origin == start <= ready < end or
            (expires - origin).total_seconds() not in TTL_SECONDS or
            type(signal.horizon_seconds) is not int or
            (end - start).total_seconds() != signal.horizon_seconds):
        return abstain("invalid_signal")
    reason = stale_reason(at, start, expires, end)
    if reason:
        return abstain(reason)
    if at < ready:
        return abstain("not_available")
    if (start, end) != (forecast_start, forecast_end):
        return abstain("forecast_mismatch")
    if not nonempty(calibration_id) or signal.calibration_id != calibration_id:
        return abstain("calibration_mismatch")
    return signal


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--timeline", action="store_true", help="Replay candidate and score gates")
    parser.add_argument("--recipe", type=Path,
                        default=Path(__file__).with_name("recipe.json"))
    args = parser.parse_args()
    try:
        recipe = parse_recipe(args.recipe.read_text(encoding="utf-8-sig"))
    except (OSError, TypeError, ValueError):
        parser.error("Invalid recipe file. Check recipe.json for the required fields.")
    instant = datetime(2026, 12, 17, 5, 30, tzinfo=timezone.utc)
    event = Observation("005930", instant, 300, "Synthetic sample event", "demo-001",
                        "fixture", instant - timedelta(seconds=2), instant, "demo-cal-v1")
    ticks = iter((instant, instant + timedelta(seconds=8)))
    signal = evaluate(recipe, event, clock=lambda: next(ticks))
    if not args.timeline:
        print(json.dumps(asdict(signal), indent=2, allow_nan=False))
        return

    included = Candidate(event.symbol, event.event_id, event.source, event.published_at,
                         event.collected_at, instant + timedelta(seconds=2), True,
                         instant + timedelta(seconds=900))
    candidates = Candidates((included, replace(included, symbol="000660", eligible=False)))
    decisions = []
    for seconds in (0, 2, 8, 60, 299, 300, 301, 900):
        at = instant + timedelta(seconds=seconds)
        result = consume(signal, candidates, symbol=event.symbol, at=at,
                         forecast_start=instant, forecast_end=instant + timedelta(seconds=300),
                         calibration_id=event.calibration_id)
        decisions.append(dict(seconds=seconds,
                              eligible=candidates.eligible_at(event.symbol, at) is not None,
                              score=result.score, reason=result.reason))
    print(json.dumps(dict(candidates=asdict(candidates), signal=asdict(signal), replay=decisions),
                     default=datetime.isoformat, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
