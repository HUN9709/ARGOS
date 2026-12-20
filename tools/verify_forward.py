"""Replay one exported synthetic walk-forward or final evaluation without a profile."""
from argparse import ArgumentParser
import json
from math import isfinite
from pathlib import Path
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import argos_forward as forward, argos_walk as walk
from app.argos_registry import verify_result
from app.argos_studio import _rid
from app.argos_timing import moment
from argos_replay import _digest


MAX_BYTES = 96 * 1024 * 1024
_ERROR = "검증 실패 · 파일 형식, 등록 조건 또는 재계산 결과가 다릅니다."


def _check(ok):
    if not ok:
        raise ValueError(_ERROR)


def _unique(items):
    result = dict(items)
    _check(len(result) == len(items))
    return result


def _finite(text):
    value = float(text)
    _check(isfinite(value))
    return value


def _read(path):
    path = Path(path)
    _check(not path.drive.startswith("\\\\") and path.is_file() and 0 < path.stat().st_size <= MAX_BYTES)
    with path.open("rb") as stream:
        raw = stream.read(MAX_BYTES + 1)
    _check(len(raw) <= MAX_BYTES)
    return json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique,
                      parse_float=_finite, parse_constant=_finite)


def _registration(record):
    _check(record.keys() == {"kind", "id", "label", "config", "plan", "registered_at"}
           and record["kind"] == "register" and _rid(record["id"]))
    label = record["label"]
    _check(type(label) is str and 1 <= len(label) <= 48 and label == label.strip() and label.isprintable())
    moment(record["registered_at"])
    # Only the local engine defines valid settings, workload limits and chronology.
    cfg = record["config"]
    plan = forward.plan(cfg)
    _check(_digest(plan) == _digest(record["plan"]))
    return dict(kind="register", id=record["id"], label=label, registered_at=record["registered_at"],
                config={k: cfg[k] for k in forward.DEFAULT}, plan=plan)


def _silent(*_):
    pass


def _replay(data):
    _check(data.keys() == {"version", "registration", "report", "reference", "selection",
                           "evidence", "statistics", "order_enabled"})
    registration = _registration(data["registration"])
    report = data["report"]
    phase, rid = report["phase"], report["run_id"]
    _check(phase in ("walk", "final") and _rid(rid) and data["order_enabled"] is False)
    verify_result(data, registration, phase, rid, report["selection_id"])
    payload = dict(phase=phase, run_id=rid, registration=registration)
    if phase == "final":
        # A self-consistent model checksum alone is not evidence of the training run.
        # Rebuild training, validation and scale choices before touching the holdout.
        config = registration["config"]
        schedule = registration["plan"]["schedule"]
        book = walk.Sealed(schedule, config["seed"])
        frozen = forward._fit(book, schedule["final"], config, _silent)
        selection = dict(registration=_digest(registration), frozen=frozen)
        selection_id = _digest(selection)
        _check(selection_id == report["selection_id"] == _digest(data["selection"]))
        payload.update(selection=selection, selection_id=selection_id)
    expected = forward.experiment(payload, _silent)
    _check(_digest(data) == _digest(expected))
    return expected["report"]


def verify(path):
    """Return a freshly computed report or raise ValueError without echoing input data."""
    try:
        return _replay(_read(path))
    except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError,
            ArithmeticError, RecursionError) as exc:
        raise ValueError(_ERROR) from exc


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("export", type=Path, help="순차 검증 또는 최종 평가에서 저장한 JSON 파일")
    try:
        report = verify(parser.parse_args().export)
    except ValueError:
        parser.exit(2, _ERROR + "\n")
    print("재계산 일치 ·", "순차 검증" if report["phase"] == "walk" else "최종 평가",
          "·", report["days"], "일 · 외부 주문 없음")


if __name__ == "__main__":
    main()
