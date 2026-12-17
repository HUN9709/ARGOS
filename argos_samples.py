"""Deterministic synthetic feeds for the offline 5-minute comparison, in KST."""
from datetime import datetime, timedelta


NAMES = {"005930": "삼성전자", "000660": "SK하이닉스", "035420": "NAVER",
         "035720": "카카오", "005380": "현대차", "051910": "LG화학"}
SCENARIOS = ("normal", "gap", "risk")
DAY = "2026-12-17"
START = datetime.fromisoformat(DAY + "T10:00:00+09:00")

# (closing price, volume) from 09:55 through 10:20. These are examples, not quotes.
SERIES = {
    "005930": [(89000, 100), (90000, 800), (89600, 500), (86000, 510), (86100, 300), (86000, 300)],
    "000660": [(198000, 60), (200000, 450), (201000, 250), (201000, 200), (194000, 240), (194500, 200)],
    "035420": [(160000, 90), (160000, 60), (163000, 380), (164000, 280), (165000, 450), (164000, 100)],
    "035720": [(49000, 220), (48500, 60), (48000, 100), (48000, 100), (49000, 650), (47000, 700)],
    "005380": [(210000, 120), (209000, 80), (211000, 510), (213000, 600), (212000, 550), (211000, 100)],
    "051910": [(300000, 90), (298000, 100), (298000, 150), (301000, 250), (300500, 160), (305000, 310)],
}


def _stamp(seconds):
    return (START + timedelta(seconds=seconds)).isoformat()


def sample(scenario="normal"):
    if scenario not in SCENARIOS:
        raise ValueError("재생 시나리오를 확인하세요.")
    events = []

    def emit(symbol, kind, key, offset, *, received=None, **fields):
        when = _stamp(offset if received is None else received)
        events.append(dict(id=f"{symbol}-{kind}-{key}", kind=kind, symbol=symbol, market="KRX",
                           day=DAY, occurred=_stamp(offset), collected=when, available=when, **fields))

    for idx, (code, series) in enumerate(SERIES.items()):
        for i, (close, volume) in enumerate(series):
            opening = series[max(0, i-1)][0]
            end = (i-1)*300
            delay = scenario == "risk" and code == "005930" and end == 300
            emit(code, "bar", i, end, received=360 if delay else end, confirmed=True,
                 open=opening, high=max(opening, close)+500, low=min(opening, close)-500,
                 close=close, volume=volume)
        # The second print is reported both on the stream and in a backfill response.
        emit(code, "tick", 1, -120, received=-18, seq=1, price=series[1][0], volume=5, source="backfill")
        emit(code, "tick", 2, -30, seq=2, price=series[1][0], volume=4, source="stream")
        emit(code, "tick", "copy", -30, received=-18, seq=2, price=series[1][0], volume=4,
             source="backfill")
        gap = scenario == "gap" and code == "005380"
        for i, (close, _) in enumerate(series[1:]):
            if code == "051910" and i == 4:
                # No eligible print before expiry. The decision bar may not substitute for one.
                continue
            offset = 300*i + idx + 1
            late = gap and i == 0
            emit(code, "tick", i+3+(i > 0), offset, received=360 if late else offset,
                 seq=i+3+(i > 0), price=close+(100 if i % 2 == 0 else -100), volume=30,
                 source="backfill" if late else "stream")
        emit(code, "tick", 4, 299, seq=4, price=series[2][0], volume=8, source="stream")

    emit("005930", "news", "late", -120, received=60, title="가상 공시 · 생산 계획 변경")
    emit("005930", "bar", "partial", 0, confirmed=False,
         open=90000, low=85000, high=95000, close=95000, volume=9999)
    return dict(universe=dict(NAMES), times=[_stamp(i*300) for i in range(5)],
                events=sorted(events, key=lambda e: (e["available"], e["id"])))
