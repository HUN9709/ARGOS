"""CLI for explicit single-provider research and offline replay of recorded responses.

No web route imports this command. A comparison never initiates a model request.
"""
from argparse import ArgumentParser
from datetime import datetime, timezone, timedelta
import json
from pathlib import Path
import sys

from argos_compare import (DEFAULT, SECOND, Selection, policy, providers, sources, validate,
                           verify_report)
from argos_replay import (_digest, _serialize, simulate, deterministic, UnsupportedHistory,
                          LEGACY as REPLAY_V1, VERSION as REPLAY_V2)
from app.argos_timing import moment, add_timing_options, timing_from_args


KST = timezone(timedelta(hours=9))


def now():
    return datetime.now(KST).isoformat(timespec="microseconds")


def capture(records, event_id, provider, *, send=False, clock=now, ingest_seq=None):
    """Capture a single response. Never backdate an online result to publication time."""
    if send is not True:
        raise ValueError("공개 자료 전송과 비용 발생에 동의하는 경우에만 --send를 지정하세요.")
    if ingest_seq is not None and (type(ingest_seq) is not int or not 0 <= ingest_seq < 2**53):
        raise ValueError("수신 순번 오류")
    spec = providers.recipe(provider, 1, online=True)
    at = clock()
    data = sources.collect(records, at)
    selected = [e for e in data["events"] if e["event_id"] == event_id]
    if len(selected) != 1 or data["rejected"]:
        raise ValueError("해당 시점의 사건과 입력 출처를 확인하세요.")
    event, = selected
    raw, error = providers.fetch_once(spec, event, send=True)
    available = clock()
    if moment(available) < moment(at):
        raise ValueError("수신 시각 역전")
    signal = policy.normalize(event, spec, raw, at, available=available, error=error)
    # Retain validated facts only, never headers, keys, untrusted error text or raw responses.
    item = dict(event=event, recipe=spec, signal=signal, observed_at=available,
                source="capture.v2", ingest_seq=ingest_seq)
    return dict(item, checksum=_digest(item))


def _check_capture(item, *, match_current=True):
    event, spec, signal = item["event"], item["recipe"], item["signal"]
    if item.get("source") == "capture.v2":
        seq = item["ingest_seq"]
        if ((seq is not None and (type(seq) is not int or not 0 <= seq < 2**53))
                or item["checksum"] != _digest({k:v for k,v in item.items() if k != "checksum"})):
            raise ValueError("응답 기록 검증 실패")
    elif item.get("source") != "capture.v1":
        raise UnsupportedHistory("지원하지 않는 응답 기록 버전")
    if (item["observed_at"] != signal["available_at"]
            or moment(signal["as_of"]) > moment(item["observed_at"])):
        raise ValueError("응답 버전 또는 이용 시각 불일치")
    raw = _serialize({k:signal[k] for k in ("eligible", "score", "reason")})
    expected = policy.normalize(event, spec, raw, signal["as_of"], available=item["observed_at"])
    if signal["status"] == "ok":
        if _serialize(signal) != _serialize(expected):
            raise ValueError("응답 시각 또는 분석 결과 불일치")
    elif signal["status"] != "abstain" or signal["eligible"] is not False or signal["score"] is not None:
        raise ValueError("보류 신호 형식 오류")
    elif any(signal[k] != expected[k] for k in expected if k not in ("status", "reason", "score", "eligible")):
        raise ValueError("보류 신호의 사건·모델 정보 불일치")
    visible = sources.collect(event["evidence"], signal["as_of"])["events"]
    if len(visible) != 1 or _serialize(visible[0]) != _serialize(event):
        raise ValueError("원문 근거와 사건 불일치")
    if match_current and spec != providers.recipe(spec["provider"], 1, online=True):
        raise UnsupportedHistory("현재 레시피가 다릅니다. 기존 기록을 보존하고 당시 버전에서 재계산하세요.")


class Recorded(Selection):
    """Replay captured results at their observed times, never fill in a missing provider."""
    def __init__(self, config, responses):
        validate(config)
        self.config = config
        self.recipe = providers.recipe(config["provider"], 1, online=True)
        self.shadow_recipe = providers.recipe(SECOND[config["provider"]], 1, online=True)
        self.records = []
        self.responses = {}
        self.pairs = {}
        for item in responses:
            _check_capture(item)
            event = item["event"]
            if self.pairs.setdefault(event["event_id"], event) != event:
                raise ValueError("동일 사건의 입력 근거가 일치하지 않습니다.")
            key = event["event_id"], item["recipe"]["provider"]
            if key in self.responses:
                raise ValueError("동일 사건과 공급자의 응답 중복")
            self.responses[key] = item
        for item in self.pairs.values():
            self.records.extend(item["evidence"])
        if not any(p == config["provider"] for _, p in self.responses):
            raise ValueError("지정한 주 모델의 응답이 없습니다.")

    def prepare(self, at, scan, *, input_cutoff=None, cutoff_seq=None, decision_at=None):
        cutoff = moment(input_cutoff or at)
        self.details = sources.collect(self.records, input_cutoff or at, cutoff_seq=cutoff_seq)
        if self.details["rejected"]:
            raise ValueError("재생 중 원문 출처 충돌")
        self.signals = {}
        exclusions = []
        for event in self.details["events"]:
            if event["symbol"] not in scan:
                continue
            results = []
            for spec in (self.recipe, self.shadow_recipe):
                item = self.responses.get((event["event_id"], spec["provider"]))
                signal = None
                if item:
                    received = moment(item["observed_at"])
                    seq = item.get("ingest_seq")
                    # v1 truncated the final second. Its whole uncertainty interval
                    # must have elapsed, even if cutoff has sub-second precision.
                    if item["source"] == "capture.v1" and received <= cutoff < received + timedelta(seconds=1):
                        exclusions.append(dict(event_id=event["event_id"], provider=spec["provider"],
                                               reason="초 단위 구버전 응답 · 마감 전 수신 확인 불가"))
                    elif received < cutoff or (received == cutoff and
                            (cutoff_seq is None or seq is not None and seq <= cutoff_seq)):
                        signal = item["signal"]
                results.append(signal)
            self.signals[event["symbol"]] = tuple(results)
        if exclusions:
            self.details["time_exclusions"] = exclusions
        return self._rank(decision_at or input_cutoff or at)


def historical(dataset, responses, config, *, timing=None, legacy=False):
    selector = Recorded(config, responses)
    if any(e["symbol"] not in dataset["universe"] for e in selector.records):
        raise ValueError("입력 종목이 시장 모집단에 없습니다.")
    result = simulate(dataset, selector=selector, scenario="captured", timing=timing, legacy=legacy)
    result.update(source="replay.captured.v1" if legacy else "replay.captured.v2", captures=responses, config=config,
                  recipe=selector.recipe, shadow_recipe=selector.shadow_recipe,
                  baseline=simulate(dataset, timing=timing, legacy=legacy)["final"], external_calls=0)
    if not legacy:
        result["input_fingerprint"] = _digest([result["dataset_hash"], config, result["timing"], responses])
    result["run_id"] = _digest(deterministic(result))
    return result


def inspect_record(report):
    """Read prior capture formats using their embedded recipes, without a provider."""
    if report["source"] in ("capture.v1", "capture.v2"):
        _check_capture(report, match_current=False)
        return dict(source=report["source"], recipe=report["recipe"], observed_at=report["observed_at"],
                    status=report["signal"]["status"], checksum="checksum" in report and report["source"] == "capture.v2")
    if report["source"] not in ("replay.captured.v1", "replay.captured.v2"):
        raise UnsupportedHistory("지원하지 않는 재생 버전")
    legacy = report["source"] == "replay.captured.v1"
    if (legacy == ("execution_id" in report) or report["version"] != (REPLAY_V1 if legacy else REPLAY_V2)
            or report["dataset_hash"] != _digest(report["dataset"])):
        raise ValueError("재생 원본 버전 또는 검증값 불일치")
    # Both formats included the preliminary market replay ID in the final digest.
    spec = {key:report[key] for key in ("version", "market", "day", "interval", "universe", "scenario",
            "capacity", "interests", "initial_cash", "fee_bps", "tax_bps", "dataset_hash")}
    if not legacy:
        spec["timing"] = report["timing"]
    if _digest(dict(deterministic(report), run_id=_digest(spec))) != report["run_id"]:
        raise ValueError("재생 검증값 불일치")
    for item in report["captures"]:
        _check_capture(item, match_current=False)
    return dict(source=report["source"], recipe=report["recipe"], run_id=report["run_id"],
                final=report["final"], checksum=True)


def verify_research(report):
    if report["source"] == "fixture":
        return verify_report(report)
    if report["source"] not in ("replay.captured.v1", "replay.captured.v2"):
        raise UnsupportedHistory("지원하지 않는 재생 버전")
    inspect_record(report)
    legacy = report["source"] == "replay.captured.v1"
    result = historical(report["dataset"], report["captures"], report["config"],
                        legacy=legacy, timing=report.get("timing"))
    if _serialize(deterministic(result)) != _serialize(deterministic(report)):
        if legacy and any(f.get("time_exclusions") for f in result["frames"]):
            raise UnsupportedHistory("마감과 수신의 선후가 불분명해 엄격 재현 불가")
        raise ValueError("결과 불일치")
    return report["run_id"]


def _read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=providers._unique)


def main():
    parser = ArgumentParser(description="ARGOS 연구용 명령. 주문 권한 없음")
    commands = parser.add_subparsers(dest="task", required=True)
    verify = commands.add_parser("verify", help="내보낸 결과를 네트워크 없이 재계산")
    verify.add_argument("report", type=Path)
    inspect = commands.add_parser("inspect", help="보존된 응답 또는 응답 재생본의 읽기 전용 조회")
    inspect.add_argument("report", type=Path)
    analyze = commands.add_parser("capture", help="선택한 공개 사건 하나를 유료 API에 한 번 전송")
    analyze.add_argument("--records", type=Path, required=True)
    analyze.add_argument("--event-id", required=True)
    analyze.add_argument("--send", action="store_true", help="선택 공급자에 한 번만 전송 허용")
    replay = commands.add_parser("replay", help="저장된 실제 분석 결과를 로컬 시장 데이터에 적용")
    replay.add_argument("--market", type=Path, required=True)
    replay.add_argument("--responses", nargs="+", type=Path, required=True)
    replay.add_argument("--mode", choices=["sequential", "weighted"], default="sequential")
    replay.add_argument("--weight", type=int, default=30)
    add_timing_options(replay)
    for cmd in (analyze, replay):
        cmd.add_argument("--provider", choices=tuple(SECOND), required=True)
        cmd.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        if args.task == "inspect":
            info = inspect_record(_read(args.report))
            print("저장본 조회 · " + ("검증값 일치" if info["checksum"] else "구버전 응답은 자체 검증값이 없어 내부 일관성만 확인"))
            print(_serialize(info))
            return
        if args.task == "verify":
            report = _read(args.report)
            verify_research(report)
            print("비교 기록 대조 통과", report["run_id"])
            return
        if args.output.exists() or not args.output.parent.is_dir():
            raise ValueError("출력 경로를 확인하세요.")
        if args.task == "capture":
            result = capture(_read(args.records), args.event_id, args.provider, send=args.send)
        else:
            cfg = dict(DEFAULT, provider=args.provider, mode=args.mode, weight=args.weight)
            result = historical(_read(args.market), [_read(p) for p in args.responses], cfg,
                                timing=timing_from_args(args))
        with args.output.open("x", encoding="utf-8") as out:
            out.write(_serialize(result)+"\n")
        if args.task == "capture":
            print("분석 상태", result["signal"]["status"])
        else:
            print("재생 완료", result["run_id"])
    except UnsupportedHistory as exc:
        parser.error(str(exc))
    except (KeyError, TypeError, ValueError, OSError, OverflowError, RecursionError, AttributeError):
        parser.error("공개 자료, API 전송 옵션과 환경변수, 설정 또는 입출력 파일을 확인하세요.")


if __name__ == "__main__":
    main()
