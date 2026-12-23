"""Walk-forward evaluation on independent paper ledgers. No provider calls or deployment."""
from contextlib import closing
from datetime import datetime, timedelta
import re
import time
from uuid import uuid4

from argos_compare import policy, providers
from app.argos_modules import load
from app.argos_research_lock import research_lease
from argos_replay import (FEE, INITIAL, PERIOD, TAX, Portfolio, _account, _digest,
                          baseline, execution, watch)
from app.argos_timing import moment, normalize_timing, schedule


data = load("data.lab_data")
learning = load("ai.learning")
performance = load("trading.performance")
VERSION = "argos-lab.v2"
SEEDS = (7, 19, 43)
STRATEGIES = ("A", "B", "C", "D", "H", "E")
PERIODS = ("train", "validation", "test")
EPOCHS = 12
DELAY_TIMING = dict(wait_ms=2000, compute_ms=1000, submit_ms=1000)


def _synthetic(scenario):
    if scenario != "delay":
        return data.generate(scenario)
    tape = data.generate()
    # Only move receipt clocks. Retain the original candle, prices and market prints.
    for day in tape["sessions"]:
        for name in ("bars1", "bars5"):
            for rows in day[name].values():
                for row in rows:
                    when = moment(row["occurred"]) + timedelta(seconds=1)
                    row["collected"] = row["available"] = when.isoformat()
    return tape


def clock_ms(start):
    return round((time.perf_counter_ns()-start)/1_000_000, 6)


def fixture_signals(at, codes):
    """Independent, pre-scripted model scores. Neither prices nor future outcomes are inputs."""
    spec = providers.recipe("openai", 1)
    signals = {}
    for code in codes:
        event = dict(event_id="lab-"+code+"-"+at, symbol=code, kind="news", source="합성 뉴스",
                     occurred=at, collected=at, available=at)
        score = (int(_digest(event)[:8],16) % 201-100)/100
        raw = providers.fixture(spec, score > 0, score, "비교용 모의 방향 응답")
        signals[code] = policy.normalize(event, spec, raw, at)
    return signals


def prepare(tape, recorded=None, *, timing=None):
    """Validate the split and bind the same point-in-time inputs to every policy."""
    timing = normalize_timing(timing)
    codes = sorted(tape["universe"])
    if (not isinstance(tape["universe"], dict) or not 1 <= len(codes) <= 200
            or any(not re.fullmatch("[0-9]{6}", s) for s in codes)):
        raise ValueError("실험 모집단 확인 필요")
    if recorded is not None and any(e["symbol"] not in codes for e in recorded.records):
        raise ValueError("저장된 사건 종목이 실험 모집단에 없습니다.")
    groups = {name: [] for name in PERIODS}
    last_day, previous = "", 0
    gaps = 0
    for session in tape["sessions"]:
        split, day, times = session["split"], session["day"], session["times"]
        required = session.get("required", [])
        if (not isinstance(required, list) or not all(s in codes for s in required)
                or len(set(required)) != len(required)):
            raise ValueError("필수 감시 종목을 확인하세요.")
        if (day <= last_day or PERIODS.index(split) < previous or len(times) < 2
                or set(session["bars1"]) != set(codes) or set(session["bars5"]) != set(codes)):
            raise ValueError("훈련·검증·최종 기간과 종목 구성을 확인하세요.")
        last_day, previous = day, PERIODS.index(split)
        start = datetime.fromisoformat(times[0])
        if (start.utcoffset() != timedelta(hours=9) or start.minute % 5 or start.second or start.microsecond
                or times != [(start+i*PERIOD).isoformat() for i in range(len(times))]
                or start.date().isoformat() != day or (start+len(times)*PERIOD).date().isoformat() != day):
            raise ValueError("한국 시간의 연속된 5분 결정 시각이 필요합니다.")
        prints = {}
        for tick in session["ticks"]:
            arrival = moment(tick["available"])
            index = (arrival - start) // PERIOD
            if 0 <= index < len(times):
                prints.setdefault(index, []).append(tick)
        frames = []
        for i in range(len(times)+1):
            at = (start+i*PERIOD).isoformat()
            clocks = schedule(at, timing)
            limits = dict(input_cutoff=clocks["input_cutoff"], cutoff_seq=clocks["cutoff_seq"])
            views = {s:data.observe(session,s,at,**limits) for s in codes}
            missing = [s for s in codes if not views[s]["ready"]]
            gaps += len(missing)
            frame = dict(at=at, views=views, missing=missing, required=required,
                         candidates=baseline.rank(views,2), ticks=prints.get(i, []), **clocks)
            if split != "train" and i < len(times):
                if recorded is None:
                    # Synthetic responses arrive at the close without an ingest
                    # sequence. A tied, sequenced cutoff cannot prove their order.
                    tied = clocks["cutoff_seq"] is not None and clocks["input_cutoff"] == at
                    signals = {} if tied else fixture_signals(at, codes)
                    eligible = [s for s in signals if views[s]["ready"]
                                and policy.eligible(signals[s],clocks["decision_at"])]
                    frame["llm"] = sorted(eligible, key=lambda s:(-signals[s]["score"],s))[:2]
                else:
                    scan = {s:v for s,v in views.items() if v["ready"]}
                    frame["llm"] = recorded.prepare(at,scan,decision_at=clocks["decision_at"],**limits)
                    signals = {s:pair[0] for s,pair in recorded.signals.items()}
                frame["signals"] = signals
            frames.append(frame)
        groups[split].append(frames)
    if not all(groups.values()):
        raise ValueError("세 평가 구간이 모두 필요합니다.")
    return groups, gaps


def _result(intent, target, reason):
    return dict(intent=intent,target_bps=target,reason=reason)


def _decision(key, bundle, view, account, selected, opening):
    """Keep both the original and approved proposal. A learned gate may only reduce an increase."""
    code = view["symbol"]
    held = account["positions"].get(code,0)
    if not view["ready"]:
        missing = _result("missing",None,view["reason"])
        return missing, missing, None, False
    raw = None
    start = time.perf_counter_ns()
    try:
        if key == "H":
            raw = _result("target",1000,"시초 분산 매수") if opening else _result("keep",None,"세션 내 보유")
        elif key in ("C","D"):
            raw = learning.propose(bundle["model"],view,account,selected)
        else:
            raw = baseline.propose(view,selected,held)
        approved = learning.reduce_risk(bundle["risk_model"],view,account,raw) if key == "E" else raw
        for item in (raw, approved):
            intent, weight = item["intent"], item["target_bps"]
            if (not item["reason"] or intent not in ("target","keep","missing")
                    or (intent == "target" and (type(weight) is not int or weight not in (0,500,1000)
                        or (weight > 0 and not selected) or (weight == 0 and not held)))
                    or (intent != "target" and weight is not None)):
                raise ValueError
        if key == "E":
            target = raw["target_bps"]
            if (not target and (approved["intent"],approved["target_bps"]) != (raw["intent"],target)
                    or target and approved["intent"] == "target" and not 0 < approved["target_bps"] <= target):
                raise ValueError
        if raw["intent"] == "missing" or approved["intent"] == "missing":
            raise ValueError
        return raw, approved, clock_ms(start), False
    except (ArithmeticError, AttributeError, IndexError, KeyError, RuntimeError, TypeError, ValueError):
        refusal = _result("missing",None,"추론 실패 또는 정책 한도 위반 · 주문 보류")
        return refusal, refusal, clock_ms(start), True


def _mark(frame, marks):
    for s, view in frame["views"].items():
        if view["ready"]:
            marks[s] = view["bars"][-1]["close"]


def _clocks(frame):
    return {k:frame[k] for k in ("input_cutoff", "cutoff_seq", "decision_at", "order_at")}


def _session(frames, strategy, seed, models):
    marks, peak = {}, INITIAL
    with closing(Portfolio(":memory:",initial_cash=INITIAL,
                           clock=lambda:datetime.fromisoformat(frames[0]["at"]))) as ledger:
        for index,(current, following) in enumerate(zip(frames, frames[1:])):
            at, views = current["at"], current["views"]
            candidates = (list(views) if strategy == "H" else current["llm"]
                          if strategy in ("B","D") else current["candidates"])
            _mark(current,marks)
            before = _account(ledger,marks)
            peak = max(peak,before["equity"])
            before["peak"] = peak
            subscriptions, _, required = watch(before,candidates,(),len(views))
            required.update(current["required"])
            unavailable = sorted(required.intersection(current["missing"]))
            blocked = subscriptions["blocked"] or bool(unavailable)
            proposals, metadata = [], {}
            batch_id = f"{strategy}-{seed}-{at}"
            for code, view in views.items():
                candidate = code in candidates
                raw, approved, delay, failed = _decision(strategy,models,view,before,candidate,index==0)
                metadata[code] = dict(proposal=raw, risk=approved, candidate=candidate,
                                      ready=view["ready"], inference_ms=delay, failed=failed)
                proposals.append(dict(approved, symbol=code,decision_id=batch_id+"-"+code))
            rows = execution.execute(ledger,at,proposals,marks,current["ticks"],
                                     blocked=blocked,fee_bps=FEE,tax_bps=TAX,order_at=current["order_at"])
            for row in rows:
                row.update(metadata[row["symbol"]])
                if row["status"] == "filled" and (row["qty"] > 10 or not row["ready"] or blocked
                        or (row["side"] == "buy" and not row["candidate"])):
                    raise RuntimeError("고정 한도 또는 승인 경계 위반")
            _mark(following,marks)
            after = _account(ledger,marks)
            after["peak"] = max(peak,after["equity"])
            # Last-known marks are display-only across a mandatory gap. An optional
            # candidate without any exposure has no effect on the account return.
            _, _, next_required = watch(after,(),(),len(views))
            next_required.update(following["required"])
            gap = blocked or bool(next_required.intersection(following["missing"]))
            last = index == len(frames)-2
            yield dict(id=batch_id, at=at, next_at=following["at"], blocked=blocked,
                       candidates=candidates, active=subscriptions["active"], missing=current["missing"],
                       before=before, rows=rows, after=after, missing_required=unavailable, **_clocks(current),
                       reward=None if gap else after["equity"]-before["equity"],
                       terminal=gap or last, end="gap" if gap else "close" if last else None,
                       next_id=None if gap or last else f"{strategy}-{seed}-{following['at']}")


def evaluate(days, strategy, seed, period, models):
    journal, trace, fills, durations = [], [], [], []
    failures = accumulated = 0
    curve = [dict(at=days[0][0]["at"],equity=INITIAL)]
    for frames in days:
        for step in _session(frames,strategy,seed,models):
            journal.append(step)
            curve.append(dict(at=step["next_at"],equity=step["after"]["equity"]+accumulated,
                              continuous=step["end"] != "gap"))
            for r in step["rows"]:
                failures += int(r["failed"])
                if r["inference_ms"] is not None:
                    durations.append(r["inference_ms"])
                if r["status"] == "filled":
                    fills.append(r)
            # The UI shows one representative decision. The export preserves all symbols.
            row = min(step["rows"],key=lambda r:(not r["failed"], r["ready"],
                      r["proposal"]==r["risk"], r["status"]!="filled", not r["candidate"]))
            short = {k:row[k] for k in ("symbol","decision_id","approved_bps","side","qty",
                                         "price","fee","tax","status")}
            short.update(at=step["at"],reward=step["reward"],terminal=step["terminal"], **_clocks(step),
                         intent=row["proposal"]["intent"],target_bps=row["proposal"]["target_bps"],
                         reason=" · ".join(dict.fromkeys((row["proposal"]["reason"],row["reason"],row["detail"]))))
            trace.append(short)
        accumulated += journal[-1]["after"]["profit"]
    metrics = performance.metrics(curve,fills,durations,failures)
    return dict(strategy=strategy,seed=seed,period=period,curve=curve,metrics=metrics,trace=trace), journal


@research_lease()
def experiment(scenario="normal", *, progress=lambda p,m: None, dataset=None, recorded=None, timing=None):
    """Train on the first split only. Freeze all checkpoints before evaluating either holdout."""
    if scenario not in ("normal","gap","delay","custom") or (scenario=="custom") != (dataset is not None):
        raise ValueError("실험 시나리오를 확인하세요.")
    progress(1,"확정 봉과 시점 확인 중")
    timing = normalize_timing(DELAY_TIMING if scenario == "delay" and timing is None else timing)
    tape = _synthetic(scenario) if dataset is None else dataset
    groups, gaps = prepare(tape, recorded, timing=timing)
    periods = {p:[frames[0]["at"][:10] for frames in days] for p,days in groups.items()}
    trained, checkpoints, runs, logs = [], {}, [], {}
    for i, seed in enumerate(SEEDS):
        progress(5+i*8, f"초기값 {seed} · 공유 Q 정책과 위험 정책 학습 중")
        start = time.perf_counter_ns()
        result = learning.train(groups["train"],seed,epochs=EPOCHS,fee_bps=FEE,tax_bps=TAX)
        learning.validate(result["model"],"trade")
        learning.validate(result["risk_model"],"risk")
        checkpoints[str(seed)] = result
        trained.append(dict(result["stats"],seed=seed,elapsed_ms=clock_ms(start),
                            model_id=result["model"]["digest"],risk_id=result["risk_model"]["digest"]))
    frozen = _digest(checkpoints)
    for split in ("validation","test"):
        for seed in SEEDS:
            for key in STRATEGIES:
                progress(30+int(62*len(runs)/(2*len(SEEDS)*len(STRATEGIES))),
                         f"{'검증' if split=='validation' else '최종 평가'} · {seed} · {key}")
                run, journal = evaluate(groups[split],key,seed,split,checkpoints[str(seed)])
                runs.append(run)
                logs[f"{split}-{seed}-{key}"] = journal
    if _digest(checkpoints) != frozen:
        raise RuntimeError("평가 중 학습 모델이 변경됐습니다.")
    progress(94,"사전 기준 대조 · 기록 저장 중")
    execution_id = uuid4().hex
    observations = {}
    for period, days in groups.items():
        frames = [f for day in days for f in day[:-1]]
        total = len(frames)*len(tape["universe"])
        observations[period] = dict(ready=total-sum(len(f["missing"]) for f in frames), total=total)
    report = dict(run_id=execution_id, execution_id=execution_id, version=VERSION, scenario=scenario,
                  universe=tape["universe"], timing=timing, observations=observations,
                  periods=periods, seeds=list(SEEDS), training=trained, initial_cash=INITIAL, fee_bps=FEE,
                  tax_bps=TAX, runs=runs, gate=performance.gate(runs, SEEDS, gaps),
                  source="synthetic" if dataset is None else "custom", gaps=gaps, model_digest=frozen,
                  llm="fixture" if recorded is None else "recorded", data_digest=_digest(tape))
    inputs = {f["at"]:dict(candidates=f["candidates"],missing=f["missing"], required=f["required"],
                            missing_reasons={s:f["views"][s]["reason"] for s in f["missing"]},
                            llm=f.get("llm",[]),signals=f.get("signals",{}), **_clocks(f))
              for days in groups.values() for frames in days for f in frames}
    archive = dict(summary=report, dataset=tape, inputs=inputs, checkpoints=checkpoints, logs=logs)
    if recorded is not None:
        archive.update(captures=recorded.captures, selection_config=recorded.config)
        for run in runs:
            if run["strategy"] in ("B","D"):
                run["metrics"]["ai_cost"] = None  # No billing record in an imported response.
    report["input_fingerprint"] = _digest(dict(
        version=VERSION, data=report["data_digest"], timing=timing, seeds=list(SEEDS), epochs=EPOCHS,
        initial_cash=INITIAL, fee_bps=FEE, tax_bps=TAX, inputs=inputs,
        config=archive.get("selection_config"), captures=archive.get("captures")))
    archive["checksum"] = _digest(archive)
    return archive
