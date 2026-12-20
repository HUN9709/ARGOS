"""Offline Studio G decision audit and exposure controls for independent 4.6 accounts."""
from collections import Counter
from hashlib import sha256
from math import ceil, isfinite
from statistics import fmean

from app import argos_ledger46 as ledger
from app import argos_studio as studio
from argos_replay import _serialize


VERSION = "argos.diagnostics46.v1"
_COST = dict(fee_bps=10, tax_bps=20, slippage_bps=5)
_SCALES = (0, 2000, 4000, 6000, 8000, 10000)


def _check(ok):
    if not ok:
        raise ValueError("진단 대상의 정책·시드·시점·판단 기록을 확인하세요.")


def explain(diagnostics, fills):
    """Describe observed stages separately. A zero fill count alone says nothing about Q."""
    d = Counter(diagnostics)
    if fills:
        start = f"매수 {d['buy_fills']}건·매도 {d['sell_fills']}건 체결"
    elif not d["candidates"]:
        start = "매수 후보 없음"
    elif not d["buy_proposals"]:
        start = "매수 제안 없음"
    elif not d["approved_buys"]:
        start = "매수 제안 후 승인 보류"
    else:
        start = "매수 승인 후 체결 없음"
    details = [f"후보 {d['candidates']}건"]
    d.setdefault("candidate_unseen", d["unseen"])
    for name, label in (("known_keep", "학습한 후보 유지"), ("candidate_unseen", "후보 미학습"),
                        ("missing", "자료 누락"), ("no_candidate", "비후보"), ("limit", "한도 제한"),
                        ("veto", "위험 심사 보류"), ("timeout", "시간 초과"), ("unfilled", "미체결"),
                        ("partial_fills", "부분 체결"), ("liquidation_failures", "청산 미완료")):
        if d[name]:
            details.append(f"{label} {d[name]}건")
    return start + " · " + ", ".join(details)


def _entry_reward(state, current, future, account, code):
    """Post-hoc one-symbol enter vs keep. Do not feed this outcome back into the policy."""
    learning = studio.learning
    _, hold, _ = learning._move(current, future, account, {}, 0, 0)
    summary = state.setdefault("entry_minus_keep", [])
    for scale in (0, 1, 2):
        _, gains, fills = learning._move(current, future, account, {code: learning.LIMIT},
                                         _COST["fee_bps"]*scale, _COST["tax_bps"]*scale,
                                         _COST["slippage_bps"]*scale)
        if len(summary) == scale:
            summary.append(dict(cost_multiplier=scale, fills=0, positive=0, total_krw=0))
        delta = gains[code]-hold[code]
        row = summary[scale]
        row["fills"] += fills
        row["positive"] += int(delta > 0)
        row["total_krw"] += delta


def _trace(days, model, events):
    """Recover the pre-decision state. Use the logged actions, never the next reward, to replay."""
    learning = studio.learning
    states = {}
    counts = Counter(dict.fromkeys(("decisions", "candidates", "no_candidate", "known_keep", "unseen",
                                    "missing", "limit", "veto", "unfilled", "buy_fills", "sell_fills",
                                    "buy_proposals", "sell_proposals", "approved_buys", "ties",
                                    "all_known_keep", "candidate_unseen"), 0))
    index = 0
    for day in days:
        account = dict(cash=studio.INITIAL, equity=studio.INITIAL, available=studio.INITIAL,
                       peak=studio.INITIAL, positions={}, reserved=0, open_orders=[])
        for frame, following in zip(day, day[1:]):
            event = events[index]
            index += 1
            _check(event["at"] == frame["at"] and
                   [c["symbol"] for c in event["choices"]] == sorted(frame["views"]))
            targets = {}
            receipts = {r["symbol"]: r for r in event["fills"]}
            current, future = learning._frame(frame), learning._frame(following)
            for choice in event["choices"]:
                symbol, candidate = choice["symbol"], choice["candidate"]
                _check(candidate == (symbol in frame["candidates"]))
                counts["decisions"] += 1
                counts["candidates" if candidate else "no_candidate"] += 1
                obs = learning._observe(frame["views"][symbol])
                if not obs or choice["error"] or choice["intent"] == "missing":
                    counts["missing"] += 1
                    continue
                key, allowed = learning._options("trade", obs, account, symbol, candidate, model["fee_bps"])
                values = model["q"].get(key)
                _check(choice["known"] is (values is not None))
                raw = choice["proposal_bps"]
                action = "keep" if raw is None else "enter" if raw else "exit"
                _check(action == (max(allowed, key=values.get) if values else "keep"))
                counts["unseen"] += int(values is None)
                counts["limit"] += int(candidate and action == "keep" and "enter" not in allowed)
                counts["all_known_keep"] += int(values is not None and action == "keep")
                counts["known_keep"] += int(candidate and values is not None and action == "keep")
                counts["candidate_unseen"] += int(candidate and values is None)
                counts["ties"] += int(bool(values) and "enter" in allowed and values["keep"] == values["enter"])
                counts["buy_proposals"] += int(action == "enter")
                counts["sell_proposals"] += int(action == "exit")
                counts["approved_buys"] += int(bool(choice["approved_bps"]))
                counts["veto"] += int(action == "enter" and not choice["approved_bps"])
                if choice["intent"] == "target":
                    targets[symbol] = choice["approved_bps"]
                    counts["unfilled"] += int(symbol not in receipts)
                if symbol in receipts:
                    counts[receipts[symbol]["side"] + "_fills"] += 1
                state = states.setdefault((key, candidate, allowed, action), dict(
                    key=key, candidate=candidate, allowed=list(allowed), action=action,
                    q_micro_bps=values, example=dict(at=event["at"], symbol=symbol),
                    decisions=0, fills=0, reward_krw=0))
                state["decisions"] += 1
                state["fills"] += int(symbol in receipts)
                state["reward_krw"] += event["rewards"][symbol]
                if "enter" in allowed:
                    _entry_reward(state, current, future, account, symbol)
            account, gains, fills = learning.replay_step(frame, following, account, targets, **_COST)
            _check((account["equity"], gains, fills) == (event["equity"], event["rewards"], event["fills"]))
    _check(index == len(events))
    return dict(counts), list(states.values())


def _reprice(receipts, profit, multiplier):
    """Keep reference prints, quantities and ending marks. Replace execution costs once."""
    before = sum(r["fee"] + r["tax"] + r["slippage"] for r in receipts)
    prices = [ledger._price(r["side"], r["reference"], r["qty"], dict(_COST, impact_bps=0), multiplier)
              for r in receipts]
    after = sum(p["fee"] + p["tax"] + p["slippage"] for p in prices)
    return dict(cost_multiplier=multiplier, fills=len(receipts), costs=after, profit=profit+before-after)


def diagnose():
    """Reproduce the published G fixture. No settings, archive, or live inputs are accepted."""
    groups = studio._synthetic()
    rows = []
    for seed in studio.SEEDS:
        comparisons = []
        for epochs, scale in ((12, 1), (12, 0), (12, 2), (1, 1), (24, 1)):
            costs = {k: v*scale for k, v in _COST.items()}
            bundle = studio.learning.train(groups["train"], seed, epochs=epochs, **costs)
            result, events = studio._evaluate(groups["test"], "test", "trade_q", seed, bundle, costs)
            model = bundle["model"]
            comparisons.append(dict(epochs=epochs, cost_multiplier=scale, model_id=model["digest"],
                                    training=bundle["stats"], fills=result["fills"], profit=result["profit"],
                                    proposals=result["entries"], unseen=result["unseen"], holds=result["holds"]))
            if (epochs, scale) != (12, 1):
                continue
            counts, states = _trace(groups["test"], model, events)
            receipts = [r for frame in events for r in frame["fills"]]
            fixed = [_reprice(receipts, result["profit"], m) for m in (0, 1, 2)]
            _check(len(receipts) == result["fills"] and fixed[1]["profit"] == result["profit"]
                   == sum(s["reward_krw"] for s in states))
            reason = explain(counts, len(receipts))
            if not receipts and counts["candidates"] and counts["known_keep"] == counts["candidates"] and not (
                    counts["ties"] or counts["limit"] or counts["unseen"] or counts["missing"]):
                reason += ". 모든 후보에서 유지 Q값이 매수 Q값보다 높았습니다."
            rows.append(dict(seed=seed, fills=len(receipts), reason=reason, profit=result["profit"],
                             diagnostics=counts, states=states, receipts=receipts, trace_id=studio._digest(events),
                             fixed=fixed, retrained=comparisons))
    return dict(version=VERSION, source="synthetic", studio=studio.VERSION, input_id=studio._digest(groups),
                rows=rows, costs=_COST.copy(), epochs=12, risk_gate=False, external_requests=0,
                method="실험실 G의 일별 초기화 원장입니다. 매매 Q에 별도 위험 Q 심사를 적용하지 않습니다.",
                reward="종목별 다음 구간의 비용 차감 손익을 직전 계좌 자산 대비 bp로 환산합니다. "
                       "Q값은 이후 보상을 할인해 포함하며 단위는 100만분의 1bp입니다.",
                entry_minus_keep="매수가 가능했던 각 판단에서 그 종목만 매수했다고 가정한 다음 구간의 유지 대비 "
                                 "손익 차이입니다. 중복된 가정이므로 계좌 성과나 학습 입력으로 사용하지 않습니다.",
                limitation="체결 고정 재계산은 같은 거래에 다른 비용을 적용합니다. 재학습 비교는 비용 또는 반복 횟수를 "
                           "바꿔 같은 합성 구간을 다시 평가한 탐색 결과입니다. 무거래 원인을 비용 하나로 확정할 수 없습니다.")


def calibrate(days, seed, bundle, **execution):
    """Minimise absolute exposure error on validation only. Profit never breaks ties."""
    from app.argos_feedback import evaluate

    dates = [d[0]["at"][:10] for d in days]
    _check(dates and dates == sorted(set(dates)))
    risk = evaluate(days, "risk_q", seed, bundle, **execution)
    target = risk["avg_invested_pct"]
    candidates = []
    for scale in _SCALES:
        row = evaluate(days, "scaled", seed, bundle, scale_bps=scale, **execution)
        exposure = row["avg_invested_pct"]
        _check(isfinite(exposure) and isfinite(target))
        candidates.append(dict(scale_bps=scale, exposure_pct=exposure,
                               exposure_gap_bps=round(abs(target-exposure)*100, 10)))
    best = min(candidates, key=lambda c: (c["exposure_gap_bps"], c["scale_bps"]))
    return dict(**best, seed=seed, validation_days=dates, risk_exposure_pct=target, candidates=candidates)


def _downside(account):
    returns = [d["return_pct"] for d in account["days"]]
    n = ceil(len(returns)*.05)
    tail = fmean(sorted(returns)[:n])
    return dict(profit=account["profit"], fills=account["fills"], exposure_pct=account["avg_invested_pct"],
                max_drawdown_pct=account["max_drawdown_pct"], worst_day_pct=min(returns), tail_days=n,
                tail_return_pct=tail, tail_loss_pct=max(0, -tail))


def compare(rule, scaled, risk_q, tolerance_bps):
    """Same-proposal quantities diagnose the gate. Outcomes use three independent ledgers."""
    _check(type(tolerance_bps) is int and 0 <= tolerance_bps <= 10000)
    scale = scaled["scale_bps"]
    dates = [d["day"] for d in rule["days"]]
    _check(dates and dates == sorted(set(dates)) and scale == rule["proposal_scale_bps"]
           and type(scale) is int and 0 <= scale <= 10000)
    if "validation_days" in scaled:
        _check(scaled["validation_days"] and max(scaled["validation_days"]) < dates[0])
    accounts = dict(rule=rule, scaled=scaled, risk_q=risk_q)
    for strategy, account in accounts.items():
        _check(account["seed"] == rule["seed"] and account["strategy"] == strategy
               and account["reconciled"] is True and account["external_requests"] == 0 and not account["promoted"]
               and all(account[key] == rule[key] for key in
                       ("version","mode","execution","policy","initial","latency_ms","costs","steps"))
               and [d["day"] for d in account["days"]] == dates
               and sum(d["profit"] for d in account["days"]) == account["profit"]
               and sum(d["fills"] for d in account["days"]) == account["fills"]
               and all(isfinite(d["return_pct"]) for d in account["days"])
               and isfinite(account["avg_invested_pct"]) and isfinite(account["max_drawdown_pct"]))
    proposals = rule.get("proposals")
    _check(isinstance(proposals, list) and len(proposals) == rule.get("proposal_count"))
    ids = [p["proposal_id"] for p in proposals]
    _check(len(set(ids)) == len(ids))
    digest = sha256()
    for proposal in proposals:
        _check(proposal["proposal_id"] == f"{rule['seed']}/{proposal['at']}/{proposal['symbol']}"
               and proposal["at"][:10] in dates and 0 < proposal["qty"] <= 10
               and 0 <= proposal["risk_qty"] <= proposal["qty"]
               and 0 <= proposal["scaled_qty"] <= proposal["qty"])
        digest.update(_serialize(proposal).encode())
    _check(digest.hexdigest() == rule.get("proposal_digest"))
    gap = round(100*(risk_q["avg_invested_pct"]-scaled["avg_invested_pct"]), 10)
    matched = abs(gap) <= tolerance_bps
    active = all(a["fills"] > 0 and a["avg_invested_pct"] > 0 for a in accounts.values())
    if not matched:
        reason = "평가 노출 차이가 허용 범위를 벗어나 위험 Q의 독립 효과를 판정할 수 없습니다."
    elif not active or not proposals:
        reason = "무거래 또는 증액 제안 부족으로 위험 감소 효과를 판정할 수 없습니다."
    else:
        reason = "평가 노출 차이가 허용 범위 안입니다. 손실 차이는 해당 합성 기간의 관측값입니다."
    return dict(seed=rule["seed"], scale_bps=scale, tolerance_bps=tolerance_bps, matched=matched,
                exposure_gap_bps=abs(gap), signed_gap_bps=gap, reason=reason,
                comparable=bool(matched and active and proposals), proposal_count=len(proposals),
                proposals=proposals, proposal_digest=digest.hexdigest(),
                quantities={k:sum(p[k] for p in proposals) for k in ("qty", "scaled_qty", "risk_qty")},
                outcomes={k:_downside(a) for k,a in accounts.items()},
                profit_delta_krw={k:risk_q["profit"]-accounts[k]["profit"] for k in ("rule","scaled")},
                forgone_profit_krw={k:max(0, accounts[k]["profit"]-risk_q["profit"]) for k in ("rule","scaled")},
                tail_method="평가일의 하위 5%를 올림한 일수의 평균 수익률과 손실률",
                method="고정 규칙의 같은 증액 제안에서 수량을 대조하고, 손익은 정책별 독립 계좌에서 계산합니다.")
