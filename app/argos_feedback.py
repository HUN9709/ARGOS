"""Closed-loop offline evaluation of frozen Studio policies on independent ledgers.

The execution window closes at the next decision boundary. An unresolved
reservation is observable after a transition, then expires before re-inference.
No external orders, model training or live account handles are used here.
"""
from collections import Counter
from datetime import timedelta
from hashlib import sha256

from app import argos_ledger46 as ledger
from app.argos_experiment import INITIAL, _decision, learning
from app.argos_timing import moment
from argos_replay import _serialize


VERSION = "argos.feedback.v1"
_KEYS = dict(hold="H", rule="A", scaled="A", trade_q="C", risk_q="E")
_COUNTERS = ("decisions", "candidates", "missing", "unseen", "known_keep", "no_candidate",
             "candidate_unseen", "all_known_keep", "ties", "limit", "veto", "timeout", "unfilled",
             "partial_fills", "buy_fills", "sell_fills", "buy_proposals", "sell_proposals",
             "approved_buys", "liquidation_failures", "expired", "errors", "cash", "no_change")


def _check(ok):
    if not ok:
        raise ValueError("정책·시점·시드 또는 원장 상태를 확인하세요.")


def _scaled(proposal, scale):
    target = proposal["target_bps"]
    if not target or scale == 10000:
        return proposal
    weight = target*scale//10000
    if not weight:
        return dict(intent="keep", target_bps=None, reason="축소 후 증액 없음")
    return dict(intent="target", target_bps=weight, reason="고정 비율로 증액 목표 축소")


class _Policy:
    """Rebuild each policy state from the current view and actual account.

    A frozen Q lookup only depends on its discrete state and admissible actions.
    Memoize identical lookups within this run to avoid hashing a full Q table
    per symbol. Risk approval additionally depends on the rule signal and on
    whether the smaller target can buy another share. Quantities are never cached.
    """
    def __init__(self, strategy, seed, bundle, scale):
        self.strategy = strategy
        self.key = _KEYS[strategy]
        self.bundle = bundle
        self.scale = scale
        self.model = None
        self.cache = {}
        if strategy in ("trade_q", "risk_q"):
            kind = "trade" if strategy == "trade_q" else "risk"
            self.model = bundle["model" if kind == "trade" else "risk_model"]
            learning.validate(self.model, kind)
            _check(self.model["seed"] == seed)

    def decide(self, view, before, candidate, opening):
        code = view["symbol"]
        cache_key = state = known = None
        options = ()
        if self.model and view["ready"]:
            obs = learning._observe(view)
            if obs and learning._account_ok(before, code):
                kind, fee = self.model["kind"], self.model["fee_bps"]
                state, options = learning._options(kind, obs, before, code, candidate, fee)
                if kind == "trade" or "half" in options:
                    known = state in self.model["q"]
                half = kind == "risk" and "half" in options and bool(learning._quantity(
                    before, obs[0], before["positions"].get(code,0), learning.LIMIT//2, fee))
                cache_key = state, options, candidate, obs[2], half
        if cache_key in self.cache:
            raw, approved = self.cache[cache_key]
            failed = False
        else:
            raw, approved, _, failed = _decision(self.key, self.bundle, view, before, candidate, opening)
            if cache_key is not None and not failed:
                self.cache[cache_key] = raw, approved
        if self.strategy == "scaled":
            approved = _scaled(raw, self.scale)
        q = self.model["q"][state].copy() if known else None
        return dict(symbol=code, candidate=candidate, state_key=state, known=known, options=list(options),
                    q_micro_bps=q, proposal=raw.copy(), approved=approved.copy(), error=failed)


class _Proposals:
    def __init__(self, sink):
        self.sink = sink
        self.digest = sha256()
        self.count = 0

    def __call__(self, item):
        self.digest.update(_serialize(item).encode())
        self.count += 1
        self.sink(item)


def _proposal_comparison(choice, risk, view, before, opening, price, fee, scale):
    """Independent ceilings for the same increase, before competition for common cash."""
    code = choice["symbol"]
    held = before["positions"].get(code, 0)

    def quantity(proposal):
        target = proposal["target_bps"]
        return learning._quantity(before, price, held, target, fee) if target else 0

    raw = choice["proposal"]
    qty = quantity(raw)
    if not qty:
        return None
    gate = risk.decide(view, before, choice["candidate"], opening)
    _check(not gate["error"] and raw == gate["proposal"])
    risk_qty, scaled_qty = quantity(gate["approved"]), quantity(_scaled(raw, scale))
    _check(max(risk_qty, scaled_qty) <= qty)
    return dict(at=view["at"], symbol=code, proposal_id=choice["proposal_id"], reference=price,
                qty=qty, scaled_qty=scaled_qty, risk_qty=risk_qty, risk_known=gate["known"],
                invested_pct=before["invested_pct"], drawdown_pct=before["drawdown_pct"],
                equity=before["equity"], held=held)


def _snapshot(account, marks, peak):
    equity = account.equity(marks)
    peak = max(equity, peak)
    return dict(equity=equity, peak=peak, invested_pct=100*(equity-account.cash)/equity,
                drawdown_pct=100*(peak-equity)/peak, **account.snapshot())


def _diagnose(counts, choice, strategy):
    selected, known = choice["candidate"], choice["known"]
    proposal, approved = choice["proposal"], choice["approved"]
    keep = approved["intent"] == "keep"
    counts["decisions"] += 1
    counts["candidates" if selected else "no_candidate"] += 1
    counts["missing"] += approved["intent"] == "missing"
    counts["errors"] += choice["error"]
    counts["unseen"] += known is False
    counts["all_known_keep"] += known is True and keep
    counts["candidate_unseen"] += selected and known is False
    counts["known_keep"] += selected and known is True and keep
    if strategy == "trade_q" and selected and choice["options"]:
        q = choice["q_micro_bps"]
        counts["limit"] += "enter" not in choice["options"]
        counts["ties"] += bool(q) and "enter" in choice["options"] and q["keep"] == q["enter"]
    counts["buy_proposals"] += bool(proposal["target_bps"])
    counts["sell_proposals"] += proposal["target_bps"] == 0
    counts["approved_buys"] += bool(approved["target_bps"])
    if proposal["target_bps"] and keep:
        if strategy == "risk_q":
            counts["limit"] += known is None
            if known:
                q = choice["q_micro_bps"]
                veto = max(choice["options"], key=q.get) == "veto"
                counts["veto"] += veto
                counts["limit"] += not veto
        elif strategy == "scaled":
            counts["limit"] += 1


def _choices(frame, before, marks, policy, risk, seed, opening, closing, counts, sink, scale, fee):
    selected = set(frame["candidates"])
    _check(selected <= frame["views"].keys() and len(selected) == len(frame["candidates"]))
    choices, targets = [], {}
    for code, view in sorted(frame["views"].items()):
        _check(view["symbol"] == code and view["at"] == frame["at"]
               and view.get("input_cutoff", view["at"]) == frame["input_cutoff"]
               and view.get("cutoff_seq") == frame.get("cutoff_seq"))
        if not view["ready"] and not view.get("reason"):
            view = dict(view, reason="확정 입력 부족")
        candidate = policy.strategy == "hold" or code in selected
        choice = policy.decide(view, before, candidate, opening)
        choice["proposal_id"] = f"{seed}/{frame['at']}/{code}"
        _diagnose(counts, choice, policy.strategy)
        approved = choice["approved"]
        if not closing and approved["intent"] == "target":
            targets[code] = approved["target_bps"]
            if sink is not None and targets[code]:
                row = _proposal_comparison(choice, risk, view, before, opening, marks[code], fee, scale)
                if row:
                    sink(row)
        choices.append(choice)
    if closing:
        # Session policy supersedes any new increases. Label its sales separately.
        targets = dict.fromkeys(before["positions"], 0)
    for choice in choices:
        choice["execution_bps"] = targets.get(choice["symbol"])
    return choices, targets


def _transition(account, frame, following, marks, before, targets, execution, latency, counts, totals):
    first = len(account.receipts)
    rejected = Counter()
    ledger._step(account, frame, following["at"], targets, marks, latency, execution, rejected)
    counts.update(rejected)
    counts["limit"] += rejected["no_change"]+rejected["cash"]
    fills = account.receipts[first:]
    next_marks = ledger._marks(following)
    after = _snapshot(account, next_marks, before["peak"])
    gains = Counter()
    for r in fills:
        counts[r["side"]+"_fills"] += 1
        counts["partial_fills"] += r["remaining"] > 0
        gains[r["symbol"]] += r["cashflow"]
        totals["turnover_krw"] += r["qty"]*r["price"]
        for name in ("fee", "tax", "slippage", "impact"):
            totals[name] += r[name]
    for code, qty in before["positions"].items():
        gains[code] -= qty*marks[code]
    for code, qty in after["positions"].items():
        gains[code] += qty*next_marks[code]
    profit = after["equity"]-before["equity"]
    _check(sum(gains.values()) == profit)
    bps = 10000*profit/before["equity"]
    penalty = 100*max(0, after["drawdown_pct"]-before["drawdown_pct"])
    orders = [account.orders[oid].copy() for code in sorted(targets)
              if (oid := frame["at"]+"/"+code) in account.orders]
    if execution == ledger.liquidity.EXECUTION:
        requested = sum(o["qty"] for o in orders)
        residual = sum(o["remaining"] for o in orders)
        filled = sum(f["qty"] for f in fills)
        _check(requested == filled+residual and not account.pending)
        counts.update(requested_qty=requested, filled_qty=filled, unfilled_qty=residual,
                      partial_orders=sum(0 < o["remaining"] < o["qty"] for o in orders))
    return dict(next_at=following["at"], next_marks=next_marks, after=after, orders=orders,
                fills=fills, rejected=dict(rejected), rewards={s:gains[s] for s in sorted(frame["views"])},
                reward_krw=profit, reward_bps=bps, risk_reward_bps=bps-penalty)


def evaluate(days, strategy, seed, bundle, *, policy="carry", fee_bps=10, tax_bps=20, slippage_bps=5,
             impact_bps=0, latency_ms=0, scale_bps=10000, trace=False, proposal_sink=None,
             proposal_scale_bps=10000):
    """Evaluate a chronological stream. Optional traces and proposal logging do not alter trading."""
    _check(strategy in _KEYS and policy in ("carry", "liquidate") and type(trace) is bool
           and ledger._integer(seed) and ledger._integer(latency_ms) and latency_ms <= 86_400_000
           and all(ledger._integer(v) and v <= 10000 for v in (scale_bps, proposal_scale_bps))
           and (proposal_sink is None or (strategy == "rule" and callable(proposal_sink))))
    if strategy != "scaled":
        scale_bps = 10000
    actor = _Policy(strategy, seed, bundle, scale_bps)
    risk = _Policy("risk_q", seed, bundle, 10000) if proposal_sink is not None else None
    proposals = _Proposals(proposal_sink) if proposal_sink is not None else None
    account = ledger.Account(INITIAL, fee_bps=fee_bps, tax_bps=tax_bps, slippage_bps=slippage_bps,
                             impact_bps=impact_bps)
    config = dict(version=VERSION, strategy=strategy, seed=seed, policy=policy, scale_bps=scale_bps,
                  initial=INITIAL, latency_ms=latency_ms, costs=account.costs.copy(),
                  model_id=actor.model["digest"] if actor.model else None)
    digest = sha256(_serialize(config).encode())
    records, daily, previous = [], [], None
    counts, totals = Counter(dict.fromkeys(_COUNTERS, 0)), Counter()
    prior = peak = INITIAL
    exposure = steps = 0
    worst = 0
    execution = None
    for day in days:
        _check(len(day) >= 2 and (not daily or day[0]["at"][:10] > daily[-1]["day"]))
        date = day[0]["at"][:10]
        marks = ledger._marks(day[0], opening=True)
        day_exposure = day_worst = 0
        day_costs = totals.copy()
        for i, (frame, following) in enumerate(zip(day, day[1:])):
            mode = "quote" if "quotes" in frame else "first_tick"
            if frame.get("execution") == ledger.liquidity.EXECUTION:
                mode = ledger.liquidity.EXECUTION
                _check(following.get("execution") == mode and "quotes" not in frame
                       and frame["interval_minutes"] == following["interval_minutes"])
            _check(execution in (None, mode) and following["at"][:10] == date)
            execution = mode
            expired = list(account.pending.values())
            counts["expired"] += account.expire(frame["at"])
            _check(not account.pending)
            if i == 0:
                raw = account.equity(marks)
                for action in frame.get("corporate_actions", []):
                    account.apply_action(action, frame["at"])
                opening = account.equity(marks)
                gap = opening-prior
            before = _snapshot(account, marks, peak)
            closing = policy == "liquidate" and i == len(day)-2
            if mode == ledger.liquidity.EXECUTION and frame.get("auction"):
                choices, targets = [], {}
                counts["valuation_only"] += 1
            else:
                choices, targets = _choices(frame, before, marks, actor, risk, seed, i == 0, closing,
                                            counts, proposals, proposal_scale_bps, fee_bps)
            result = _transition(account, frame, following, marks, before, targets, execution,
                                 latency_ms, counts, totals)
            after = result["after"]
            day_worst = max(day_worst, before["drawdown_pct"], after["drawdown_pct"])
            peak = after["peak"]
            day_exposure += after["equity"]-after["cash"]
            record = dict(at=frame["at"], seed=seed, strategy=strategy, input_cutoff=frame["input_cutoff"],
                          cutoff_seq=frame.get("cutoff_seq"), decision_at=frame["decision_at"],
                          order_at=frame["order_at"], execution=execution, expired=expired,
                          ready_at=(moment(frame["order_at"])+timedelta(milliseconds=latency_ms)).isoformat(),
                          gap_krw=gap if i == 0 else 0, liquidation=closing, before=before, marks=marks,
                          choices=choices, **result)
            # Attach the following inference state only once it actually exists.
            # A closing snapshot can have pending reserves that expire before this state.
            if previous is not None:
                previous["next_decision_at"] = frame["at"]
                previous["next_state_keys"] = {c["symbol"]:c["state_key"] for c in choices}
                digest.update(_serialize(previous).encode())
            if trace:
                records.append(record)
            previous = record
            marks = result["next_marks"]
        equity = after["equity"]
        failed = policy == "liquidate" and bool(account.positions)
        counts["liquidation_failures"] += failed
        daily.append(dict(day=date, profit=equity-prior, equity=equity, return_pct=100*(equity-prior)/prior,
                          gap_krw=gap, intraday_krw=equity-opening, corporate_krw=opening-raw,
                          avg_invested_pct=100*day_exposure/(len(day)-1)/INITIAL,
                          max_drawdown_pct=day_worst, fills=len(account.receipts),
                          cash=account.cash, positions=account.positions.copy(), reserved=account.reserved,
                          reserved_shares=after["reserved_shares"], liquidation_failed=failed,
                          **{k:totals[k]-day_costs[k] for k in ("fee","tax","impact","slippage","turnover_krw")}))
        prior = equity
        steps += len(day)-1
        exposure += day_exposure
        worst = max(worst, day_worst)
        # This ledger is replayed from the input stream, never restored as a live
        # account. Only outstanding orders can cross the session boundary. Event
        # IDs are session-scoped. Keep completed evidence in the digest/trace.
        account._journal.clear()
        account._seen.clear()
        account.receipts.clear()
        account.orders = {o["order_id"]:o for o in account.pending.values()}
    _check(steps and sum(d["profit"] for d in daily) == prior-INITIAL
           and sum(d["fills"] for d in daily) == counts["buy_fills"]+counts["sell_fills"])
    previous.update(next_decision_at=None, next_state_keys=None)
    digest.update(_serialize(previous).encode())
    if actor.model:
        learning.validate(actor.model)
    if proposals:
        learning.validate(risk.model)
        config.update(proposal_count=proposals.count, proposal_digest=proposals.digest.hexdigest())
    return dict(**config, mode="account_feedback", execution=execution, proposal_scale_bps=proposal_scale_bps,
                profit=prior-INITIAL, return_pct=100*(prior-INITIAL)/INITIAL,
                avg_invested_pct=100*exposure/steps/INITIAL, max_drawdown_pct=worst,
                fills=counts["buy_fills"]+counts["sell_fills"], gap_krw=sum(d["gap_krw"] for d in daily),
                liquidation_failures=counts["liquidation_failures"], diagnostics=dict(counts),
                trace=records, trace_id=digest.hexdigest(), steps=steps, days=daily,
                reconciled=True, external_requests=0, promoted=False,
                **{k:totals[k] for k in ("fee","tax","impact","slippage","turnover_krw")})
