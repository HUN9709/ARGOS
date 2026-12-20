"""Research-only minute execution. No tick, bid/ask, or queue position is observed."""
from datetime import datetime, timedelta

EXECUTION = "minute_volume_proxy"
DEFAULT = dict(participation_bps=100, max_slice=3, range_bps=1000)
_BOUNDS = dict(participation_bps=10000, max_slice=10, range_bps=10000)


def settings(value=None):
    if value is None:
        return DEFAULT.copy()
    if (type(value) is not dict or value.keys() != DEFAULT.keys()
            or any(type(v) is not int or not int(k != "range_bps") <= v <= _BOUNDS[k]
                   for k, v in value.items())):
        raise ValueError("참여율과 분당 수량 한도 및 가격 변동 비용을 확인하세요.")
    return value.copy()


def proxies(code, day, stamps, offset, end, rank, values, execution):
    """A slice can only settle as its minute closes, before the next decision.

    Bar timestamps denote minute starts. The synthetic print precedes publication
    by 1 ms. Never emit a zero-capacity slice or borrow volume from another minute.
    """
    cfg = settings(execution)
    out = []
    for i in range(offset, end):
        _, high, low, close, volume = values[i]
        size = min(cfg["max_slice"], volume * cfg["participation_bps"] // 10000)
        if size == 0:
            continue
        stamp = stamps[i+1]
        seq = (i+1)*100+rank
        out.append(dict(kind="tick", source="stream", symbol=code, market="KRX", day=day,
                        id=f"minute-volume/{day}/{stamp[11:16]}/{code}", execution=EXECUTION,
                        occurred=(datetime.fromisoformat(stamp)-timedelta(milliseconds=1)).isoformat(),
                        collected=stamp, available=stamp, seq=seq, ingest_seq=seq,
                        price=close, volume=size, observed_tick=False, bar_volume=volume,
                        range_cost=((high-low)*cfg["range_bps"]+9999)//10000))
    return out


def training_step(days, cfg):
    """Use exactly the evaluation ledger for every training step of a regular tape.

    Only the current transition receives the subsequent minute evidence. Positions
    are marked to the decision close, so realized P&L need not cross transitions.
    """
    from app import argos_ledger46 as ledger
    from collections import Counter

    frames = {frame["at"]: (frame, i == len(day)-2)
              for day in days for i, frame in enumerate(day)}
    costs = {k: cfg[k] for k in ("fee_bps", "tax_bps", "slippage_bps", "impact_bps")}

    def settle(current, following, state, targets):
        start, obs = current[:2]
        frame, last = frames[start.isoformat()]
        if last and cfg["policy"] == "liquidate":
            targets = dict.fromkeys(state["positions"], 0)
        marks = {code: value[0] for code, value in obs.items()}
        nxt = {code: value[0] for code, value in following[1].items()}
        account = ledger.Account(state["equity"], **costs)
        account.cash = state["cash"]
        account.positions = state["positions"].copy()
        account.basis = {code: qty * marks[code] for code, qty in account.positions.items()}
        # The next valuation can be the terminal auction mark. Never extend
        # the eligible execution window into those valuation-only minutes.
        expiry = start + timedelta(minutes=frame["interval_minutes"])
        ledger._step(account, frame, expiry.isoformat(), targets, marks,
                     cfg["latency_ms"], EXECUTION, Counter())
        gains = {code: account.positions.get(code, 0)*nxt[code] -
                 state["positions"].get(code, 0)*marks[code] for code in marks}
        for fill in account.receipts:
            gains[fill["symbol"]] += fill["cashflow"]
        equity = account.equity(nxt)
        if equity != state["equity"] + sum(gains.values()):
            raise ValueError("학습 중 원장 대조 실패")
        return (dict(cash=account.cash, available=account.cash, equity=equity, reserved=0,
                     peak=max(state["peak"], equity), positions=account.positions),
                gains, len(account.receipts))
    return settle
