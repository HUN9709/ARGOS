"""Recompute an exported synthetic study locally without opening any ARGOS profile."""
from argparse import ArgumentParser
from datetime import datetime
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import argos_study46 as study


def _unique(items):
    obj = dict(items)
    if len(obj) != len(items):
        raise ValueError("duplicate fields")
    return obj


def verify(path):
    with Path(path).open("rb") as stream:
        data = stream.read(16*1024*1024+1)
    if len(data) > 16*1024*1024:
        raise ValueError("size")
    record = json.loads(data.decode("utf-8"), object_pairs_hook=_unique)
    registration = record["registration"]
    rid = record["report"]["run_id"]
    if (set(registration) != {"id", "config", "plan", "registered_at"}
            or not study.studio._rid(registration["id"]) or not study.studio._rid(rid)
            or not datetime.fromisoformat(registration["registered_at"]).tzinfo
            or record["order_enabled"] is not False):
        raise ValueError("registration")
    study._validate(registration["config"])
    plan = study._plan(study.studio._synthetic())
    if study._digest(registration["plan"]) != study._digest(plan):
        raise ValueError("version")
    # Only validated local parameters enter the simulator. Results are never used as inputs.
    expected = study.experiment(dict(run_id=rid, registration=registration), lambda *_: None)
    if study._digest(record) != study._digest(expected):
        raise ValueError("evidence")
    return expected["report"]


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("export", type=Path, help="4.6 합성 전략 검증에서 저장한 JSON 파일")
    try:
        report = verify(parser.parse_args().export)
    except (OSError, ValueError, KeyError, TypeError, RecursionError, OverflowError):
        parser.exit(2, "검증 실패 · 파일의 형식, 버전, 등록 조건 또는 재계산 결과가 다릅니다.\n")
    print("재계산 일치 · 원장", len(report["ledger"]), "개 · 비교", len(report["comparison"]),
          "행 · 외부 주문 없음 ·", report["decision"])


if __name__ == "__main__":
    main()
