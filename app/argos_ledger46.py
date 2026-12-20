"""4.6.2 offline accounts. Reuse recorded intents, never infer a new policy here.

Legacy orders have one five-minute window. A regular historical tape declares
its decision cadence and expires unused quantities before the next decision.
"""
from collections import Counter
from copy import deepcopy
from datetime import timedelta
from app import argos_liquidity as liquidity

from app.argos_timing import moment


VERSION = "argos.ledger46.v1"
PERIOD = timedelta(minutes=5)


def _check(ok, message="연구 계좌의 입력 또는 잔고가 일치하지 않습니다."):
    if not ok:
        raise ValueError(message)


def _integer(value, minimum=0):
    return type(value) is int and minimum <= value < 2**53


def _price(side, reference, qty, costs, multiplier=1, *, range_cost=0):
    """Adverse adjustments are embedded in price. Round per share, floor per fill."""
    buy = side == "buy"
    slip = (reference * costs["slippage_bps"] * multiplier + 9999) // 10000
    slip += range_cost * multiplier
    impact = (reference * costs["impact_bps"] * multiplier + 9999) // 10000
    if not buy:
        slip = min(slip, reference-1)
        impact = min(impact, reference-slip-1)
    price = reference + (slip+impact if buy else -slip-impact)
    gross = price * qty
    fee = gross * costs["fee_bps"] * multiplier // 10000
    tax = 0 if buy else gross * costs["tax_bps"] * multiplier // 10000
    return dict(price=price, fee=fee, tax=tax, slippage=qty*slip, impact=qty*impact,
                cashflow=(-gross if buy else gross) - fee - tax)


def _evidence(event, side):
    """A quote must carry explicit opposite-side depth. Never synthesize it from a print."""
    if (event.get("market") != "KRX" or event.get("source") != "stream"
            or event.get("duplicate") or event.get("version", 1) != 1
            or event.get("halted") or not _integer(event.get("seq"), 1)
            or not isinstance(event.get("id"), str) or not event["id"]):
        return None
    if event["kind"] == "tick":
        price, size = event.get("price"), event.get("volume")
    elif event["kind"] == "quote":
        bid, ask = event.get("bid"), event.get("ask")
        if not (_integer(bid, 1) and _integer(ask, bid)):
            return None
        key = "ask" if side == "buy" else "bid"
        price, size = event[key], event.get(key+"_qty")
    else:
        return None
    if _integer(price, 1) and _integer(size, 1):
        return price, size


class Account:
    """Integer KRW ledger with cash/share reservations and replayable notifications."""

    def __init__(self, initial, *, fee_bps=10, tax_bps=20, slippage_bps=5, impact_bps=0):
        self.costs = dict(fee_bps=fee_bps, tax_bps=tax_bps, slippage_bps=slippage_bps,
                          impact_bps=impact_bps)
        _check(_integer(initial, 1) and all(_integer(v) and v <= 2000 for v in self.costs.values()))
        self.initial = self.cash = initial
        self.positions, self.basis = {}, {}
        self.pending, self.orders = {}, {}
        self.receipts, self.actions, self._journal = [], [], []
        self._seen = {}
        self.realized = 0

    @property
    def reserved(self):
        return sum(o["reserve"] for o in self.pending.values())

    def budget(self, price, qty):
        value = price*qty
        return value + value*self.costs["fee_bps"]//10000

    def equity(self, marks):
        _check(all(_integer(marks.get(s), 1) for s in self.positions), "보유 종목 평가 시세 누락")
        return self.cash + sum(n*marks[s] for s,n in self.positions.items())

    def submit(self, order_id, symbol, side, qty, reference, order_at, expires_at):
        _check(order_id not in self.orders and symbol not in self.pending
               and isinstance(symbol, str) and symbol and isinstance(order_id, str) and order_id
               and side in ("buy", "sell") and _integer(qty, 1) and _integer(reference, 1)
               and moment(order_at) < moment(expires_at) and order_at[:10] == expires_at[:10])
        reserve = self.budget(reference, qty) if side == "buy" else 0
        _check(reserve <= self.cash - self.reserved)
        _check(side == "buy" or qty <= self.positions.get(symbol, 0))
        params = dict(order_id=order_id, symbol=symbol, side=side, qty=qty, reference=reference,
                      order_at=order_at, expires_at=expires_at)
        self.orders[order_id] = self.pending[symbol] = dict(params, remaining=qty,
                                                          status="pending", reserve=reserve)
        self._journal.append(["submit", params])

    def _release(self, order, status, at):
        del self.pending[order["symbol"]]
        order.update(status=status, reserve=0, closed_at=at)

    def expire(self, at):
        expired = [o for o in self.pending.values() if moment(o["expires_at"]) <= moment(at)]
        for order in expired:
            self._release(order, "expired", at)
        if expired:
            self._journal.append(["expire", dict(at=at)])
        return len(expired)

    def cancel(self, order_id, at):
        order = self.orders[order_id]
        if order["status"] in ("filled", "cancelled", "expired"):
            return False
        _check(moment(order.get("last_at", order["order_at"])) <= moment(at) < moment(order["expires_at"]))
        self._release(order, "cancelled", at)
        self._journal.append(["cancel", dict(order_id=order_id, at=at)])
        return True

    def apply_action(self, event, at):
        """Opening ledger credit or whole-share split against explicitly raw prices."""
        prior = next((a for a in self.actions if a["event"]["id"] == event["id"]), None)
        if prior:
            _check(event == prior["event"])
            return False
        code = event["symbol"]
        _check(isinstance(event["id"], str) and event["id"] and not self.pending
               and event["day"] == at[:10] and moment(event["available"]) <= moment(at)
               and event["price_basis"] == "unadjusted")
        held = self.positions.get(code, 0)
        shares, credit = held, 0
        if event["kind"] == "dividend":
            _check(_integer(event["net_krw_per_share"], 1))
            credit = held*event["net_krw_per_share"]
        elif event["kind"] == "split":
            _check(_integer(event["old"], 1) and _integer(event["new"], 1))
            shares, fraction = divmod(held*event["new"], event["old"])
            _check(not fraction, "단주 정산 근거가 필요합니다.")
        else:
            raise ValueError("미지원 기업행사입니다.")
        if held:
            self.positions[code] = shares
        self.realized += credit
        self.cash += credit
        event = deepcopy(event)
        self.actions.append(dict(event=event, after_fills=len(self.receipts), before=held,
                                 after=shares, credit=credit))
        self._journal.append(["apply_action", dict(event=event, at=at)])
        return True

    def execute(self, event, *, minute=False):
        """Return True for a fill, False for ineligible evidence, None for insufficient funds."""
        code = event["symbol"]
        identity = (code, event["day"], event["kind"], event["id"])
        if event.get("duplicate") or event.get("version", 1) != 1:
            return False
        if identity in self._seen:
            _check(event == self._seen[identity], "중복 체결 근거의 내용이 변경됐습니다.")
            return False
        order = self.pending.get(code)
        if not order:
            return False
        occurred, collected, available = (moment(event[k]) for k in ("occurred", "collected", "available"))
        expires = moment(order["expires_at"])
        if minute:
            _check(event.get("execution") == liquidity.EXECUTION and event.get("observed_tick") is False
                   and event["kind"] == "tick" and _integer(event.get("range_cost"))
                   and _integer(event.get("bar_volume"), 1) and _integer(event.get("volume"), 1)
                   and event["volume"] <= event["bar_volume"] and collected == available
                   and not available.second and not available.microsecond
                   and occurred == available-timedelta(milliseconds=1))
        elif event.get("execution") == liquidity.EXECUTION:
            return False
        if (event["day"] != order["order_at"][:10]
                or not moment(order["order_at"]) < occurred <= collected <= available
                or available > expires or (available == expires and not minute)
                or available < moment(order.get("last_at", order["order_at"]))):
            return False
        side = order["side"]
        evidence = _evidence(event, side)
        if not evidence:
            return False
        reference, size = evidence
        extra = event["range_cost"] if minute else 0
        qty = min(size, order["remaining"])
        if side == "buy":
            # Cash earmarked for other instruments cannot fund a price jump.
            funds = self.cash - self.reserved + order["reserve"]
            price = _price(side, reference, 1, self.costs, range_cost=extra)["price"]
            # floor(price * qty * (1 + fee)) <= funds, solved exactly in integers.
            qty = min(qty, ((funds+1)*10000-1) // (price*(10000+self.costs["fee_bps"])))
        if not qty:
            return None
        cost = _price(side, reference, qty, self.costs, range_cost=extra)
        self.cash += cost["cashflow"]
        held = self.positions.get(code, 0)
        order["remaining"] -= qty
        if side == "buy":
            self.positions[code] = held + qty
            self.basis[code] = self.basis.get(code, 0) - cost["cashflow"]
            order["reserve"] = min(funds+cost["cashflow"], self.budget(order["reference"], order["remaining"]))
        else:
            allocated = self.basis[code]*qty//held
            self.realized += cost["cashflow"] - allocated
            if held == qty:
                del self.basis[code], self.positions[code]
            else:
                self.positions[code] -= qty
                self.basis[code] -= allocated
        order.update(status="partial", last_at=event["available"])
        if not order["remaining"]:
            self._release(order, "filled", event["available"])
        self._seen[identity] = deepcopy(event)
        self._journal.append(["execute", dict(event=self._seen[identity])])
        self.receipts.append(dict(symbol=code, side=side, qty=qty, reference=reference,
                                  order_id=order["order_id"], remaining=order["remaining"],
                                  order_at=order["order_at"], expires_at=order["expires_at"],
                                  evidence=event["kind"], evidence_id=event["id"], depth=size,
                                  occurred=event["occurred"], available=event["available"], **cost))
        if minute:
            self._journal[-1][1]["minute"] = True
            self.receipts[-1].update(evidence=liquidity.EXECUTION, bar_volume=event["bar_volume"],
                                     range_cost=extra, observed_tick=False)
        return True

    def snapshot(self):
        shares = {s:o["remaining"] for s,o in self.pending.items() if o["side"] == "sell"}
        _check(self.cash >= self.reserved >= 0
               and all(0 < q <= self.positions.get(s, 0) for s,q in shares.items())
               and self.cash + sum(self.basis.values()) == self.initial + self.realized)
        return dict(cash=self.cash, available=self.cash-self.reserved, reserved=self.reserved,
                    positions=self.positions.copy(), basis=self.basis.copy(), reserved_shares=shares,
                    open_orders=deepcopy(list(self.pending.values())), realized=self.realized)

    def checkpoint(self):
        return dict(version=VERSION, initial=self.initial, costs=self.costs.copy(), state=self.snapshot(),
                    journal=deepcopy(self._journal), orders=deepcopy(self.orders),
                    receipts=deepcopy(self.receipts), actions=deepcopy(self.actions))

    @classmethod
    def restore(cls, checkpoint):
        _check(checkpoint["version"] == VERSION)
        account = cls(checkpoint["initial"], **checkpoint["costs"])
        apply = dict(submit=account.submit, execute=account.execute, cancel=account.cancel,
                     expire=account.expire, apply_action=account.apply_action)
        for action, params in checkpoint["journal"]:
            _check(action in apply)
            apply[action](**params)
        _check(checkpoint == account.checkpoint(), "재시작 원장 대조 실패")
        return account


def _period(frame):
    if frame.get("execution") != liquidity.EXECUTION:
        return PERIOD
    minutes = frame.get("interval_minutes")
    _check(frame.get("live") is False and type(minutes) is int and minutes in (1,5,15,30))
    return timedelta(minutes=minutes)


def _marks(frame, opening=False):
    at, cutoff = moment(frame["at"]), moment(frame["input_cutoff"])
    _check(at <= cutoff <= moment(frame["decision_at"]) <= moment(frame["order_at"]) < at+_period(frame))
    prices = {}
    for symbol, view in frame["views"].items():
        if not view["ready"]:
            continue
        bar = view["bars"][-1]
        _check(bar["confirmed"] is True and bar["symbol"] == symbol
               and moment(bar["occurred"]) == at <= moment(bar["available"]) <= cutoff
               and _integer(bar["close"], 1))
        if frame.get("cutoff_seq") is not None and moment(bar["available"]) == cutoff:
            _check(_integer(bar.get("ingest_seq")) and bar["ingest_seq"] <= frame["cutoff_seq"])
        prices[symbol] = bar["close"]
    _check(prices and (opening or not frame.get("corporate_actions")), "시세 누락 또는 장중 기업행사")
    return prices


def _targets(choices, marks):
    targets, seen = {}, set()
    for choice in choices:
        code = choice["symbol"]
        _check(code not in seen)
        seen.add(code)
        if choice["intent"] == "target":
            target = choice["approved_bps"]
            _check(code in marks and _integer(target) and target <= 1000 and not choice.get("error"))
            targets[code] = target
        else:
            _check(choice["intent"] in ("keep", "missing") and choice["approved_bps"] is None)
    _check(marks.keys() <= seen)
    return targets


def _step(account, frame, expires_at, targets, marks, latency_ms, execution, rejected):
    ready = moment(frame["order_at"]) + timedelta(milliseconds=latency_ms)
    minute = execution == liquidity.EXECUTION
    _check(moment(frame["at"])+_period(frame) == moment(expires_at)
           and minute == (frame.get("execution") == liquidity.EXECUTION))
    if minute and frame.get("auction"):
        _check(not frame["ticks"] and not account.pending)
        rejected["auction_blocked"] += len(targets)
        return
    equity = account.equity(marks)
    for symbol, target in sorted(targets.items()):
        held, reference = account.positions.get(symbol, 0), marks[symbol]
        qty = min(10, equity*target//(10000*reference))-held if target else held
        if qty <= 0:
            rejected["no_change"] += 1
            continue
        if ready >= moment(expires_at):
            rejected["timeout"] += 1
            continue
        if target:
            funds = account.cash-account.reserved
            while qty and account.budget(reference, qty) > funds:
                qty -= 1
            if not qty:
                rejected["cash"] += 1
                continue
        account.submit(frame["at"]+"/"+symbol, symbol, "buy" if target else "sell", qty,
                       reference, ready.isoformat(), expires_at)
    if not account.pending:
        return
    quote = execution == "quote"
    events = frame.get("quotes" if quote else "ticks", [])
    waiting = set(account.pending)
    slots = set()
    for event in sorted(events, key=lambda e:(moment(e["available"]), e.get("ingest_seq", -1),
                                              moment(e["occurred"]), e["seq"], e["id"])):
        code = event["symbol"]
        if code not in waiting or event["kind"] != ("quote" if quote else "tick"):
            continue
        if frame.get("cutoff_seq") is not None:
            seq = event.get("ingest_seq")
            if not _integer(seq) or seq <= frame["cutoff_seq"]:
                continue
        if minute:
            # One envelope per minute and instrument, even with different event IDs.
            slot = (code, moment(event["available"]))
            if slot in slots:
                continue
            slots.add(slot)
            cfg = frame["liquidity"]
            _check(event["volume"] == min(cfg["max_slice"], event["bar_volume"]*cfg["participation_bps"]//10000))
        filled = account.execute(event, minute=minute)
        if filled is not False:
            if minute and filled and code in account.pending:
                continue
            # Never skip an expensive first print to select a cheaper later one.
            waiting.remove(code)
            if filled is None:
                rejected["cash"] += 1
    rejected["unfilled"] += len(waiting)
    if minute:
        # Residual orders expire at the boundary, before the next observation.
        rejected["expired"] += account.expire(expires_at)


def _reprice(account, marks, multiplier):
    """Sensitivity only. Keep reference, direction and quantity, even if cash would run out."""
    costs = Counter()
    cash = account.initial
    shares = Counter()
    low_cash = cash
    actions = iter(account.actions)
    action = next(actions, None)
    for index in range(len(account.receipts)+1):
        while action and action["after_fills"] == index:
            code = action["event"]["symbol"]
            _check(shares[code] == action["before"])
            shares[code] = action["after"]
            cash += action["credit"]
            action = next(actions, None)
        if index == len(account.receipts):
            break
        fill = account.receipts[index]
        side, qty, code = fill["side"], fill["qty"], fill["symbol"]
        values = _price(side, fill["reference"], qty, account.costs, multiplier,
                        range_cost=fill.get("range_cost", 0))
        if multiplier == 1:
            _check(all(fill[k] == v for k,v in values.items()))
        shares[code] += qty if side == "buy" else -qty
        _check(shares[code] >= 0)
        cash += values["cashflow"]
        low_cash = min(low_cash, cash)
        for name in ("fee", "tax", "slippage", "impact"):
            costs[name] += values[name]
    _check(not action and dict(+shares) == account.positions and (multiplier != 1 or cash == account.cash))
    profit = cash + sum(qty*marks[s] for s,qty in shares.items() if qty) - account.initial
    return dict(mode="fixed_fills", multiplier=multiplier, profit=profit, fills=len(account.receipts),
                cash_shortfall=max(0, -low_cash), fee=costs["fee"], tax=costs["tax"],
                slippage=costs["slippage"], impact=costs["impact"])


def simulate(days, events, policy, *, initial=10_000_000, latency_ms=0, execution="first_tick",
             fee_bps=10, tax_bps=20, slippage_bps=5, impact_bps=0):
    """Single strategy/seed/split. Never reset capital or auto-sell at a known close."""
    _check(days and policy in ("carry", "liquidate") and execution in ("first_tick", "quote")
           and _integer(latency_ms) and latency_ms <= 86_400_000)
    account = Account(initial, fee_bps=fee_bps, tax_bps=tax_bps, slippage_bps=slippage_bps,
                      impact_bps=impact_bps)
    daily, rejected = [], Counter()
    prior = peak = initial
    steps = exposure = index = expired = 0
    drawdown = 0
    for day in days:
        _check(len(day) >= 2 and (not daily or day[0]["at"][:10] > daily[-1]["day"]))
        date = day[0]["at"][:10]
        marks = _marks(day[0], opening=True)
        expired += account.expire(day[0]["at"])
        raw_opening = account.equity(marks)
        for event in day[0].get("corporate_actions", []):
            account.apply_action(event, day[0]["at"])
        opening = account.equity(marks)
        gap = opening - prior
        peak = max(peak, opening)
        drawdown = max(drawdown, 1-opening/peak)
        before = len(account.receipts)
        for i, (frame, following) in enumerate(zip(day, day[1:])):
            _check(index < len(events) and events[index]["at"] == frame["at"]
                   and following["at"][:10] == date)
            if i:
                expired += account.expire(frame["at"])
            targets = _targets(events[index]["choices"], marks)
            if policy == "liquidate" and i == len(day)-2:
                targets = dict.fromkeys(account.positions, 0)
            _step(account, frame, following["at"], targets, marks, latency_ms, execution, rejected)
            marks = _marks(following)
            equity = account.equity(marks)
            peak = max(peak, equity)
            drawdown = max(drawdown, 1-equity/peak)
            exposure += equity - account.cash
            steps += 1
            index += 1
        # Capture the unresolved state before the expiry acknowledgement.
        daily.append(dict(day=date, equity=equity, profit=equity-prior, gap_krw=gap,
                          price_gap_krw=raw_opening-prior, corporate_krw=opening-raw_opening,
                          intraday_krw=equity-opening, fills=len(account.receipts)-before,
                          return_pct=100*(equity-prior)/prior, marks={s:marks[s] for s in account.positions},
                          liquidation_failed=policy == "liquidate" and bool(account.positions),
                          **account.snapshot()))
        prior = equity
    _check(index == len(events))
    repriced = [_reprice(account, marks, m) for m in (0,1,2)]
    base = repriced[1]
    profit = equity-initial
    _check(base["profit"] == profit == sum(d["profit"] for d in daily))
    return dict(profit=profit, return_pct=100*profit/initial, fills=len(account.receipts),
                turnover_krw=sum(r["qty"]*r["price"] for r in account.receipts),
                fee=base["fee"], tax=base["tax"], slippage=base["slippage"], impact=base["impact"],
                avg_invested_pct=100*exposure/steps/initial, max_drawdown_pct=100*drawdown,
                gap_krw=sum(d["gap_krw"] for d in daily), rejected=dict(rejected),
                partial_fills=sum(r["remaining"] > 0 for r in account.receipts),
                expired=expired, liquidation_failures=sum(d["liquidation_failed"] for d in daily),
                reconciled=True, days=daily, receipts=account.receipts, repriced=repriced,
                orders=list(account.orders.values()), actions=account.actions)


def analyze(groups, baseline, policy, *, latency_ms=0, impact_bps=0):
    """Check all Studio validation/test accounts under one frozen-intent scenario."""
    from app import argos_studio as studio

    report, logs = baseline["report"], baseline["logs"]
    settings = {k:report["config"][k] for k in studio._OPTIONS}
    _check(report["version"] == studio.VERSION and report["initial"] == studio.INITIAL
           and report["source"] == report["config"]["source"] and report["seeds"] == list(studio.SEEDS)
           and report["input_id"] == studio._digest([studio.VERSION, report["source"], groups])
           and report["model_id"] == studio._digest([studio.VERSION, report["source"], groups["train"],
                                                      settings, baseline["models"]])
           and report["replay_id"] == studio._replay_digest(report, logs)
           and report["external_requests"] == 0 and not report["promoted"])
    periods = ("validation", "test")
    accounts = [(p,s,k) for p in periods for s in studio.SEEDS for k in studio._POLICIES]
    _check(set(logs) == {f"{p}-{s}-{k}" for p,s,k in accounts})
    costs = {k:report["config"][k] for k in ("fee_bps", "tax_bps", "slippage_bps")}
    # Require a declared common evidence mode. A future quote cannot change earlier execution.
    quote = "quotes" in groups["validation"][0][0]
    _check(all(("quotes" in f) == quote for p in periods for d in groups[p] for f in d[:-1]),
           "호가 실험은 모든 판단 구간에 호가 목록을 지정하세요. 미수신은 빈 목록으로 남깁니다.")
    execution = "quote" if quote else "first_tick"
    rows = []
    for period, seed, strategy in accounts:
        events = logs[f"{period}-{seed}-{strategy}"]
        result = simulate(groups[period], events, policy, initial=report["initial"], execution=execution,
                          latency_ms=latency_ms, impact_bps=impact_bps, **costs)
        rows.append(dict(period=period, seed=seed, strategy=strategy, **result))
    totals = {k:sum(r[k] for r in rows) for k in ("fills", "partial_fills", "expired", "liquidation_failures")}
    summary = dict(version=VERSION, policy=policy, mode="frozen_intents", execution=execution,
                   latency_ms=latency_ms, impact_bps=impact_bps, accounts=len(rows), costs=costs,
                   initial=report["initial"], gap_basis="first_observed_mark",
                   liquidation_window="last_session_5m", reconciled=True, external_requests=0, **totals)
    return dict(summary=summary, rows=rows)
