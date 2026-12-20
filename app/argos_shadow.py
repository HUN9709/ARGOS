"""Offline strategy diagnostics. No access to the running paper ledger or provider clients."""
from collections import Counter
from contextlib import closing
from time import perf_counter_ns
from uuid import uuid4

from app.argos_experiment import (DELAY_TIMING, EPOCHS, SEEDS, _clocks, _mark, _synthetic,
                              clock_ms, learning, performance, policy, prepare, providers)
from argos_replay import (FEE, INITIAL, TAX, Portfolio, _account, _digest, baseline,
                          execution, watch)
from app.argos_timing import moment, normalize_timing


VERSION = "shadow.v1"
STRATEGIES = {
    "A": ("모의 GPT", "모의 GPT 후보 편입 시 매수, 후보 이탈 시 청산"),
    "B": ("모의 Claude", "모의 Claude 후보 편입 시 매수, 후보 이탈 시 청산"),
    "C": ("모의 GPT + 매매 Q", "A와 같은 후보에 공유 Q 정책으로 매매 시점 결정"),
    "D": ("모의 GPT + 매매 Q + 위험 Q", "C의 매매 판단에 위험 Q의 증액 제한 추가"),
    "E": ("가격 고정 규칙", "가격과 거래량을 쓰는 기존 재생 기준선"),
    "F": ("단순 보유", "매일 첫 판단에 전 종목 분산 매수 후 세션 종료까지 보유"),
}
STAGES = ("analyzed", "candidates", "ready", "proposed", "approved", "submitted", "filled")


def validate(options):
    if (type(options) is not dict or options.keys() != {"scenario", "period", "seed"}
            or options["scenario"] not in ("normal", "gap", "delay")
            or options["period"] not in ("validation", "test")
            or type(options["seed"]) is not int or options["seed"] not in SEEDS):
        raise ValueError("진단 시나리오, 평가 구간과 학습 시드를 확인하세요.")


def _signals(frame):
    """Keep the lab's GPT fixture and generate a second response from the same event ID."""
    at = frame["at"]
    spec = providers.recipe("anthropic", 1)
    signals = {}
    for code in frame["views"]:
        event = dict(event_id="lab-"+code+"-"+at, symbol=code, kind="news", source="합성 뉴스",
                     occurred=at, collected=at, available=at)
        score = (int(_digest(["anthropic", event])[:8], 16) % 201-100)/100
        raw = providers.fixture(spec, score > 0, score, "비교용 모의 방향 응답")
        signals[code] = policy.normalize(event, spec, raw, at)
    return {"openai":frame["signals"], "anthropic":signals}


def _candidates(key, frame, signals, opening):
    if key == "E":
        return frame["candidates"]
    if key == "F":
        return list(frame["views"]) if opening else []
    model = signals["anthropic" if key == "B" else "openai"]
    # Select independently of bar readiness. Missing quotes must remain visible in the funnel.
    eligible = [s for s, signal in model.items() if policy.eligible(signal, frame["order_at"])]
    return sorted(eligible, key=lambda s:(-model[s]["score"], s))[:2]


def _decide(key, bundle, view, before, candidate):
    """No access to the next candle or any executable print during proposal and risk review."""
    held = before["positions"].get(view["symbol"], 0)
    if not view["ready"]:
        raw = dict(intent="missing", target_bps=None, reason=view["reason"])
    elif key in ("C","D"):
        raw = learning.propose(bundle["model"], view, before, candidate)
    elif key == "E":
        raw = baseline.propose(view, candidate, held)
    elif candidate:
        raw = dict(intent="target", target_bps=1000, reason="시초 분산 매수" if key=="F" else "후보 편입")
    elif key != "F" and held:
        raw = dict(intent="target", target_bps=0, reason="후보 이탈 · 청산")
    else:
        raw = dict(intent="keep", target_bps=None, reason="세션 내 보유" if key=="F" else "선정 대상 밖")
    proposal = baseline.intent_v2(raw)
    risk = proposal
    if key == "D" and proposal["intent"] == "INCREASE_TO":
        risk = baseline.intent_v2(learning.reduce_risk(bundle["risk_model"], view, before, raw))
        if risk["intent"] not in ("KEEP", "ABSTAIN") and (
                risk["intent"] != "INCREASE_TO" or risk["target_bps"] > proposal["target_bps"]):
            raise ValueError("위험 정책의 승인 범위 초과")
    if not candidate and proposal["intent"] == "INCREASE_TO":
        raise ValueError("후보 외 종목 증액 불가")
    return proposal, risk


def _session(key, frames, signals, bundle):
    marks, peak = {}, INITIAL
    with closing(Portfolio(":memory:", initial_cash=INITIAL,
                           clock=lambda:moment(frames[0]["at"]))) as ledger:
        for i, (frame, following) in enumerate(zip(frames, frames[1:])):
            at, views = frame["at"], frame["views"]
            candidates = _candidates(key, frame, signals[at], i == 0)
            _mark(frame, marks)
            before = _account(ledger, marks)
            peak = max(peak, before["equity"])
            before["peak"] = peak
            plan, _, required = watch(before, candidates, (), len(views))
            missing = sorted((required | set(frame["required"])).intersection(frame["missing"]))
            blocked = plan["blocked"] or bool(missing)
            decisions, meta = [], {}
            for code, view in views.items():
                start = perf_counter_ns()
                candidate = code in candidates
                raw, risk = _decide(key, bundle, view, before, candidate)
                meta[code] = dict(candidate=candidate, ready=view["ready"], proposal=raw, risk=risk,
                                  inference_ms=clock_ms(start))
                decisions.append(dict(risk, symbol=code, decision_id=f"shadow-{key}-{at}-{code}"))
            rows = execution.execute(ledger, at, decisions, dict(marks), frame["ticks"],
                                     blocked=blocked, fee_bps=FEE, tax_bps=TAX, order_at=frame["order_at"])
            for row in rows:
                row.update(meta[row["symbol"]])
                if row["status"] == "filled" and (blocked or not row["ready"]
                        or row["side"] == "buy" and not row["candidate"]
                        or not moment(frame["order_at"]) < moment(row["filled_at"]) < moment(following["at"])):
                    raise ValueError("진단 계좌의 주문 경계 위반")
            _mark(following, marks)
            after = _account(ledger, marks)
            peak = max(peak, after["equity"])
            _, _, required = watch(after, (), (), len(views))
            gap = blocked or bool((required | set(following["required"])).intersection(following["missing"]))
            yield dict(at=at, next_at=following["at"], candidates=candidates, before=before, after=after,
                       rows=rows, blocked=blocked, missing_required=missing, continuous=not gap, **_clocks(frame))


def _stage(row):
    """Exclusive attribution to the first stage at which a candidate did not progress."""
    if not row["candidate"]:
        return 1, "종목 선정", "선정 대상 밖"
    if not row["ready"]:
        return 2, "시세 준비", row["proposal"]["reason"]
    if row["proposal"]["intent"] != "INCREASE_TO":
        return 3, "매매 판단", row["proposal"]["reason"]
    if row["risk"]["intent"] != "INCREASE_TO":
        return 4, "위험 심사", row["risk"]["reason"]
    if row["risk_reason"] in ("at_target", "below_lot"):
        return 3, "수량 산정", row["detail"]
    if row["approved_qty"] == 0 or row["side"] != "buy":
        return 4, "위험 심사", row["detail"] or "추가 매수 수량 없음"
    if row["status"] == "blocked":
        return 5, "주문 제출", row["detail"]
    if row["status"] != "filled":
        return 6, "체결", row["detail"]
    return 7, "매수 체결", ""


def _follow(row, step, first, following, stage, reason):
    """One independent share, marked at the next close. Never credit the shadow ledger."""
    code = row["symbol"]
    obs = dict(decision_id=row["decision_id"], symbol=code, at=step["at"], stage=stage, reason=reason,
               order_at=step["order_at"], entry_at=None, entry_price=None, end_at=following["at"],
               end_price=None, net=None, return_pct=None, unavailable=None, fee=None, tax=None)
    if code not in first:
        return dict(obs, unavailable="주문 가능 시각 이후 체결가 없음")
    tick = first[code][1]
    price = tick["price"]
    obs.update(entry_at=tick["occurred"], entry_price=price, tick_id=tick["id"])
    view = following["views"][code]
    if not row["ready"] or not view["ready"]:
        return dict(obs, unavailable="기준 또는 다음 봉 누락")
    end = view["bars"][-1]["close"]
    entry_fee = price * FEE // 10000
    fee = entry_fee + end * FEE // 10000
    tax = end * TAX // 10000
    net = end - price - fee - tax
    return dict(obs, end_price=end, net=net, return_pct=100*net/(price+entry_fee), fee=fee, tax=tax)


def _evaluate(key, days, signals, bundle):
    counts = dict.fromkeys(STAGES, 0)
    reasons = Counter()
    journal, declined, fills, durations = [], [], [], []
    accumulated = failures = 0
    curve = [dict(at=days[0][0]["at"], equity=INITIAL)]
    for frames in days:
        for index, step in enumerate(_session(key, frames, signals, bundle)):
            journal.append(step)
            curve.append(dict(at=step["next_at"], equity=accumulated+step["after"]["equity"],
                              continuous=step["continuous"]))
            # Follow-up prices are first consulted after the full batch has been decided.
            first = execution._first_ticks(frames[index]["ticks"], moment(step["at"]), moment(step["order_at"]))
            for row in step["rows"]:
                durations.append(row["inference_ms"])
                failures += int(row["ready"] and row["proposal"]["intent"] == "ABSTAIN")
                if row["status"] == "filled":
                    fills.append(row)
                n, stage, reason = _stage(row)
                for name in STAGES[:n]:
                    counts[name] += 1
                row.update(stage=stage, stage_reason=reason)
                if not (row["status"] == "filled" and row["side"] == "buy"):
                    obs = _follow(row, step, first, frames[index+1], stage, reason)
                    row["followup"] = obs
                    if row["candidate"]:
                        declined.append(obs)
                        reasons[stage, reason] += 1
        accumulated += journal[-1]["after"]["profit"]
    metrics = performance.metrics(curve, fills, durations, failures)
    metrics.update(avg_ms=sum(durations)/len(durations), max_ms=max(durations))
    name, description = STRATEGIES[key]
    account = dict(id=key, name=name, description=description, metrics=metrics, curve=curve, funnel=counts,
                   reasons=[dict(stage=s, reason=r, count=v) for (s,r),v in reasons.most_common()],
                   opportunities=declined)
    return account, journal


def diagnose(*, scenario="normal", period="test", seed=7):
    validate(dict(scenario=scenario, period=period, seed=seed))
    timing = normalize_timing(DELAY_TIMING if scenario == "delay" else None)
    tape = _synthetic(scenario)
    groups, _ = prepare(tape, timing=timing)
    days = groups[period]
    bundle = learning.train(groups["train"], seed, epochs=EPOCHS, fee_bps=FEE, tax_bps=TAX)
    model_digest = _digest(bundle)
    signals = {frame["at"]:_signals(frame) for frames in days for frame in frames[:-1]}
    spec = dict(version=VERSION, source="synthetic", scenario=scenario, period=period, seed=seed,
                days=[frames[0]["at"][:10] for frames in days], timing=timing, universe=tape["universe"],
                initial_cash=INITIAL, fee_bps=FEE, tax_bps=TAX, dataset_hash=_digest(tape),
                epochs=EPOCHS, model_digest=model_digest, signals_hash=_digest(signals),
                external_calls=0, promoted=False)
    accounts, logs = [], {}
    for key in STRATEGIES:
        summary, logs[key] = _evaluate(key, days, signals, bundle)
        accounts.append(summary)
    if _digest(bundle) != model_digest:
        raise RuntimeError("평가 중 모델이 변경됐습니다.")
    report = dict(spec, input_fingerprint=_digest(spec), run_id=uuid4().hex, accounts=accounts)
    archive = dict(report=report, logs=logs, signals=signals, dataset=tape, models=bundle)
    archive["checksum"] = _digest(archive)
    return archive
