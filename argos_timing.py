"""Offline clock policy. Offsets are simulated, never sleeps or broker latencies."""
from datetime import datetime, timedelta, timezone
import re


KST = timezone(timedelta(hours=9))
DEFAULT_TIMING = dict(wait_ms=0, compute_ms=0, submit_ms=0, cutoff_seq=None)
_LABELS = dict(wait_ms="봉 마감 후 입력 대기", compute_ms="입력 마감 후 판단 처리",
               submit_ms="판단 완료 후 주문 준비")


def moment(value):
    """Compare instants, not ISO text with mixed fractional precision."""
    if not isinstance(value, str) or not re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?\+09:00", value):
        raise ValueError("한국 시각과 최대 마이크로초 정밀도를 사용하세요.")
    return datetime.fromisoformat(value)


def normalize_timing(timing=None):
    if timing is None:
        return DEFAULT_TIMING.copy()
    if not isinstance(timing, dict) or not timing.keys() <= DEFAULT_TIMING.keys():
        raise ValueError("시점 설정을 확인하세요.")
    cfg = {**DEFAULT_TIMING, **timing}
    if (any(type(cfg[k]) is not int or cfg[k] < 0 for k in _LABELS)
            or sum(cfg[k] for k in _LABELS) >= 300_000):
        raise ValueError("대기·판단·주문 준비 시간은 0 이상의 정수이며 합계는 5분 미만이어야 합니다.")
    seq = cfg["cutoff_seq"]
    if seq is not None and (type(seq) is not int or not 0 <= seq <= 2**53-1):
        raise ValueError("마감 순번을 확인하세요.")
    return cfg


def schedule(at, timing=None):
    """Keep the candle key unchanged while advancing the three processing clocks."""
    cfg = normalize_timing(timing)
    close = moment(at)
    if close.minute % 5 or close.second or close.microsecond:
        raise ValueError("5분봉 마감 시각을 확인하세요.")
    cutoff = close + timedelta(milliseconds=cfg["wait_ms"])
    decision = cutoff + timedelta(milliseconds=cfg["compute_ms"])
    order = decision + timedelta(milliseconds=cfg["submit_ms"])
    return dict(input_cutoff=cutoff.isoformat(), decision_at=decision.isoformat(),
                order_at=order.isoformat(), cutoff_seq=cfg["cutoff_seq"])


def add_timing_options(parser):
    for name, label in _LABELS.items():
        parser.add_argument("--" + name.replace("_", "-"), type=int, help=f"{label} 시간(ms)")
    parser.add_argument("--cutoff-seq", type=int, help="입력 마감과 수신 시각이 같을 때의 마지막 허용 순번")


def timing_from_args(args):
    values = {k: getattr(args, k) for k in DEFAULT_TIMING if getattr(args, k) is not None}
    return normalize_timing(values) if values else None
