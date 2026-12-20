"""One offline diagnostics worker per application scope and its immutable export history."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
import sys
import threading
import zlib

from argos_replay import _digest, _serialize
from app.argos_shadow import VERSION, diagnose as local_diagnose, providers, validate
from app.argos_workers import compute


def diagnose(**options):
    return compute("shadow", options)


def _checked(payload):
    archive = json.loads(payload, object_pairs_hook=providers._unique)
    report = archive["report"]
    if (report["version"] != VERSION or report["source"] != "synthetic"
            or report["external_calls"] != 0 or report["promoted"] is not False
            or not re.fullmatch("[a-f0-9]{32}", report["run_id"])
            or archive["checksum"] != _digest({k:v for k,v in archive.items() if k != "checksum"})):
        raise ValueError("진단 기록 버전 또는 검증값 불일치")
    return archive


def _content(archive):
    # The original export retains measured timings, covered by its checksum.
    report = dict(archive["report"])
    report.pop("run_id")
    accounts = []
    for account in report["accounts"]:
        times = {"avg_ms","max_ms","p95_ms"}
        metrics = {k:v for k,v in account["metrics"].items() if k not in times}
        accounts.append(dict(account, metrics=metrics))
    logs = {key:[dict(step, rows=[{k:v for k,v in row.items() if k!="inference_ms"}
                                   for row in step["rows"]]) for step in journal]
            for key, journal in archive["logs"].items()}
    return _digest(dict(archive, checksum=None, report=dict(report,accounts=accounts), logs=logs))


def verify(payload):
    saved = _checked(payload)
    report = saved["report"]
    rebuilt = local_diagnose(**{k:report[k] for k in ("scenario","period","seed")})
    if _content(saved) != _content(rebuilt):
        raise ValueError("재생한 계좌와 판단 기록이 일치하지 않습니다.")
    return report["run_id"]


def _state(status, report=None, error=""):
    return dict(status=status, report=report, error=error, recent=[])


class Diagnostics:
    """The worker never receives a reference to the active Session or paper ledger."""
    def __init__(self, scope, ledger_id):
        self.scope_id = _digest([scope.context("research").namespace("history"), ledger_id, "shadow"])
        self.path = None if str(scope.db) == ":memory:" else Path(str(scope.db)+".shadow.sqlite3")
        self.lock = threading.Lock()
        self.thread = None
        self.state = _state("idle")
        self.payload = None

    def _reader(self):
        return sqlite3.connect(self.path.resolve().as_uri()+"?mode=ro", uri=True, timeout=.5)

    def _record(self, report, payload):
        if not self.path:
            return
        packed = zlib.compress(payload, 3)
        summary = _serialize(report)
        with closing(sqlite3.connect(self.path,timeout=1)) as conn, conn:
            conn.execute("CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, scope TEXT NOT NULL, "
                         "summary TEXT NOT NULL, digest TEXT NOT NULL, archive BLOB NOT NULL)")
            conn.execute("INSERT INTO runs VALUES (?,?,?,?,?)",
                         (report["run_id"], self.scope_id, summary, _digest(summary), packed))

    def _history(self, state, run_id):
        if not self.path or not self.path.exists():
            if run_id and (not state["report"] or state["report"]["run_id"] != run_id):
                raise ValueError("없는 실행")
            return state
        with closing(self._reader()) as conn:
            ids = [key for key, in conn.execute(
                "SELECT id FROM runs WHERE scope=? ORDER BY rowid DESC LIMIT 20", (self.scope_id,))]
            if not run_id and state["status"] == "idle" and ids:
                run_id = ids[0]
            if run_id:
                row = conn.execute("SELECT summary,digest FROM runs WHERE scope=? AND id=?",
                                   (self.scope_id, run_id)).fetchone()
                if not row or _digest(row[0]) != row[1]:
                    raise ValueError("진단 이력 검증 실패")
                report = json.loads(row[0],object_pairs_hook=providers._unique)
                if (report["run_id"] != run_id or report["version"] != VERSION
                        or report["source"] != "synthetic" or report["promoted"] is not False):
                    raise ValueError("진단 이력 형식 오류")
                state = _state("done", report)
        return dict(state, recent=ids)

    def status(self, run_id=None):
        with self.lock:
            state = dict(self.state)
            if state["status"] == "running":
                return state
            try:
                return self._history(state, run_id)
            except (sqlite3.Error, OSError, KeyError, TypeError, ValueError):
                return _state("failed", error="진단 기록을 확인할 수 없습니다. 원본을 보존하세요.")

    def start(self, options):
        validate(options)
        with self.lock:
            if self.state["status"] == "running":
                return None
            self.state = _state("running")
            self.thread = threading.Thread(target=self._run, args=(dict(options),), name="ARGOS-shadow")
            self.thread.start()
            return dict(self.state)

    def _run(self, options):
        try:
            result = diagnose(**options)
            data = _serialize(result).encode()
            report = result["report"]
            self._record(report, data)
            with self.lock:
                self.payload = data
                self.state = _state("done", report)
        except Exception:
            with self.lock:
                self.state = _state("failed", error="전략 진단에 실패했습니다. 실험 조건과 저장소를 확인하세요.")

    def export(self, run_id):
        if not self.path:
            with self.lock:
                report = self.state["report"]
                if report and report["run_id"] == run_id:
                    return self.payload
        elif self.path.exists():
            with closing(self._reader()) as conn:
                row = conn.execute("SELECT archive,summary,digest FROM runs WHERE scope=? AND id=?",
                                   (self.scope_id,run_id)).fetchone()
            if row and _digest(row[1]) == row[2]:
                data = zlib.decompress(row[0])
                report = _checked(data)["report"]
                if report["run_id"] == run_id and _serialize(report) == row[1]:
                    return data
        raise ValueError("진단 기록을 확인할 수 없습니다.")

    def close(self):
        if self.thread:
            self.thread.join()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="ARGOS 가상 비교 계좌와 미매수 후보 기록 대조")
    parser.add_argument("--verify", type=Path, required=True)
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        print("가상 계좌 6개와 미매수 후보 대조 통과", verify(args.verify.read_bytes()))
    except (KeyError, TypeError, ValueError, OSError, ArithmeticError, RecursionError):
        parser.error("진단 파일과 버전, 검증값 또는 재실행 결과를 확인하세요.")
