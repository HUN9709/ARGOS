"""4.6.6 offline paired-date inference for a single frozen ledger.

The unit is an observed trading session, never a seed or an overlapping window.
There is no broker, deployment action, calendar service or model selection here.
"""
from datetime import date
from math import isfinite
from random import Random
from statistics import median


VERSION = "argos.stats46.v1"
SEEDS = (7, 19, 43)
COMPARISONS = ("trade_q", "risk_q")
BLOCKS = (2, 3)
# A minimum of four full blocks keeps a single longest block at <= 25% of
# the observations. It does not establish power or independence.
MIN_BLOCKS = 4
DRAWS = 2000
RNG_SEED = 4606


def _check(ok):
    if not ok:
        raise ValueError("사전 등록값과 모든 시드의 동일 날짜·체결 수·원장 대조 결과를 확인하세요.")


def _count(n):
    return type(n) is int and 0 <= n < 2**53


def _paired_accounts(ledger, config):
    summary = ledger["summary"]
    _check(summary["reconciled"] is True and summary["external_requests"] == 0)
    for key in ("policy", "latency_ms", "impact_bps"):
        if key in config:
            _check(config[key] == summary[key])
    accounts, dates = {}, None
    for row in ledger["rows"]:
        strategy, seed = row["strategy"], row["seed"]
        if row["period"] != "test" or strategy not in ("rule", *COMPARISONS):
            continue
        _check(seed in SEEDS and type(seed) is int and (strategy, seed) not in accounts
               and row["reconciled"] is True and _count(row["fills"])
               and _count(row["liquidation_failures"]))
        days = row["days"]
        keys = [d["day"] for d in days]
        _check(all(isinstance(k, str) and date.fromisoformat(k).isoformat() == k for k in keys)
               and keys == sorted(set(keys)) and (dates is None or dates == keys))
        dates = keys
        _check(all(type(d["return_pct"]) in (int, float) and isfinite(d["return_pct"])
                   and _count(d["fills"]) for d in days))
        _check(sum(d["fills"] for d in days) == row["fills"]
               and row["liquidation_failures"] <= len(days))
        accounts[strategy, seed] = row
    _check(len(accounts) == len(SEEDS)*(1+len(COMPARISONS)))
    return dates, accounts


def _contrast(dates, accounts, strategy, config, required):
    daily = []
    for i, day in enumerate(dates):
        # Difference within seed first. Subtracting two marginal medians is not equivalent.
        edges = [round(100*(accounts[strategy,s]["days"][i]["return_pct"]
                            - accounts["rule",s]["days"][i]["return_pct"]), 10) for s in SEEDS]
        _check(all(isfinite(x) for x in edges))
        daily.append(dict(day=day, seed_edges_bps=edges, edge_bps=median(edges)))
    values = [d["edge_bps"] for d in daily]
    reasons = []
    if len(dates) < required:
        reasons.append(f"평가 {len(dates)}일, 필요 {required}일 "
                       f"(등록 {config['min_days']}일, {max(BLOCKS)}일 블록 {MIN_BLOCKS}개 이상)")
    for key, name in ((strategy, "매매 Q" if strategy == "trade_q" else "위험 Q"), ("rule", "고정 규칙")):
        short = [f"{s}({accounts[key,s]['fills']}건)" for s in SEEDS
                 if accounts[key,s]["fills"] < config["min_trades"]]
        if short:
            reasons.append(f"{name} 시드별 최소 {config['min_trades']}건 미충족 {', '.join(short)}")
        if any(accounts[key,s]["liquidation_failures"] for s in SEEDS):
            reasons.append(f"{name} 청산 미완료")
    return dict(strategy=strategy, baseline="rule", daily=daily,
                median_edge_bps=median(values) if values else None,
                zero_trade_seeds=[s for s in SEEDS if not accounts[strategy,s]["fills"]],
                status="insufficient", reason=" · ".join(reasons), blocks=[],
                ci95_bps=None, p_one_sided=None, p_holm=None)


def _bootstrap(comparisons, n, threshold):
    """Sample overlapping, non-wrapping blocks with replacement, shared by both contrasts."""
    active = [r for r in comparisons if not r["reason"]]
    if not active:
        return
    series = [[d["edge_bps"] for d in r["daily"]] for r in active]
    for length in BLOCKS:
        rng = Random(RNG_SEED+length)
        draws = [[] for _ in active]
        for _ in range(DRAWS):
            indices = []
            while len(indices) < n:
                start = rng.randrange(n-length+1)
                indices.extend(range(start, start+length))
            del indices[n:]
            for values, sample in zip(series, draws):
                sample.append(median(values[i] for i in indices))
        for row, sample in zip(active, draws):
            sample.sort()
            # Percentile interval, nearest ranks at 2.5% and 97.5%.
            interval = [sample[DRAWS//40-1], sample[39*DRAWS//40-1]]
            # Null at the minimum gain. Count centered fluctuations >= the observed excess.
            estimate = row["median_edge_bps"]
            hits = sum(x-estimate >= estimate-threshold for x in sample)
            row["blocks"].append(dict(length=length, ci95_bps=interval,
                                      p_one_sided=(hits+1)/(DRAWS+1)))
    for row in active:
        # Require support at both lengths. Do not select the more favorable block length.
        row["ci95_bps"] = [min(b["ci95_bps"][0] for b in row["blocks"]),
                           max(b["ci95_bps"][1] for b in row["blocks"])]
        row["p_one_sided"] = max(b["p_one_sided"] for b in row["blocks"])


def _holm(probabilities):
    """Holm step-down adjusted p-values, retaining unavailable tests in the family."""
    adjusted = [None]*len(probabilities)
    ranked = sorted((p,i) for i,p in enumerate(probabilities) if p is not None)
    previous = 0
    for rank, (p, index) in enumerate(ranked):
        previous = max(previous, min(1.0, (len(probabilities)-rank)*p))
        adjusted[index] = previous
    return adjusted


def analyze(ledger, config):
    """Describe paired outcomes even when there is insufficient evidence for inference."""
    _check(all(_count(config[k]) and config[k] >= minimum
               for k,minimum in (("min_days",1), ("min_trades",1), ("min_edge_bps",0))))
    dates, accounts = _paired_accounts(ledger, config)
    required = max(config["min_days"], max(BLOCKS)*MIN_BLOCKS)
    threshold = config["min_edge_bps"]
    comparisons = [_contrast(dates, accounts, key, config, required) for key in COMPARISONS]
    _bootstrap(comparisons, len(dates), threshold)
    adjusted = _holm([r["p_one_sided"] for r in comparisons])
    for row, p in zip(comparisons, adjusted):
        if p is None:
            row["reason"] = "판정 보류 · " + row["reason"]
            continue
        row["p_holm"] = p
        lower, upper = row["ci95_bps"]
        if lower > threshold and p <= .05:
            row.update(status="supported", reason="두 블록 길이에서 개선폭 기준과 Holm 보정 기준 충족 · 연구 전용")
        elif upper < threshold:
            row.update(status="below_threshold", reason="두 블록 길이에서 95% 구간 상한이 최소 개선폭 미만")
        else:
            row.update(status="inconclusive", reason="판정 보류 · 신뢰구간 또는 Holm 보정 결과가 개선을 뒷받침하지 않음")
    primary = comparisons[0]
    method = dict(version=VERSION, unit="observed_session", statistic="median_of_daily_seed_medians",
                  seeds=list(SEEDS), family=list(COMPARISONS), adjustment="Holm", alternative="greater",
                  min_edge_bps=threshold, min_trades=config["min_trades"], registered_days=config["min_days"],
                  min_blocks=MIN_BLOCKS, required_days=required, lengths=list(BLOCKS),
                  bootstrap="moving_block_percentile", confidence=.95, rng_seed=RNG_SEED, draws=DRAWS,
                  block_seeds=[RNG_SEED+k for k in BLOCKS], interval="outer_envelope",
                  p_value="max_centered_upper_tail", exchange_calendar_verified=False)
    return dict(days=len(dates), method=method, comparisons=comparisons, promoted=False,
                external_requests=0, **{k:primary[k] for k in ("median_edge_bps", "zero_trade_seeds",
                    "reason", "status", "ci95_bps", "p_one_sided", "p_holm")})
