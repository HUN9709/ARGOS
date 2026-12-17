"""Isolated selection experiment. The web UI can only run local fixtures."""
from datetime import datetime, timedelta
import json
import sqlite3

from argos_modules import load
from argos_replay import INTERESTS, _digest, _serialize, simulate
from argos_samples import START, sample


sources = load("data.sources")
providers = load("ai.providers")
policy = load("investment.selection")
DEFAULT = dict(provider="openai", mode="sequential", weight=30)
SCENARIOS = ("normal", "timeout", "invalid", "expired", "mismatch")
SECOND = {"openai": "anthropic", "anthropic": "openai"}
VERSION = "selection-comparison.v1"

# Scripted answers exercise disagreement, an ineligible candidate and a watch-only signal.
# Eligibility is independent of direction. These are not model predictions.
ANSWERS = {
    "plant": ((True, -.80), (True, .35)),
    "memory": ((True, .45), (False, -.25)),
    "search": ((True, .75), (True, .55)),
    "vehicle": ((False, -.10), (True, .65)),
    "chemistry": ((True, .30), (True, .50)),
    "social": ((True, .85), (False, .05)),
}


def sample_records():
    def record(key, symbol, kind, title, minute, delay=0):
        published = START + timedelta(minutes=minute)
        received = published + timedelta(minutes=delay)
        label = {"disclosure": "가상 공시", "news": "가상 경제뉴스", "sns": "가상 SNS"}[kind]
        return dict(id=kind+"-"+key, event_id=key, symbol=symbol, source=label, kind=kind,
                    title=title, occurred=published.isoformat(), collected=received.isoformat(),
                    available=received.isoformat())
    return [
        record("plant", "005930", "disclosure", "신규 생산 설비 가동 일정 조정", -13),
        record("plant", "005930", "news", "생산 설비 일정 조정 보도", -12),
        record("plant", "005930", "sns", "생산 일정 변경 관련 게시물", -11),
        record("memory", "000660", "news", "메모리 공급 계약 소식", -1),
        record("search", "035420", "news", "검색 서비스 개편 발표", -2, 3),
        record("vehicle", "005380", "disclosure", "해외 판매 계약 공시", 3),
        record("chemistry", "051910", "disclosure", "소재 개발 협약", 9),
        record("social", "035720", "sns", "신규 기능 체험 후기", 13),
    ]


def validate(config):
    if (not isinstance(config, dict) or config.keys() != DEFAULT.keys()
            or config["provider"] not in ("openai", "anthropic")
            or config["mode"] not in ("sequential", "weighted")
            or type(config["weight"]) is not int or not 0 <= config["weight"] <= 100):
        raise ValueError("공급자와 조율 설정을 확인하세요.")


def _local_signal(event, recipe, at, scenario):
    member, score = ANSWERS[event["event_id"]][int(recipe["provider"] == "anthropic")]
    raw = providers.fixture(recipe, member, score, "모의 분석 · " + ("감시 후보" if member else "후보 제외"))
    error = None
    if event["event_id"] == "plant":
        if scenario == "timeout":
            raw, error = None, "timeout"
        elif scenario == "invalid":
            raw = '{"eligible":true,"score":2,"reason":"범위 초과"}'
        elif scenario == "expired":
            at = (START - timedelta(minutes=10)).isoformat()
        elif scenario == "mismatch":
            recipe = dict(recipe, calibration_id="incompatible.v2")
    return policy.normalize(event, recipe, raw, at, error=error)


class Selection:
    """Evaluate each new event once. Only the primary can nominate a candidate."""
    def __init__(self, config, version, scenario):
        self.config = config
        self.scenario = scenario
        self.records = sample_records()
        self.recipe = providers.recipe(config["provider"], version)
        self.shadow_recipe = providers.recipe(SECOND[config["provider"]], version)
        self.pairs = {}

    def analyze(self, event, at):
        return (_local_signal(event, self.recipe, at, self.scenario),
                _local_signal(event, self.shadow_recipe, at, "normal"))

    def prepare(self, at, scan):
        self.details = sources.collect(self.records, at)
        self.signals = {}
        for event in self.details["events"]:
            symbol = event["symbol"]
            if symbol not in scan:
                continue
            key = event["event_id"]
            if key not in self.pairs:
                self.pairs[key] = self.analyze(event, at)
            # The newest visible event supersedes the old one even if analysis fails.
            self.signals[symbol] = self.pairs[key]
        return self._rank(at)

    def _rank(self, at):
        ordered = sorted(self.signals, key=lambda s: ((self.signals[s][0] or {}).get("as_of", ""), s),
                         reverse=True)
        primary = [s for s in ordered if policy.eligible(self.signals[s][0], at)][:2]
        self.observers = [s for s in ordered if policy.eligible(self.signals[s][1], at)][:2]
        self.details["shadow_candidates"] = self.observers
        return primary

    def check(self, symbol, at, proposal, within_limits):
        primary, shadow = self.signals.get(symbol, (None, None))
        if primary:
            primary = dict(primary, current=policy.eligible(primary, at))
        if shadow:
            shadow = dict(shadow, current=policy.eligible(shadow, at))
        # The reference direction is a preset for comparison, never an inferred probability.
        target = proposal["target_bps"]
        score = None if target is None else (.60 if target else -.60)
        trade = dict(symbol=symbol, as_of=at, available_at=at, horizon_seconds=300,
                     expires_at=(datetime.fromisoformat(at) + timedelta(minutes=5)).isoformat(),
                     calibration_id="raw-direction-5m.v1", score=score)
        checked = policy.review(primary, proposal, trade, at, mode=self.config["mode"],
                                weight=self.config["weight"], within_limits=within_limits)
        final = proposal
        if not checked["passed"] and proposal["intent"] == "target":
            final = dict(intent="missing", target_bps=None, reason=checked["reason"])
        elif primary and not primary["current"] and proposal["intent"] != "target":
            if primary["status"] != "ok":
                checked["reason"] = primary["reason"]
            elif primary["eligible"]:
                checked["reason"] = "후보 자격 만료 · 신규 진입 보류"
        return final, dict(primary=primary, shadow=shadow, proposal=proposal, trade=trade,
                           trade_score=score, review=checked)


def compare(config, version, scenario="normal"):
    validate(config)
    if scenario not in SCENARIOS:
        raise ValueError("등록되지 않은 비교 시나리오입니다.")
    strategy = Selection(config, version, scenario)
    market = sample()
    baseline = simulate(market, scenario="normal", interests=INTERESTS)
    result = simulate(market, scenario=scenario, interests=INTERESTS, selector=strategy)
    result.update(version=VERSION, config=dict(config), recipe=strategy.recipe,
                  shadow_recipe=strategy.shadow_recipe, records=strategy.records,
                  baseline=baseline["final"], baseline_id=baseline["run_id"],
                  external_calls=0, source="fixture")
    result["run_id"] = _digest(result)
    return result


def verify_report(report):
    """Compare every decision, not just the final balance or a client-provided hash."""
    actual = compare(report["config"], report["recipe"]["version"], report["scenario"])
    if _serialize(report) != _serialize(actual):
        raise ValueError("재생한 비교 기록과 일치하지 않습니다.")


def _check_candidate(report):
    """Only complete, repeatable offline runs may become a new active recipe."""
    for frame in report["frames"]:
        for row in frame["rows"]:
            if any(s is not None and s["status"] != "ok" for s in (row["primary"], row["shadow"])):
                raise ValueError("모델 응답 검증 실패")
            if row["status"] == "filled":
                if (not row["review"]["passed"] or row["qty"] > row["approved_qty"]
                        or (row["side"] == "buy" and row["symbol"] not in frame["candidates"])):
                    raise ValueError("주문 근거 또는 한도 검증 실패")
    verify_report(report)


def _revision(config, version, action, previous, report):
    summary = dict(config, version=version, action=action, parent=previous, run_id=report["run_id"],
                   recipe=report["recipe"], shadow_recipe=report["shadow_recipe"])
    return dict(summary, digest=_digest(summary))


class Comparisons:
    """One immutable history per paper file, isolated from order and replay databases."""
    def __init__(self, path):
        self.path = ":memory:" if str(path) == ":memory:" else str(path)+".models.sqlite3"
        self.db = None

    def close(self):
        if self.db is not None:
            self.db.close()
            self.db = None

    def _open(self):
        if self.db is None:
            conn = sqlite3.connect(self.path, timeout=.5)
            try:
                conn.execute("CREATE TABLE IF NOT EXISTS revisions (version INTEGER PRIMARY KEY, "
                             "entry TEXT NOT NULL, report TEXT NOT NULL)")
            except BaseException:
                conn.close()
                raise
            self.db = conn
        return self.db

    @staticmethod
    def _append(conn, config, action, history, report):
        entry = _revision(config, len(history)+1, action,
                          history[-1]["digest"] if history else "", report)
        conn.execute("INSERT INTO revisions VALUES (?,?,?)",
                     (entry["version"], _serialize(entry), _serialize(report)))
        history.append(entry)

    @staticmethod
    def _history(conn):
        history = []
        try:
            for version, text in conn.execute("SELECT version, entry FROM revisions ORDER BY version"):
                entry = json.loads(text)
                config = {k: entry[k] for k in DEFAULT}
                validate(config)
                previous = history[-1]["digest"] if history else ""
                if (version != len(history)+1 or version != entry["version"] or entry["parent"] != previous
                        or entry["digest"] != _digest({k:v for k,v in entry.items() if k != "digest"})
                        or entry["recipe"] != providers.recipe(config["provider"], version)
                        or entry["shadow_recipe"] != providers.recipe(SECOND[config["provider"]], version)):
                    raise ValueError
                history.append(entry)
        except (KeyError, ValueError, TypeError) as exc:
            raise sqlite3.DatabaseError("모델 변경 이력 오류") from exc
        return history

    def request(self, body=None):
        if body is not None:
            if (not isinstance(body, dict) or set(body) != {*DEFAULT, "version", "action", "scenario"}
                    or body["action"] not in ("preview", "apply", "rollback")
                    or type(body["version"]) is not int or body["scenario"] not in SCENARIOS):
                raise ValueError("비교 명령을 확인하세요.")
            validate({k:body[k] for k in DEFAULT})
        with self._open() as conn:
            conn.execute("BEGIN IMMEDIATE")
            history = self._history(conn)
            if not history:
                self._append(conn, DEFAULT, "initial", history, compare(DEFAULT, 1))
            version = len(history)
            current = {k:history[-1][k] for k in DEFAULT}
            action = body["action"] if body else "read"
            if body and body["version"] != version:
                raise ValueError("다른 화면에서 설정이 바뀌었습니다. 최신 설정을 불러오세요.")
            if action == "read":
                report = compare(current, version)
                self._match(conn, history[-1], report)
            elif action == "preview":
                report = compare({k:body[k] for k in DEFAULT}, version+1, body["scenario"])
            else:
                if action == "rollback":
                    if version < 2:
                        raise ValueError("복귀할 이전 조합이 없습니다.")
                    config = {k:history[-2][k] for k in DEFAULT}
                    self._match(conn, history[-2], compare(config, version-1))
                else:
                    config = {k:body[k] for k in DEFAULT}
                    if body["scenario"] != "normal" or config == current:
                        raise ValueError("정상 시나리오에서 변경한 조합만 적용할 수 있습니다.")
                self._match(conn, history[-1], compare(current, version))
                report = compare(config, version+1)
                _check_candidate(report)
                self._append(conn, config, action, history, report)
                current = config
            return dict(version=len(history), active=current, can_rollback=len(history) > 1,
                        history=history[-20:], report=report)

    @staticmethod
    def _match(conn, entry, report):
        saved = conn.execute("SELECT report FROM revisions WHERE version=?", (entry["version"],)).fetchone()
        if not saved or entry["run_id"] != report["run_id"] or saved[0] != _serialize(report):
            raise sqlite3.DatabaseError("기존 비교 기록과 일치하지 않습니다.")
