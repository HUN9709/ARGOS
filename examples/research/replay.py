"""Single-decision offline comparison. All timestamps are seconds on a mock clock."""
import json
from dataclasses import asdict, dataclass
from typing import Tuple


@dataclass(frozen=True)
class Candidate:
    symbol: str
    observed_at: int
    price_ready_at: int
    price_rank_score: int
    llm_ready_at: int
    llm_rank_score: int


@dataclass(frozen=True)
class Quote:
    symbol: str
    at: int
    ready_at: int
    ask: int
    ask_size: int = 1
    halted: bool = False


@dataclass(frozen=True)
class Label:
    start: int
    end: int
    ready_at: int


def training_rows(labels, validation_start: int) -> Tuple[Label, ...]:
    """The final price used by a label must predate the validation boundary."""
    return tuple(row for row in labels
                 if row.start < row.end <= row.ready_at < validation_start)


def rank(rows, cutoff, k):
    snapshot = {}
    for row in sorted(rows, key=lambda r: r.symbol):
        if any(type(value) is not int for value in (
                row.observed_at, row.price_ready_at, row.llm_ready_at)):
            raise ValueError("Expected integer timestamps")
        if not row.symbol or row.symbol in snapshot or not (
                row.observed_at <= row.price_ready_at and row.observed_at <= row.llm_ready_at):
            raise ValueError("Duplicate symbol or invalid evidence timeline")
        ready = row.price_ready_at <= cutoff
        llm_ready = ready and row.llm_ready_at <= cutoff
        if (ready and type(row.price_rank_score) is not int) or (
                llm_ready and type(row.llm_rank_score) is not int):
            raise ValueError("Expected integer ranking scores")
        snapshot[row.symbol] = dict(
            observed_at=row.observed_at, price_ready_at=row.price_ready_at,
            llm_ready_at=row.llm_ready_at,
            price=row.price_rank_score if ready else None,
            llm=row.llm_rank_score if llm_ready else None)

    pool = [s for s, row in snapshot.items() if row["price"] is not None]
    if type(k) is not int or not 0 < k < len(pool):
        raise ValueError("Expected more ready candidates than selections")
    picks = {}
    for policy in ("price", "llm"):
        ready = [s for s in pool if snapshot[s][policy] is not None]
        picks[policy] = sorted(ready, key=lambda s: (-snapshot[s][policy], s))[:k]
        for symbol, row in snapshot.items():
            if symbol not in pool:
                reason = "outside_pool"
            elif row[policy] is None:
                reason = "not_ready"
            elif symbol in picks[policy]:
                reason = "selected"
            else:
                reason = "below_cut"
            row[policy + "_reason"] = reason
    return snapshot, pool, picks


def simulate(symbols, tape, next_tick, initial_cash, fee):
    """An independent all-cash account, one share per pick, one execution opportunity."""
    cash, positions, trades = initial_cash, {}, []
    for symbol in symbols:
        quote = tape.get(symbol)
        if quote is None:
            reason = "missing_quote"
        elif quote.at != next_tick or quote.ready_at != next_tick:
            reason = "wrong_tick"
        elif type(quote.halted) is not bool:
            reason = "unknown_status"
        elif quote.halted:
            reason = "halted"
        elif any(type(v) is not int or v < 1 for v in (quote.ask_size, quote.ask)):
            reason = "no_ask"
        elif cash < quote.ask + fee:
            reason = "insufficient_cash"
        else:
            reason = "filled"
            positions[symbol] = 1
            cash -= quote.ask + fee
        filled = reason == "filled"
        trades.append(dict(symbol=symbol, reason=reason, quantity=int(filled),
                           price=quote.ask if filled else None, fee=fee if filled else 0))
    return dict(cash=cash, positions=positions, trades=trades)


def replay(rows, quotes, cutoff=100, k=3, initial_cash=100000, fee=10):
    if any(type(n) is not int or n < 0 for n in (cutoff, initial_cash, fee)):
        raise ValueError("Cutoff, cash and fees must be non-negative integers")
    snapshot, pool, picks = rank(rows, cutoff, k)
    watch = sorted(set(picks["price"]) | set(picks["llm"]))
    tape = {}
    for quote in quotes:
        if quote.symbol not in watch:
            continue
        if quote.symbol in tape:
            raise ValueError("Expected one next-tick observation per symbol")
        tape[quote.symbol] = quote
    accounts = {policy: simulate(symbols, tape, cutoff + 1, initial_cash, fee)
                for policy, symbols in picks.items()}
    return dict(cutoff=cutoff, k=k, initial_cash=initial_cash, fee_per_fill=fee,
                snapshot=snapshot, pool=pool, picks=picks, watch=watch,
                next_tick=cutoff + 1, quotes={s: asdict(tape[s]) if s in tape else None
                                              for s in watch}, accounts=accounts)


ROWS = (
    Candidate("A", 90, 91, 99, 99, 95),
    Candidate("B", 90, 91, 96, 99, 40),
    Candidate("C", 90, 91, 88, 98, 50),
    Candidate("D", 90, 91, 75, 99, 92),
    Candidate("E", 90, 91, 65, 100, 90),
    Candidate("F", 90, 91, 30, 101, 999),   # late analysis
    Candidate("G", 90, 102, 999, 103, 999),  # late market data
)
QUOTES = (Quote("A", 101, 101, 20000), Quote("B", 101, 101, 5000, halted=True),
          Quote("C", 101, 101, 12000, ask_size=0), Quote("D", 101, 101, 15000))


if __name__ == "__main__":
    result = replay(ROWS, QUOTES)
    labels = [Label(80, 98, 99), Label(85, 100, 100), Label(90, 101, 102)]
    result["training_before_100"] = [asdict(row) for row in training_rows(labels, 100)]
    print(json.dumps(result, indent=2, allow_nan=False))
