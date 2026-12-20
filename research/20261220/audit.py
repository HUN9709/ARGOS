"""Recheck the 2026-12-20 synthetic results without updating the reference CSV.

From the ARGOS root run: python -B research/20261220/audit.py
Requires the six pinned submodules. No profile, broker or network access.
"""

import csv
import sys
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
from app import argos_studio as studio


def cashflow(reference, qty, side, multiplier):
    """Match the original per-share slippage and per-fill integer charges."""
    adjustment = (reference * 5 * multiplier + 9999) // 10000
    price = reference + adjustment if side == "buy" else max(reference - adjustment, 1)
    amount = qty * price
    commission = amount * 10 * multiplier // 10000
    if side == "buy":
        return -amount - commission
    return amount - commission - amount * 20 * multiplier // 10000


def marked_value(frame, symbol):
    # The frozen studio input contains three 5-minute bars and three 1-minute bars.
    bar = frame["views"][symbol]["bars"][2]
    if bar["occurred"] != frame["at"] or not bar["confirmed"]:
        raise ValueError("Unexpected closing mark")
    return bar["close"]


def reprice(days, events, multiplier, reconcile):
    """Preserve the actual synthetic quantities. Reprice the same executions only."""
    mark = liquid = exposure = slots = buys = sells = count = 0
    for day in days:
        pos = Counter()
        balance = 0
        for frame, following in zip(day, day[1:]):
            event = events[count]
            count += 1
            if event["at"] != frame["at"]:
                raise ValueError("Unmatched decision time")
            for fill in event["fills"]:
                symbol, qty, side = fill["symbol"], fill["qty"], fill["side"]
                if side not in ("buy", "sell") or qty <= 0:
                    raise ValueError("Invalid execution")
                pos[symbol] += qty if side == "buy" else -qty
                if pos[symbol] < 0:
                    raise ValueError("Unexpected short position")
                buys += side == "buy"
                sells += side == "sell"
                balance += cashflow(fill["reference"], qty, side, multiplier)
            value = sum(n * marked_value(following, sym) for sym, n in pos.items() if n)
            exposure += value
            if reconcile and balance + value + studio.INITIAL != event["equity"]:
                raise ValueError(f"Equity mismatch at {frame['at']}")
        slots += sum(n > 0 for n in pos.values())
        mark += balance + value
        # A closing-price sensitivity, not evidence of executable liquidity.
        liquid += balance + sum(
            cashflow(marked_value(day[-1], sym), n, "sell", multiplier)
            for sym, n in pos.items() if n
        )
    if count != len(events) or count != 48:
        raise ValueError("Unexpected number of 5-minute decisions")
    return dict(buys=buys, sells=sells, open_symbol_days=slots,
                avg_invested_pct=round(100 * exposure / studio.INITIAL / count, 5),
                pnl_mark_krw=mark, exit_cost_krw=mark-liquid, pnl_exit_krw=liquid)


def calculate():
    days = studio._synthetic()
    if [len(days[k]) for k in ("train", "validation", "test")] != [3, 1, 2]:
        raise ValueError("Unexpected synthetic split")
    for train in (0, 1, 2):
        config = dict(source="synthetic", run_ids=[], epochs=12, fee_bps=10*train,
                      tax_bps=20*train, slippage_bps=5*train)
        out = studio._experiment(config, days, lambda *_: None)
        if out["report"]["external_requests"] or out["report"]["promoted"]:
            raise ValueError("Research boundary violated")
        for row in out["report"]["results"]:
            if row["period"] != "test":
                continue
            strategy, seed = row["strategy"], row["seed"]
            events = out["logs"][f"test-{seed}-{strategy}"]
            for price in ((0, 1, 2) if train == 1 else (train,)):
                result = reprice(days["test"], events, price, train == price)
                if train == price and result["pnl_mark_krw"] != row["profit"]:
                    raise ValueError(f"Profit mismatch for {strategy} seed {seed}")
                if result["buys"] + result["sells"] != row["fills"]:
                    raise ValueError("Fill count mismatch")
                yield dict(strategy=strategy, seed=seed, training_cost_multiplier=train,
                           pricing_multiplier=price, **result)


def main():
    with (HERE / "audit.csv").open(encoding="utf-8-sig", newline="") as source:
        expected = list(csv.DictReader(source))
    actual = [{k: str(v) for k, v in row.items()} for row in calculate()]
    if len(expected) != 60 or len(actual) != 60:
        raise ValueError("Expected 60 rows")
    for line, (before, now) in enumerate(zip(expected, actual), start=2):
        if before != now:
            diff = sorted(k for k in before.keys() | now.keys() if before.get(k) != now.get(k))
            raise ValueError(f"audit.csv line {line} changed fields {diff}")
    print("60/60 rows match. 36 original accounts and 24 fixed-execution sensitivities.")


if __name__ == "__main__":
    main()
