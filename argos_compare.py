"""Isolated selection experiment. The web UI can only run local fixtures."""
from contextlib import closing
from datetime import timedelta
import json
from pathlib import Path
import sqlite3

from app.argos_modules import load
from argos_replay import (INTERESTS, LEGACY as REPLAY_LEGACY, UnsupportedHistory, _digest,
                          _serialize, deterministic, lookup_decision, simulate)
from app.argos_samples import START, sample
from app.argos_scope import guard_archive
from app.argos_timing import moment


sources = load("data.sources")
providers = load("ai.providers")
policy = load("investment.selection")
DEFAULT = dict(provider="openai", mode="sequential", weight=30)
SCENARIOS = ("normal", "timeout", "invalid", "expired", "mismatch")
SECOND = {"openai": "anthropic", "anthropic": "openai"}
LEGACY = "selection-comparison.v1"
VERSION = "selection-comparison.v2"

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

    def prepare(self, at, scan, *, input_cutoff=None, cutoff_seq=None, decision_at=None):
        cutoff = input_cutoff or at
        self.details = sources.collect(self.records, cutoff, cutoff_seq=cutoff_seq)
        self.signals = {}
        for event in self.details["events"]:
            symbol = event["symbol"]
            if symbol not in scan:
                continue
            key = event["event_id"]
            if key not in self.pairs:
                self.pairs[key] = self.analyze(event, cutoff)
            # The newest visible event supersedes the old one even if analysis fails.
            self.signals[symbol] = self.pairs[key]
        return self._rank(decision_at or cutoff)

    def _rank(self, at):
        ordered = sorted(self.signals, key=lambda s: (self.signals[s][0] is not None,
                         moment(self.signals[s][0]["as_of"]) if self.signals[s][0] else None, s),
                         reverse=True)
        primary = [s for s in ordered if policy.eligible(self.signals[s][0], at)][:2]
        self.observers = [s for s in ordered if policy.eligible(self.signals[s][1], at)][:2]
        self.details["shadow_candidates"] = self.observers
        return primary

    def check(self, symbol, at, proposal, within_limits, *, input_cutoff=None,
              decision_at=None, order_at=None):
        cutoff = input_cutoff or at
        completed = decision_at or cutoff
        check_at = order_at or completed
        primary, shadow = self.signals.get(symbol, (None, None))
        if primary:
            primary = dict(primary, current=policy.eligible(primary, check_at))
        if shadow:
            shadow = dict(shadow, current=policy.eligible(shadow, check_at))
        # The reference direction is a preset for comparison, never an inferred probability.
        target = proposal["target_bps"]
        score = None if target is None else (.60 if target else -.60)
        trade = dict(symbol=symbol, as_of=cutoff, available_at=completed, horizon_seconds=300,
                     expires_at=(moment(cutoff) + timedelta(minutes=5)).isoformat(),
                     calibration_id="raw-direction-5m.v1", score=score)
        checked = policy.review(primary, proposal, trade, check_at, mode=self.config["mode"],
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


def compare(config, version, scenario="normal", *, timing=None, legacy=False):
    validate(config)
    if scenario not in SCENARIOS:
        raise ValueError("등록되지 않은 비교 시나리오입니다.")
    strategy = Selection(config, version, scenario)
    market = sample()
    baseline = simulate(market, scenario="normal", interests=INTERESTS, timing=timing, legacy=legacy)
    result = simulate(market, scenario=scenario, interests=INTERESTS, selector=strategy,
                      timing=timing, legacy=legacy)
    result.update(version=LEGACY if legacy else VERSION, config=dict(config), recipe=strategy.recipe,
                  shadow_recipe=strategy.shadow_recipe, records=strategy.records,
                  baseline=baseline["final"], baseline_id=baseline["run_id"],
                  external_calls=0, source="fixture")
    if not legacy:
        result["input_fingerprint"] = _digest(dict(market=result.pop("run_id"), config=config,
            recipe=strategy.recipe, shadow_recipe=strategy.shadow_recipe,
            records=strategy.records, answers=ANSWERS))
    result["run_id"] = _digest(deterministic(result))
    return result


def _current(report):
    provider, version = report["provider"], report["version"]
    try:
        return (report["recipe"] == providers.recipe(provider, version)
                and report["shadow_recipe"] == providers.recipe(SECOND[provider], version))
    except ValueError:
        return False


def _check_digest(report):
    content = deterministic(report)
    found = content.pop("run_id")
    if report["version"] == LEGACY:
        # v1 hashed the embedded replay's ID as part of the original comparison payload.
        replay = {k:report[k] for k in ("market", "day", "interval", "universe", "scenario",
                  "capacity", "interests", "initial_cash", "fee_bps", "tax_bps", "dataset_hash")}
        content["run_id"] = _digest(dict(replay, version=REPLAY_LEGACY))
    elif report["version"] != VERSION:
        raise UnsupportedHistory("재계산 불가 · 지원하지 않는 비교 버전입니다.")
    if ((report["version"] == LEGACY) == ("execution_id" in report) or _digest(content) != found):
        raise ValueError("비교 기록의 버전 또는 검증값이 일치하지 않습니다.")


def verify_report(report):
    """Compare every decision, not just the final balance or a client-provided hash."""
    _check_digest(report)
    config, revision = report["config"], report["recipe"]["version"]
    validate(config)
    if not _current(dict(**config, version=revision, recipe=report["recipe"],
                         shadow_recipe=report["shadow_recipe"])):
        raise UnsupportedHistory("재계산 불가 · 당시 모델·프롬프트·보정 기준을 확인하세요.")
    actual = compare(config, revision, report["scenario"], timing=report.get("timing"),
                     legacy=report["version"] == LEGACY)
    if _serialize(deterministic(report)) != _serialize(deterministic(actual)):
        raise ValueError("재생한 비교 기록과 일치하지 않습니다.")


def _checked(report):
    if report["version"] not in (LEGACY, VERSION):
        raise UnsupportedHistory("재계산 불가 · 지원하지 않는 비교 버전입니다.")
    try:
        verify_report(report)
    except UnsupportedHistory as exc:
        # The stored report and digest are intact, but cannot be re-applied.
        return report, dict(recalculable=False, reason=str(exc))
    return report, dict(recalculable=True, reason="")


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
    if "execution_id" in report:
        summary.update(execution_id=report["execution_id"], input_fingerprint=report["input_fingerprint"])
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
                guard_archive(conn, self.path, create=True)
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
                entry = json.loads(text, object_pairs_hook=providers._unique)
                config = {k: entry[k] for k in DEFAULT}
                validate(config)
                previous = history[-1]["digest"] if history else ""
                if (version != len(history)+1 or version != entry["version"] or entry["parent"] != previous
                        or entry["digest"] != _digest({k:v for k,v in entry.items() if k != "digest"})
                        or entry["recipe"]["version"] != version or entry["shadow_recipe"]["version"] != version
                        or entry["recipe"]["provider"] != config["provider"]
                        or entry["shadow_recipe"]["provider"] != SECOND[config["provider"]]):
                    raise ValueError
                history.append(entry)
        except (KeyError, ValueError, TypeError) as exc:
            raise sqlite3.DatabaseError("모델 변경 이력 오류") from exc
        return history

    @staticmethod
    def _saved(conn, entry):
        """Read the pinned record. Never reinterpret an old recipe as today's model."""
        row = conn.execute("SELECT report FROM revisions WHERE version=?", (entry["version"],)).fetchone()
        try:
            report = json.loads(row[0], object_pairs_hook=providers._unique)
            if (report["source"] != "fixture" or report["scenario"] != "normal"
                    or report["external_calls"] != 0):
                raise ValueError
            config = report["config"]
            validate(config)
            expected = _revision(config, entry["version"], entry["action"], entry["parent"], report)
            if _serialize(expected) != _serialize(entry):
                raise ValueError
            return _checked(report)
        except UnsupportedHistory:
            raise
        except (KeyError, ValueError, TypeError, OverflowError) as exc:
            raise sqlite3.DatabaseError("기존 비교 기록과 일치하지 않습니다.") from exc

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
            report, status = self._saved(conn, history[-1])
            if action == "preview":
                report = compare({k:body[k] for k in DEFAULT}, version+1, body["scenario"])
                # Previews are independent runs and never advance the active recipe.
                conn.execute("CREATE TABLE IF NOT EXISTS previews (execution_id TEXT PRIMARY KEY, "
                             "checksum TEXT NOT NULL, report TEXT NOT NULL)")
                conn.execute("INSERT INTO previews VALUES (?,?,?)",
                             (report["execution_id"], _digest(report), _serialize(report)))
            elif action != "read":
                if action == "rollback":
                    if version < 2:
                        raise ValueError("복귀할 이전 조합이 없습니다.")
                    config = {k:history[-2][k] for k in DEFAULT}
                    _, previous_status = self._saved(conn, history[-2])
                    if not previous_status["recalculable"]:
                        raise UnsupportedHistory("당시 레시피를 재계산할 수 없어 복원하지 않았습니다.")
                else:
                    config = {k:body[k] for k in DEFAULT}
                    if body["scenario"] != "normal" or (config == current and status["recalculable"]):
                        raise ValueError("정상 시나리오에서 변경한 조합만 적용할 수 있습니다.")
                report = compare(config, version+1)
                _check_candidate(report)
                self._append(conn, config, action, history, report)
                current = config
                status = dict(recalculable=True, reason="")
            return dict(version=len(history), active=current, history_status=status,
                        can_rollback=len(history) > 1 and _current(history[-2]),
                        history=history[-20:], report=report)


def read_execution(archive, identity):
    """Look up an applied or preview run without creating a database or revising recipes."""
    uri = Path(archive).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=.5)) as conn:
        guard_archive(conn, archive)
        for entry in Comparisons._history(conn):
            if entry.get("execution_id", entry["run_id"]) == identity:
                return Comparisons._saved(conn, entry)
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='previews'").fetchone():
            row = conn.execute("SELECT report, checksum FROM previews WHERE execution_id=?",
                               (identity,)).fetchone()
            if row:
                report = json.loads(row[0], object_pairs_hook=providers._unique)
                if report["execution_id"] != identity or _digest(report) != row[1]:
                    raise ValueError("저장된 미리 보기와 검증값이 일치하지 않습니다.")
                return _checked(report)
    raise ValueError("비교 실행을 찾을 수 없습니다.")


if __name__ == "__main__":
    import argparse
    import sys

    parser = argparse.ArgumentParser(description="저장된 모의 비교 실행과 판단 조회")
    parser.add_argument("--archive", type=Path, required=True, help="읽기 전용 .models.sqlite3 경로")
    parser.add_argument("--execution-id", required=True, help="개별 실행 ID 또는 4.5.1 이전 기록의 run_id")
    parser.add_argument("--decision-id", help="조회한 실행에서 한 판단만 추출")
    parser.add_argument("--output", type=Path, help="새 결과 파일 경로")
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        report, status = read_execution(args.archive, args.execution_id)
        if not status["recalculable"]:
            print(status["reason"], file=sys.stderr)
        if args.decision_id is not None:
            report = lookup_decision(report, args.decision_id)
        if args.output:
            with args.output.open("x", encoding="utf-8") as out:
                out.write(_serialize(report)+"\n")
            print("비교 기록 저장", args.execution_id)
        else:
            print(_serialize(report))
    except (ValueError, KeyError, OSError, TypeError, OverflowError, sqlite3.Error) as exc:
        parser.error(str(exc))
