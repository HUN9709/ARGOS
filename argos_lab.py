"""Offline experiment worker, isolated storage and reproducibility CLI."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
import threading
from uuid import uuid4
import zlib

from app.argos_experiment import SEEDS, VERSION, experiment as local_experiment, performance, providers
from app.argos_workers import compute
from argos_replay import _digest, _serialize, UnsupportedHistory
from app.argos_scope import guard_archive
from app.argos_timing import add_timing_options, normalize_timing, timing_from_args


LEGACY = "argos-lab.v1"


def experiment(scenario, progress, **options):
    return compute("lab", dict(scenario=scenario, **options), progress)


def _compatible(report):
    return report["version"] == VERSION and report["seeds"] == list(SEEDS)


def _summary(report):
    if report["version"] not in (VERSION, LEGACY):
        raise UnsupportedHistory("지원하지 않는 실험 형식입니다. 당시 버전으로 확인하세요.")
    if report["version"] == VERSION:
        if (report["run_id"] != report["execution_id"]
                or normalize_timing(report["timing"]) != report["timing"]):
            raise ValueError("실행 ID 또는 시간 설정 불일치")
    if _compatible(report) and report["gate"] != performance.gate(
            report["runs"], SEEDS, report["gaps"]):
        raise ValueError("고정 평가 기준 불일치")
    return report


def _check(archive):
    report = archive["summary"]
    if (archive["checksum"] != _digest({k:v for k,v in archive.items() if k != "checksum"})
            or report["data_digest"] != _digest(archive["dataset"])
            or report["model_digest"] != _digest(archive["checkpoints"])):
        raise ValueError("실험 파일의 버전 또는 검증값 불일치")
    _summary(report)


def _reproducible(archive):
    """Exclude elapsed time fields from economic comparisons. Original timings remain checksummed."""
    def subset(value):
        if isinstance(value, dict):
            return {k:subset(v) for k,v in value.items() if k not in (
                "run_id","execution_id","checksum","inference_ms","elapsed_ms","p95_ms","gate")}
        if isinstance(value, list):
            return [subset(v) for v in value]
        return value
    return _digest(subset(archive))


def _recorded(responses, config):
    from argos_research import Recorded
    selector = Recorded(config, responses)
    selector.captures = responses
    return selector


def verify(archive):
    _check(archive)
    report = archive["summary"]
    if not _compatible(report):
        raise UnsupportedHistory("이전 실험은 조회만 가능합니다. 당시 버전에서 재훈련하세요.")
    scenario = report["scenario"]
    selector = (_recorded(archive["captures"],archive["selection_config"])
                if "captures" in archive else None)
    repeated = local_experiment(scenario, dataset=archive["dataset"] if scenario=="custom" else None,
                          recorded=selector, timing=report["timing"])
    if _reproducible(archive) != _reproducible(repeated):
        raise ValueError("재훈련 결과 또는 계좌 판단 기록 불일치")
    return archive["summary"]["run_id"]


class Lab:
    """A single job per app. The worker owns its connections and cannot reach the paper session."""
    def __init__(self, db):
        self.path = None if str(db) == ":memory:" else Path(str(db)+".lab.sqlite3")
        self.lock = threading.Lock()
        self.thread = None
        self.payload = None
        self.state = dict(status="idle", progress=0, message="", report=None, error="")
        self.loaded = False

    def _reader(self):
        conn = sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=.5)
        try:
            guard_archive(conn, self.path)
        except BaseException:
            conn.close()
            raise
        return conn

    def read_summary(self, run_id=None):
        if not self.path or not self.path.exists():
            return None
        with closing(self._reader()) as conn:
            if run_id is None:
                row = conn.execute("SELECT id,summary,checksum FROM runs ORDER BY rowid DESC LIMIT 1").fetchone()
            else:
                row = conn.execute("SELECT id,summary,checksum FROM runs WHERE id=?", (run_id,)).fetchone()
        if row:
            if _digest(row[1]) != row[2]:
                raise ValueError("요약 검증 실패")
            report = json.loads(row[1],object_pairs_hook=providers._unique)
            if report["run_id"] != row[0]:
                raise ValueError("실행 식별자 불일치")
            return _summary(report)
        return None

    def recent(self):
        if not self.path or not self.path.exists():
            return []
        with closing(self._reader()) as conn:
            return [key for key, in conn.execute("SELECT id FROM runs ORDER BY rowid DESC LIMIT 20")]

    def status(self):
        with self.lock:
            if not self.loaded:
                try:
                    report = self.read_summary()
                    if report:
                        self.state.update(status="done",progress=100,message="저장된 실험",report=report)
                except UnsupportedHistory as exc:
                    self.state.update(status="failed",error=str(exc))
                except (sqlite3.Error, OSError, ValueError, KeyError, TypeError):
                    self.state.update(status="failed",error="이전 실험을 읽을 수 없습니다. 기록을 보존하세요.")
                self.loaded = True
            return dict(self.state)

    def start(self, scenario, timing=None):
        if scenario not in ("normal","gap","delay"):
            raise ValueError("실험 종류 오류")
        if timing is not None:
            timing = normalize_timing(timing)
        with self.lock:
            if self.state["status"] == "running":
                return None
            self.loaded = True
            self.state = dict(status="running",progress=0,message="실험 준비 중",report=None,error="")
            self.thread = threading.Thread(target=self._run,args=(scenario,timing),name="ARGOS-lab")
            self.thread.start()
            return dict(self.state)

    def _progress(self, progress, message):
        with self.lock:
            self.state.update(progress=progress,message=message)

    def _write(self, scenario, report=None, data=None, failure=None):
        if self.path is None:
            return
        with closing(sqlite3.connect(self.path,timeout=1)) as conn, conn:
            guard_archive(conn, self.path, create=True)
            conn.execute("CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, summary TEXT NOT NULL, "
                         "checksum TEXT NOT NULL, archive BLOB NOT NULL)")
            conn.execute("CREATE TABLE IF NOT EXISTS failures (id TEXT PRIMARY KEY, scenario TEXT, reason TEXT)")
            if failure:
                conn.execute("INSERT INTO failures VALUES (?,?,?)",(uuid4().hex,scenario,failure))
            else:
                summary = _serialize(report)
                conn.execute("INSERT INTO runs VALUES (?,?,?,?)",
                             (report["run_id"],summary,_digest(summary),zlib.compress(data,3)))

    def _run(self, scenario, timing):
        try:
            options = {} if timing is None else dict(timing=timing)
            archive = experiment(scenario,progress=self._progress,**options)
            report = archive["summary"]
            data = _serialize(archive).encode()
            self._write(scenario,report,data)
            with self.lock:
                self.payload = data
                self.state.update(status="done",report=report,progress=100,message="평가 완료")
        except Exception as exc:
            error = "실험 실패 · "+type(exc).__name__
            if scenario == "delay" and timing is not None and timing["wait_ms"] < 1000:
                error = "시세가 입력 마감 후에 도착했습니다. 입력 대기를 1,000ms 이상으로 조정하세요."
            try:
                self._write(scenario,failure=error)
            except (sqlite3.Error, OSError):
                error += " · 결과 저장 경로 확인 필요"
            with self.lock:
                self.state.update(status="failed",error=error,message="")

    def export(self, run_id):
        with self.lock:
            report = self.state["report"]
            if self.payload and report and run_id == report["run_id"]:
                return self.payload
        if self.path and self.path.exists():
            with closing(self._reader()) as conn:
                row = conn.execute("SELECT archive FROM runs WHERE id=?",(run_id,)).fetchone()
            if row:
                data = zlib.decompress(row[0])
                archive = json.loads(data)
                _check(archive)
                if archive["summary"]["run_id"] == run_id:
                    return data
        raise ValueError("실험 기록을 찾지 못했습니다.")

    def close(self):
        if self.thread:
            self.thread.join()


def main():
    parser = argparse.ArgumentParser(description="ARGOS 오프라인 Q학습 실험과 결과 대조")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--scenario", choices=("normal","gap","delay"))
    group.add_argument("--inspect", type=Path, help="저장된 실험 JSON의 원본 검증과 읽기 전용 조회")
    add_timing_options(parser)
    group.add_argument("--market", type=Path, help="universe와 sessions를 포함하는 JSON")
    group.add_argument("--verify", type=Path, help="내보낸 JSON을 읽고 재학습 및 대조")
    parser.add_argument("--responses", nargs="+", type=Path)
    parser.add_argument("--provider", choices=("openai","anthropic"))
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    def read(path):
        return json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=providers._unique)
    if (bool(args.provider) != bool(args.responses)) or (args.responses and not args.market):
        parser.error("저장된 응답은 --market, --provider, --responses를 함께 지정하세요.")
    try:
        timing = timing_from_args(args)
        if (args.verify or args.inspect) and (args.output or timing is not None):
            parser.error("과거 기록의 입력 조건과 출력 경로는 바꿀 수 없습니다.")
        if args.inspect:
            archive = read(args.inspect)
            _check(archive)
            s = archive["summary"]
            print(s["version"], s["run_id"], s["scenario"], s["gate"]["decision"])
            print("저장본 검증 통과 · 재훈련은 --verify로 별도 확인" if _compatible(s)
                  else "저장본 검증 통과 · 이전 버전 조회 전용")
            for run in s["runs"]:
                m = run["metrics"]
                print(run["period"],run["seed"],run["strategy"],m["profit"],"원",m["count"],"건")
            return
        if args.verify:
            print("재훈련과 결과 대조 통과",verify(read(args.verify)))
            return
        selector = (_recorded([read(p) for p in args.responses],
                              dict(provider=args.provider,mode="sequential",weight=30))
                    if args.responses else None)
        result = local_experiment("custom" if args.market else (args.scenario or "normal"),
                            dataset=read(args.market) if args.market else None, recorded=selector, timing=timing)
        if args.output:
            with args.output.open("x",encoding="utf-8") as f:
                f.write(_serialize(result))
        s = result["summary"]
        print(s["run_id"], s["gate"]["decision"])
        print("시점 설정",s["timing"],"유효 관찰",s["observations"])
        for run in s["runs"]:
            m = run["metrics"]
            print(run["period"],run["seed"],run["strategy"],m["profit"],"원",m["count"],"건")
    except UnsupportedHistory as exc:
        parser.error(str(exc))
    except (KeyError,TypeError,ValueError,ArithmeticError,OSError,AttributeError,sqlite3.Error):
        parser.error("입력 자료, 실험 검증값, 시간 구간 및 출력 경로를 확인하세요.")


if __name__ == "__main__":
    main()
