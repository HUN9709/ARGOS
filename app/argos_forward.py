"""Synthetic and historical walk-forward evaluation. No broker, profile or application state in this worker."""
from app import argos_stats46 as stats
from app.argos_studio import SEEDS, INITIAL, learning
from argos_replay import _digest

VERSION = "argos.forward.v1"
STRATEGIES = ("hold", "rule", "trade_q", "scaled", "risk_q")
FIELDS = ("days","train_days","validation_days","test_days","gap_days","holdout_days","window")
EXECUTION = ("policy","fee_bps","tax_bps","slippage_bps","latency_ms","impact_bps")
DEFAULT = dict(days=84, train_days=24, validation_days=8, test_days=15, gap_days=1, holdout_days=20,
               window="rolling", seed=46, epochs=2, policy="carry", fee_bps=10, tax_bps=20,
               slippage_bps=5, latency_ms=0, impact_bps=0, tolerance_bps=50,
               min_trades=1, min_days=20, min_edge_bps=0)
LIMITS = dict(seed=(0,2147483647), epochs=(1,20), fee_bps=(0,100), tax_bps=(0,100),
              slippage_bps=(0,100), impact_bps=(0,100), latency_ms=(0,60000),
              tolerance_bps=(0,1000), min_days=(1,1260), min_trades=(1,10000), min_edge_bps=(0,1000))
MAX_TRIALS = 5


def check(ok, message="실험 조건 또는 기록이 일치하지 않습니다."):
    if not ok:
        raise ValueError(message)


def plan(cfg,market=None):
    from app import argos_walk as walk, argos_diagnostics46 as diag, argos_feedback as feedback
    check(type(cfg) is dict and cfg.keys() == DEFAULT.keys() and cfg["policy"] in ("carry","liquidate")
          and all(type(cfg[k]) is int and lo <= cfg[k] <= hi for k,(lo,hi) in LIMITS.items()))
    schedule = walk.folds(**{k:cfg[k] for k in FIELDS})
    splits = schedule["folds"] + [schedule["final"]]
    workload = sum((s["train"][1]-s["train"][0])*cfg["epochs"] for s in splits)
    check(len(splits) <= 32 and workload <= 18000 and len(splits)*cfg["validation_days"] <= 1800,
          "실험이 너무 큽니다. 평가 구간을 늘리거나 학습 횟수를 줄이세요.")
    design = dict(version=VERSION, data_version=walk.VERSION, engine=feedback.VERSION, diagnostic=diag.VERSION,
                learner=learning.VERSION, stats=stats.VERSION, seeds=list(SEEDS), strategies=list(STRATEGIES),
                initial=INITIAL, schedule=schedule, max_trials=MAX_TRIALS, dataset="synthetic",
                execution="independent_accounts", primary="paired trade_q minus rule, daily median bp",
                calibration="nearest validation exposure to risk_q", promoted=False)
    if market is not None:
        from app.argos_history import check_market, engine, regular
        check_market(market)
        tape = engine(market)
        check(len(market["dates"])==cfg["days"] and cfg["seed"]==DEFAULT["seed"],
              "공통 거래일 수와 자료 설정을 확인하세요.")
        if tape is regular:
            # Limit peak in-memory frames and exported proposal evidence. The
            # full CSV stays on disk outside the selected research period.
            symbols = len(market["symbols"])
            slots = 1 + 375//market["interval_minutes"]
            peak = max(s["validation"][1]-s["train"][0] for s in splits)
            test = sum(s["test"][1]-s["test"][0] for s in splits)
            largest = max(peak, cfg["holdout_days"], cfg["test_days"])*symbols
            check(largest*slots <= 60000 and largest*390 <= 300000
                  and test*symbols*slots <= 50000 and workload*symbols*slots <= 2_000_000,
                  "정규장 실험이 너무 큽니다. 종목·기간·학습 횟수를 줄이거나 판단 간격을 늘리세요.")
        design.update(dataset="history",market=market,data_version=tape.VERSION,
                      execution=tape.EXECUTION,assumptions=list(tape.ASSUMPTIONS))
    return design


def _dates(days):
    return [days[0][0]["at"][:10], days[-1][0]["at"][:10]]


def _fit(book, split, cfg, progress):
    from app import argos_diagnostics46 as diag, argos_walk as walk
    if not isinstance(book,walk.Sealed):
        from app import argos_history_tape as walk
        from app import argos_regular_tape as regular
        if isinstance(book,regular.Sealed):
            walk = regular
    train, valid = book.read(split["train"]), book.read(split["validation"])
    walk.verify_sessions(train,book.fingerprint(split["train"]))
    walk.verify_sessions(valid,book.fingerprint(split["validation"]))
    check(_dates(train)[1] < _dates(valid)[0])
    settings = {key:cfg[key] for key in EXECUTION}
    training = {k:cfg[k] for k in EXECUTION[1:4]}
    if train[0][0].get("execution") == "minute_volume_proxy":
        from app.argos_liquidity import training_step
        training["settle"] = training_step(train,cfg)
    versions = {}
    for i,seed in enumerate(SEEDS):
        progress(i, f"시드 {seed} 학습과 검증 구간 비중 선택")
        bundle = learning.train(train, seed, epochs=cfg["epochs"], **training)
        before = _digest(bundle)
        calibration = diag.calibrate(valid, seed, bundle, **settings)
        check(before == _digest(bundle))
        versions[str(seed)] = dict(model_id=before, bundle=bundle, calibration=calibration)
    return dict(split=split, train_dates=_dates(train), validation_dates=_dates(valid),
                train_id=walk.fingerprint(train), validation_id=walk.fingerprint(valid), versions=versions)


def _evaluate(frozen, days, cfg, progress):
    from app import argos_diagnostics46 as diag, argos_walk as walk, argos_feedback as feedback
    check(frozen["validation_dates"][-1] < _dates(days)[0])
    if days[0][0].get("execution")=="minute_open_proxy":
        from app import argos_history_tape as walk
    elif days[0][0].get("execution")=="minute_volume_proxy":
        from app import argos_regular_tape as walk
    walk.verify_sessions(days)
    execution = {key:cfg[key] for key in EXECUTION}
    accounts, comparisons = [], []
    for i,seed in enumerate(SEEDS):
        progress(i, f"시드 {seed} 독립 계좌 재추론")
        item = frozen["versions"][str(seed)]
        bundle = item["bundle"]
        check(item["model_id"] == _digest(bundle))
        scale = item["calibration"]["scale_bps"]
        proposals, by_strategy = [], {}
        for name in STRATEGIES:
            extra = {}
            if name == "rule":
                extra.update(proposal_sink=proposals.append, proposal_scale_bps=scale)
            if name == "scaled":
                extra["scale_bps"] = scale
            detailed = seed == SEEDS[0] and name in ("trade_q","rule")
            row = feedback.evaluate(days, name, seed, bundle, **execution, **extra, trace=detailed)
            check(row["reconciled"] and row["strategy"] == name and row["seed"] == seed
                  and [d["day"] for d in row["days"]] == [d[0]["at"][:10] for d in days]
                  and sum(d["profit"] for d in row["days"]) == row["profit"])
            if detailed:
                # Preserve consecutive transitions for inspection, plus the digest of every step.
                trace = row["trace"]
                start = next((n for n,step in enumerate(trace) if step["fills"]),0)
                row["trace"] = trace[max(0,start-1):start+3]
                row["trace_length"] = len(trace)
            if name == "trade_q":
                row["explanation"] = diag.explain(row["diagnostics"],row["fills"])
            by_strategy[name] = row
            accounts.append(row)
        check(item["model_id"] == _digest(bundle))
        by_strategy["rule"]["proposals"] = proposals
        by_strategy["scaled"]["validation_days"] = item["calibration"]["validation_days"]
        contrast = diag.compare(by_strategy["rule"],by_strategy["scaled"],by_strategy["risk_q"],
                                tolerance_bps=cfg["tolerance_bps"])
        comparisons.append(dict(contrast, seed=seed, scale_bps=scale))
    return dict(**frozen, test_dates=_dates(days), test_id=walk.fingerprint(days),
                accounts=accounts, comparisons=comparisons)


def account_rows(parts):
    """Each test window starts from the same capital. Link only daily net returns."""
    result = []
    for seed in SEEDS:
        for strategy in STRATEGIES:
            group = [next(a for a in p["accounts"] if a["seed"] == seed and a["strategy"] == strategy)
                     for p in parts]
            quantities = {}
            if group[0]["execution"] == "minute_volume_proxy":
                quantities = {k:sum(a["diagnostics"][k] for a in group)
                              for k in ("requested_qty","filled_qty","unfilled_qty","partial_orders")}
                check(quantities["requested_qty"] == quantities["filled_qty"] + quantities["unfilled_qty"])
            days = [d for a in group for d in a["days"]]
            dates = [d["day"] for d in days]
            check(dates == sorted(set(dates)))
            level = high = 1.
            drawdown = 0.
            for day in days:
                level *= 1 + day["return_pct"]/100
                high = max(high, level)
                drawdown = max(drawdown, 100*(1-level/high))
            result.append(dict(period="test", strategy=strategy, seed=seed, days=days, **quantities,
                               fills=sum(a["fills"] for a in group), return_pct=100*(level-1),
                               avg_invested_pct=sum(a["avg_invested_pct"]*len(a["days"]) for a in group)/len(days),
                               costs=sum(a[k] for a in group for k in ("fee","tax","slippage","impact")),
                               max_drawdown_pct=drawdown, turnover_krw=sum(a["turnover_krw"] for a in group),
                               reconciled=True, liquidation_failures=sum(a["liquidation_failures"] for a in group)))
    return result


def _combine(parts, cfg):
    result = account_rows(parts)
    totals = stats.analyze(dict(summary=dict(reconciled=True,external_requests=0,
                           **{k:cfg[k] for k in ("policy","latency_ms","impact_bps")}), rows=result),cfg)
    return [{k:v for k,v in r.items() if k != "days"} for r in result], totals


def _report(parts, cfg):
    rows, metrics = _combine(parts,cfg)
    visible = []
    for i,p in enumerate(parts):
        q = [row for row in p["accounts"] if row["strategy"] == "trade_q"]
        visible.append(dict(number=i+1, train=p["train_dates"], validation=p["validation_dates"],
                            test=p["test_dates"], test_id=p["test_id"],
                            models=[dict(seed=s, model_id=p["versions"][str(s)]["model_id"]) for s in SEEDS],
                            trade=[dict(seed=a["seed"], fills=a["fills"], reason=a["explanation"],
                                        return_pct=a["return_pct"]) for a in q],
                            risk=[{k:r[k] for k in ("seed","scale_bps","matched","exposure_gap_bps","comparable",
                                                    "proposal_count","reason","outcomes","quantities",
                                                    "forgone_profit_krw")} for r in p["comparisons"]]))
    paired = [risk["comparable"] for fold in visible for risk in fold["risk"]]
    samples = {a["strategy"]:a["trace"] for a in parts[0]["accounts"] if a["trace"]}
    trace = samples["trade_q"]
    if not any(step["fills"] for step in trace) and any(step["fills"] for step in samples["rule"]):
        trace = samples["rule"]
    return dict(rows=rows, folds=visible, days=metrics["days"], matched=sum(paired),
                exposure_matches=sum(r["matched"] for f in visible for r in f["risk"]),
                comparisons=len(paired), trace=trace,
                metrics={k:metrics[k] for k in ("median_edge_bps","zero_trade_seeds","reason","ci95_bps","p_holm")},
                decision="합성 연구 전용", external_requests=0, promoted=False), metrics


def experiment(payload, emit):
    """The walk phase never requests the final observations. The final phase never fits."""
    from app import argos_walk as walk, argos_diagnostics46 as diag
    record = payload["registration"]
    cfg = record["config"]
    market = record["plan"].get("market")
    check(_digest(record["plan"]) == _digest(plan(cfg,market)))
    schedule = record["plan"]["schedule"]
    final = payload["phase"] == "final"
    check(final or payload["phase"] == "walk")
    emit(1,"분할과 자료 버전 대조")
    if market:
        from app.argos_history import book_for
        book = book_for(schedule,market,payload["rows"],final)
    else:
        book = walk.Sealed(schedule,cfg["seed"])
    parts, reference = [], None
    if final:
        selection = payload["selection"]
        selection_id = _digest(selection)
        check(selection_id == payload["selection_id"] and selection["registration"] == _digest(record))
        frozen = selection["frozen"]
        check(frozen["split"] == schedule["final"])
        book.replay_prefix()
        for key in ("train","validation"):
            check(frozen[key+"_id"] == book.fingerprint(frozen["split"][key]))
        days = book.open_final(selection_id)
        parts.append(_evaluate(frozen,days,cfg,lambda i,m:emit(10+i*25, "최종 평가 · "+m)))
    else:
        if not market:
            emit(4,"기존 합성 6일 · 무거래 원인과 비용 효과 분리")
            reference = diag.diagnose()
        n = len(schedule["folds"])
        for j,split in enumerate(schedule["folds"]):
            def progress(i,m):
                emit(14+int(78*(j+i/6)/(n+1)), f"순차 검증 {j+1}/{n} · {m}")
            fitted = _fit(book,split,cfg,progress)
            parts.append(_evaluate(fitted,book.read(split["test"]),cfg,lambda i,m:progress(i+3,m)))
        frozen = _fit(book,schedule["final"],cfg,lambda i,m:emit(90+i*2,"최종 정책 고정 · "+m))
        selection = dict(registration=_digest(record), frozen=frozen)
        selection_id = _digest(selection)
    emit(96,"비용 후 일별 수익률과 거래일 통계 대조")
    report,metrics = _report(parts,cfg)
    report.update(run_id=payload["run_id"],phase=payload["phase"],selection_id=selection_id)
    if market:
        report.update(decision="보관 분봉 연구 전용",dataset=market["source"],data_id=market["id"],
                      assumptions=record["plan"]["assumptions"])
    if reference:
        report["reference"] = _reference_table(reference)
    return dict(version=VERSION, registration=record, report=report, reference=reference, selection=selection,
                evidence=parts, statistics=metrics, order_enabled=False)


def _reference_table(reference):
    """Find a common, eligible state where the learned action actually differs by seed."""
    tables = [{s["key"]:s for s in r["states"] if s["candidate"] and "enter" in s["allowed"]
               and s["q_micro_bps"]} for r in reference["rows"]]
    common = set.intersection(*(set(t) for t in tables))
    key = next((k for k in sorted(common) if len({t[k]["action"] for t in tables})>1),None)
    return [dict(seed=r["seed"],fills=r["fills"],reason=r["reason"],retrained=r["retrained"],
                 diagnostics=r["diagnostics"], example=t.get(key)) for t,r in zip(tables,reference["rows"])]
