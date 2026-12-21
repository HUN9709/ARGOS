"""Join verified feed and observation records without mutating any source or invoking a model."""
from collections import defaultdict
from contextlib import closing
from datetime import timedelta
import re
import sqlite3
import zlib

from app.argos_feed_archive import Archive
from app.argos_modules import load
from app.argos_observe_store import Journal
from app.argos_scope import policy
from tools.verify_intraday import _summarize


VERSION = "training.v1"
BAD = "완료한 시세와 관찰 기록, 계좌 범위 및 후속 실행 순서를 확인하세요."
_STEP = timedelta(minutes=5)
_DAY = timedelta(days=1)
_HORIZONS = {"5m": 1, "15m": 3, "60m": 12, "1d": 78}
_OHLCV = ("open", "high", "low", "close", "volume")
_kst = load("data.point_in_time")._kst


def _require(ok):
    if not ok:
        raise ValueError(BAD)


def _part(row, keys):
    return {key: row[key] for key in keys}


def _weekday(at, direction):
    # Conservative bounds only. Never infer a missing holiday session from a later price.
    at += direction * _DAY
    while at.weekday() >= 5:
        at += direction * _DAY
    return at


def _next(at):
    if (at.hour, at.minute) == (15, 30):
        return _weekday(at, 1).replace(hour=9, minute=5)
    return at + _STEP


def _combine(bars):
    if not bars or any(not b for b in bars):
        return None
    return dict(open=bars[0]["open"], high=max(b["high"] for b in bars),
                low=min(b["low"] for b in bars), close=bars[-1]["close"],
                volume=sum(b["volume"] for b in bars))


class _Lens:
    """Use the frozen input prefix for each bar. Later revisions never replace these ticks."""

    def __init__(self, rows):
        self.rows = {(r["symbol"], _kst(r["occurred"])): r for r in rows}
        self.trades = defaultdict(dict)
        self.entries = {}
        self.start = self.end = None

    def accept(self, event):
        kind = event["kind"]
        if kind == "subscribed":
            _require(self.start is None and event["seq"] == 1)
            self.start = _kst(event["available"])
        if kind == "stop":
            self.end = _kst(event["available"])
        if kind != "tick" or event["duplicate"]:
            return
        symbol, at, seq = event["symbol"], _kst(event["occurred"]), event["seq"]
        start = at.replace(minute=at.minute // 5 * 5, second=0, microsecond=0)
        key = symbol, start + _STEP
        row = self.rows.get(key)
        if row and seq <= row["cutoff_seq"] and row["price"] is not None:
            _require(_kst(event["available"]) <= _kst(row["deadline"]))
            # Cumulative volume is the provider identity for this trade within one symbol/day.
            self.trades[key][event["cumulative"]] = (at, event["price"], event["volume"], seq)
        # A hypothetical entry always uses the original print AFTER the decision, never a correction.
        key = symbol, start
        prev = self.rows.get(key)
        if (prev and key not in self.entries and event["version"] == 1 and seq > prev["cutoff_seq"]
                and at > _kst(prev["completed_at"] or prev["deadline"])):
            self.entries[key] = _part(event, ("seq", "occurred", "available", "price"))

    def detail(self, key, bar):
        ticks = self.trades.pop(key, {})
        mins = [None] * 5
        for at, price, volume, seq in ticks.values():
            index = at.minute % 5
            minute = mins[index]
            if minute is None:
                minute = mins[index] = dict(start=at.replace(second=0, microsecond=0).isoformat(),
                                            open=price, high=price, low=price, volume=0)
            minute.update(close=price, high=max(minute["high"], price),
                          low=min(minute["low"], price), volume=minute["volume"] + volume)
        _require(_combine([m for m in mins if m]) == _part(bar, _OHLCV))
        return dict(minutes=mins, tick_count=len(ticks),
                    last_tick=dict(occurred=at.isoformat(), price=price, volume=volume, seq=seq))


def _read(journal, archive, rid):
    entry = journal.read(rid)
    report = entry["report"]
    _require(report["complete"] is True)
    lens = _Lens(report["evaluation"]["rows"])
    feed = archive.review(rid, lens)
    proof = _summarize(feed, entry)
    _require(proof["no_send"] and proof["complete"] is True and lens.start and lens.end)
    if proof["live"]:
        _require(_kst(proof["started"]) <= lens.start <= lens.end <= _kst(proof["last_saved_at"]))
        for row in lens.rows.values():
            if row["valid"]:
                _require(row["completed_at"] and _kst(row["deadline"]) <= _kst(row["completed_at"])
                         <= _kst(row["expires_at"]))
    bars = {}
    for d in feed["decisions"]:
        if not d["eligible"]:
            continue
        key = d["symbol"], _kst(d["occurred"])
        _require(key[1].weekday() < 5 and lens.start <= _kst(d["start"]) and _kst(d["deadline"]) <= lens.end)
        bar = d["bar"]
        _require(bar["historical"] is False and bar["eligible"] is True)
        bars[key] = dict(_part(bar, (*_OHLCV, "available", "version")), run_id=rid,
                         occurred=d["occurred"], known_at=d["deadline"], cutoff_seq=d["cutoff_seq"],
                         **lens.detail(key, bar))
    return proof, report, lens, bars


def _aggregate(bars, symbol, end, count):
    items = [bars.get((symbol, end - i * _STEP)) for i in reversed(range(count))]
    combined = _combine(items)
    if combined:
        combined.update(occurred=end.isoformat(), known_at=items[-1]["known_at"])
    return combined


def _feature(row, evaluation, bars):
    symbol, at = row["symbol"], _kst(row["occurred"])
    current = bars.get((symbol, at))
    prior = bars.get((symbol, at - _STEP))
    quarter = at.replace(minute=at.minute // 15 * 15)
    close = at.replace(hour=15, minute=30)
    account = evaluation["account"]
    if close > at:
        close = _weekday(close, -1)
    market = dict(last_1m=current["minutes"][-1] if current else None,
                  previous_5m=_part(prior, (*_OHLCV, "occurred", "known_at", "version")) if prior else None,
                  current_5m=current, last_15m=_aggregate(bars, symbol, quarter, 3),
                  last_1d=_aggregate(bars, symbol, close, 78))
    # This frozen snapshot is local-paper only. Never include order IDs or the ledger binding.
    state = dict(_part(account, ("cash", "available", "reserved", "version", "locked", "cap",
                                 "fee_bps", "tax_bps")),
                 market=market, reasons=evaluation["plan"]["reasons"][symbol],
                 held=account["positions"].get(symbol, 0), sellable=account["sellable"].get(symbol, 0),
                 pending=[_part(o, ("status", "action", "remaining")) for o in account["open_orders"]
                          if o["symbol"] == symbol],
                 any_unknown=any(o["status"] == "UNKNOWN" for o in account["open_orders"]))
    return dict(_part(row, ("decision_id", "symbol", "occurred", "deadline", "cutoff_seq")),
                state=state, llm=None, selection=_part(row, ("candidate", "rank", "input_reason")),
                proposal=_part(row, ("intent", "target_bps", "proposal_reason")),
                risk=_part(row, ("action", "valid", "reason", "requested", "approved", "fee", "tax",
                                 "cash_before", "equity")),
                timing=_part(row, ("expires_at", "completed_at", "latency_ms")))


def _outcomes(row, bars, lens, live):
    """Price marks only. A missing constituent breaks every longer horizon through it."""
    symbol, at = row["symbol"], _kst(row["occurred"])
    key = symbol, at
    base = bars.get(key)
    outcomes = dict.fromkeys(_HORIZONS)
    counter = None
    if not base or (live and not row["completed_at"]):
        return outcomes, counter
    after = _kst(row["completed_at"] or row["deadline"])
    if after < _kst(row["deadline"]) or after > min(lens.end, _kst(row["expires_at"])):
        return outcomes, counter
    end = at
    for step in range(1, 79):
        end = _next(end)
        mark = bars.get((symbol, end))
        if not mark:
            break
        for name, needed in _HORIZONS.items():
            if (step != needed or (name != "1d" and end.date() != at.date())
                    or _kst(mark["last_tick"]["occurred"]) <= after):
                continue
            outcomes[name] = dict(_part(mark, ("run_id", "occurred", "known_at", "close", "cutoff_seq")),
                                  return_bps=round((mark["close"]-base["close"])*10000/base["close"], 6))
    if row["action"] != "buy" and outcomes["5m"] and key in lens.entries:
        counter = lens.entries[key]
    return outcomes, counter


def _local_order(report):
    """Link reconciled local receipts once. No simulation or submission during export."""
    exercise = report["rehearsal"]
    if exercise is None:
        return {}
    loopback = exercise.get("transport") == "loopback"
    _require((loopback or "transport" not in exercise) and exercise["environment"] == "local"
             and report["source"] == "normal" and exercise["locked"] is True)
    if exercise["decision_id"] is None:
        _require(exercise["local_requests"] == exercise["filled"] == 0
                 and not exercise["fill_ids"] and not exercise["events"])
        return {}
    rid = exercise["decision_id"]
    row, = (r for r in report["evaluation"]["rows"] if r["decision_id"] == rid)
    _require(exercise["reconciled"] is True and row["action"] == "buy"
             and exercise["request_id"] == "R-" + rid and row["symbol"] == exercise["symbol"]
             and row["approved"] == exercise["qty"] and exercise["scenario"] in ("normal", "reject", "unknown"))
    order_pattern = r"[0-9]{7}" if loopback else r"O[1-9][0-9]*"
    fill_pattern = r"[0-9]{7}" if loopback else r"F[1-9][0-9]*"
    request_id = exercise["request_id"]
    fee_bps = report["evaluation"]["account"]["fee_bps"]
    fills, order_ids = [], {}
    cancelled = remaining = 0
    for event in exercise["events"]:
        _require(event["decision_id"] == rid)
        if event["kind"] in ("accepted", "amended"):
            amend = event["kind"] == "amended"
            command = request_id + ("-A" if amend else "")
            _require(event["request_id"] == request_id and event["command_id"] == command
                     and command not in order_ids and event["original_order_id"] == order_ids.get(request_id)
                     and event["qty"] == (remaining if amend else exercise["qty"])
                     and re.fullmatch(order_pattern, event["order_id"]) and event["order_id"] != "0000000"
                     and event["order_id"] not in order_ids.values())
            order_ids[command] = event["order_id"]
            remaining = event["qty"]
        elif event["kind"] == "cancelled":
            _require(event["cancelled_qty"] == remaining > 0 and event["command_id"] == request_id + "-C"
                     and event["original_order_id"] == order_ids[request_id + "-A"])
            cancelled, remaining = remaining, 0
        elif event["kind"] == "fill":
            _require(re.fullmatch(fill_pattern, event["fill_id"]) and event["fill_id"] != "0000000"
                     and event["request_id"] in order_ids and event["command_id"] == event["request_id"]
                     and order_ids[event["request_id"]] == event["order_id"]
                     and all(type(event[k]) is int and event[k] >= 0 for k in ("qty", "price", "fee", "tax"))
                     and 0 < event["qty"] <= remaining and remaining-event["qty"] == event["remaining"]
                     and 0 < event["price"] <= row["price"] and event["tax"] == 0
                     and event["fee"] == event["qty"] * event["price"] * fee_bps // 10000)
            remaining -= event["qty"]
            fills.append(_part(event, ("request_id", "fill_id", "order_id", "qty", "price", "fee", "tax")))
    _require(cancelled == exercise["cancelled"] and
             (exercise["scenario"] == "reject" or order_ids[request_id] == exercise["order_id"]) and
             [f["fill_id"] for f in fills] == exercise["fill_ids"] and
             len(set(exercise["fill_ids"])) == len(fills) and
             sum(f["qty"] for f in fills) == exercise["filled"] <= exercise["qty"] and
             sum(f["fee"] for f in fills) == exercise["fees"] and
             sum(f["tax"] for f in fills) == exercise["taxes"])
    return {rid: dict(_part(exercise, ("environment", "scenario", "request_id", "qty", "filled", "cancelled")),
                      price=row["price"], transport="loopback" if loopback else "in_process", fills=fills)}


def _build(records):
    proof, report, lens, bars = records[0]
    evaluation = report["evaluation"]
    rows = [_feature(row, evaluation, bars) for row in evaluation["rows"]]
    previous = lens
    for next_proof, _, next_lens, next_bars in records[1:]:
        # Separate recordings may extend targets only. Never mix scenarios, overlapping
        # feeds, different cutoff policies or an unverified restart.
        _require(proof["phase53_passed"] and next_proof["phase53_passed"]
                 and proof["versions"] == next_proof["versions"]
                 and proof["wait_ms"] == next_proof["wait_ms"]
                 and previous.end < next_lens.start and bars.keys().isdisjoint(next_bars))
        bars.update(next_bars)
        previous = next_lens

    labels, diagnostics = {}, {}
    trainable = {h: [] for h in _HORIZONS}
    for row in evaluation["rows"]:
        identity = row["decision_id"]
        _require(identity not in labels)
        values, entry = _outcomes(row, bars, lens, proof["live"])
        labels[identity] = values
        if proof["phase53_passed"] and row["valid"] and row["latency_ms"] is not None:
            for horizon, target in values.items():
                if target:
                    trainable[horizon].append(identity)
        if entry:
            start, end = entry["price"], values["5m"]["close"]
            fee, tax = evaluation["account"]["fee_bps"], evaluation["account"]["tax_bps"]
            cost = start*fee//10000 + end*fee//10000 + end*tax//10000
            diagnostics[identity] = dict(kind="hypothetical_1_share", entry=entry, exit=end,
                                         costs=cost, net=end-start-cost)
    counts = {h: sum(v[h] is not None for v in labels.values()) for h in _HORIZONS}
    local = _local_order(report)
    summary = dict(rows=len(rows), valid=evaluation["valid"], deferred=evaluation["deferred"],
                   candidates=sum(r["candidate"] for r in evaluation["rows"]),
                   unobserved=len(evaluation["unobserved"]), trainable=len(trainable["5m"]),
                   local_fills=sum(len(o["fills"]) for o in local.values()), counts=counts)
    return dict(version=VERSION, run_id=proof["run_id"], source=proof["source"], live=proof["live"],
                phase53_passed=proof["phase53_passed"], versions=proof["versions"], config=evaluation["config"],
                sources=[p["run_id"] for p, _, _, _ in records], summary=summary,
                unobserved=evaluation["unobserved"], rows=rows, market_labels=labels,
                training_ids=trainable, counterfactuals=diagnostics, local_orders=local,
                broker_orders=None, external_requests=0)


def dataset(scope, ledger_id, run_id, *, follow_up=()):
    """Read-only local projection. Caller must select the server's own profile and ledger."""
    try:
        _require(scope.db != ":memory:" and scope.permits("observation", "read")
                 and scope.permits("feed", "read") and scope.permits("research", "read"))
        _require(type(follow_up) in (list, tuple) and len(follow_up) <= 8)
        ids = (run_id, *follow_up)
        _require(all(type(r) is str and re.fullmatch("[a-f0-9]{32}", r) for r in ids)
                 and len(set(ids)) == len(ids))
        with closing(sqlite3.connect(scope.db.as_uri() + "?mode=ro", uri=True, timeout=.5)) as ledger:
            _require(ledger.execute("PRAGMA application_id").fetchone()[0] ==
                     load("trading.portfolio").APPLICATION_ID)
            _require(ledger.execute("SELECT account_id FROM account WHERE id=1").fetchall() == [(ledger_id,)])
        binding = policy.fingerprint("feed.v1", scope.context("feed").namespace("history"), ledger_id)
        with closing(Journal(scope, ledger_id, readonly=True)) as journal:
            with closing(Archive(scope.db, binding, readonly=True)) as archive:
                result = _build([_read(journal, archive, rid) for rid in ids])
        from app.argos_context_store import attach_context
        return attach_context(scope,ledger_id,result)
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, IndexError, AttributeError,
            ArithmeticError, zlib.error, RecursionError):
        raise ValueError(BAD) from None
