"""Synthetic-only 2x2 selection/trading diagnostic on independent offline ledgers.

A, C reuse Studio's rule/Q decisions. B, D generate their own decisions from the
same frozen models, changing only the candidate list. Each set of intents is
then replayed under the chosen ledger policy. The new ledger does not feed back
into Studio inference. No control gains live candidate or subscription rights.
"""
from collections import defaultdict
from random import Random
from statistics import fmean

from app import argos_cohort46 as sampling
from app import argos_ledger46 as ledger
from app import argos_studio as studio


VERSION = "argos.contrast46.v1"
_PERIODS = ("validation", "test")
_CELLS = (("A", "soi", "rule"), ("B", "control", "rule"),
          ("C", "soi", "trade_q"), ("D", "control", "trade_q"))
_MISMATCH = "원본 시세·모델·판단 또는 표본 기록이 일치하지 않습니다."
_NO_SAMPLE = "같은 수의 후보와 사전 추출된 대조 표본이 필요합니다."
_NO_RECEIPT = "후보 또는 대조 표본의 구독·수신 증거가 부족합니다."


class _Unavailable(ValueError):
    """A comparison lacks required evidence. Never substitute another day or seed."""


def _require(ok, message=_MISMATCH):
    if not ok:
        raise _Unavailable(message)


def _verify(groups, baseline, cohort):
    report = baseline["report"]
    summary = cohort["summary"]
    _require(report["source"] == summary["source"] == "synthetic",
             "동일한 합성 시세와 가상 모집단에서만 결합 효과를 계산합니다.")
    _require(summary["comparable"] is True, summary["reason"] or _NO_SAMPLE)
    studio._check(baseline)
    config = report["config"]
    settings = {key: config[key] for key in studio._OPTIONS}
    seeds = set(map(str, studio.SEEDS))
    expected = {f"{p}-{s}-{k}" for p in _PERIODS for s in seeds for k in studio._POLICIES}
    _require(report["initial"] == studio.INITIAL and set(baseline["models"]) == seeds
             and set(baseline["logs"]) == expected
             and report["input_id"] == studio._digest([studio.VERSION, "synthetic", groups])
             and report["model_id"] == studio._digest([studio.VERSION, "synthetic", groups["train"],
                                                       settings, baseline["models"]]))
    # Verify completeness, membership, timing and receipt flags against the original
    # draw. A partial export, a replacement control or a changed seed cannot pass.
    rebuilt = sampling.analyze(groups, summary["seed"], summary["capacity"], source="synthetic")
    _require(studio._digest(cohort) == studio._digest(rebuilt))


def _match(frame, rows, seed):
    """Thin the *already stratified* sample uniformly, without using future outcomes."""
    candidates = frame["candidates"]
    by_code = {r["symbol"]: r for r in rows}
    ranked = sorted((r for r in rows if r["selection"] == "candidate"), key=lambda r: r["rank"])
    _require(len(rows) == len(by_code) and by_code.keys() == frame["views"].keys()
             and candidates == [r["symbol"] for r in ranked])
    pool = sorted(r["symbol"] for r in rows if r["role"] == "control")
    count = len(candidates)
    _require(count <= len(pool) and not set(candidates).intersection(pool), _NO_SAMPLE)
    rng = Random(studio._digest([VERSION, seed, frame["at"]]))
    controls = sorted(rng.sample(pool, count))
    # Check after selection. A missing observation cannot trigger a replacement draw.
    for code in candidates + controls:
        row = by_code[code]
        _require(row["eligible"] and row["allocated"] and row["requested"] and row["approved"]
                 and row["received"] and not row["missing_reason"] and not row["input_reason"],
                 _NO_RECEIPT)
    return dict(at=frame["at"], candidates=list(candidates), pool=pool, controls=controls,
                probabilities={code: by_code[code]["probability"] * count/len(pool) for code in pool})


def _panels(groups, cohort):
    index = defaultdict(list)
    for row in cohort["rows"]:
        index[row["period"], row["at"]].append(row)
    panels, pairs = {}, []
    for period in _PERIODS:
        panels[period] = []
        count = 0
        for day in groups[period]:
            controls = []
            for frame in day[:-1]:
                pair = _match(frame, index[period, frame["at"]], cohort["summary"]["seed"])
                count += len(pair["controls"])
                pairs.append(dict(period=period, **pair))
                controls.append(dict(frame, candidates=pair["controls"]))
                # Positions may survive a candidate change. Full synthetic tape
                # coverage is required for those exits and end-of-session sales too.
                _require("quotes" not in frame and not frame.get("corporate_actions"),
                         "이 합성 비교는 원체결 틱과 기업행사가 없는 세션에 한정합니다.")
                evidence = studio.learning._frame(frame)
                _require(evidence and {code for _, code, _, _ in evidence[3]} == frame["views"].keys()
                         and all(not t.get("halted") and not t.get("duplicate")
                                 and t.get("version", 1) == 1 for t in frame["ticks"]),
                         "보유 종목까지 확인할 합성 시세가 누락됐습니다.")
            # Last close is a valuation point only. No new candidate is selected here.
            panels[period].append([*controls, dict(day[-1], candidates=[])])
        _require(count, _NO_SAMPLE)
    return panels, pairs


def _check_intents(days, events):
    frames = [f for day in days for f in day[:-1]]
    _require(len(events) == len(frames))
    for frame, event in zip(frames, events):
        choices = event["choices"]
        selected = set(frame["candidates"])
        _require(frame["at"] == event["at"] and len(choices) == len(frame["views"])
                 and {choice["symbol"] for choice in choices} == frame["views"].keys())
        for choice in choices:
            _require(choice["candidate"] is (choice["symbol"] in selected)
                     and (not choice["approved_bps"] or choice["candidate"]))
            _require(not choice["error"] and choice["intent"] != "missing",
                     "네 조합 중 추론 실패 또는 판단 누락이 있습니다.")


def _accounts(groups, baseline, panels, policy, latency_ms, impact_bps):
    report = baseline["report"]
    costs = {key: report["config"][key] for key in studio._COSTS}
    fields = ("profit", "return_pct", "fills", "avg_invested_pct", "turnover_krw", "max_drawdown_pct",
              "fee", "tax", "slippage", "impact", "gap_krw", "liquidation_failures", "rejected")
    for period in _PERIODS:
        for seed in studio.SEEDS:
            for cell, selector, strategy in _CELLS:
                if selector == "soi":
                    days = groups[period]
                    events = baseline["logs"][f"{period}-{seed}-{strategy}"]
                else:
                    days = panels[period]
                    _, events = studio._evaluate(days, period, strategy, seed,
                                                 baseline["models"][str(seed)], costs)
                _check_intents(days, events)
                account = ledger.simulate(days, events, policy, initial=report["initial"],
                                          latency_ms=latency_ms, impact_bps=impact_bps, **costs)
                _require(account["reconciled"], "네 계좌 중 원장 대조에 실패한 계좌가 있습니다.")
                daily = [{key: day[key] for key in ("day", "profit", "return_pct", "fills",
                                                     "gap_krw", "liquidation_failed")}
                         for day in account["days"]]
                yield dict(period=period, seed=seed, cell=cell, selector=selector, strategy=strategy,
                           days=daily, intents_id=studio._digest([e["choices"] for e in events]),
                           return_bps=10_000 * account["profit"] / report["initial"],
                           **{key: account[key] for key in fields})


def _effects(values):
    a, b, c, d = (values[k] for k in "ABCD")
    return dict(selection_bps=b-a, trade_bps=c-a, control_trade_bps=d-b,
                interaction_bps=(d-b)-(c-a))


def _paired(rows):
    """Pair by day and seed first. Keep daily and cumulative returns separate."""
    daily, totals = [], []
    for period in _PERIODS:
        for seed in studio.SEEDS:
            accounts = {r["cell"]: r for r in rows if r["period"] == period and r["seed"] == seed}
            dates = [d["day"] for d in accounts["A"]["days"]]
            _require(dates and all([d["day"] for d in r["days"]] == dates for r in accounts.values()))
            for i, date in enumerate(dates):
                values = {k: 100 * r["days"][i]["return_pct"] for k, r in accounts.items()}
                daily.append(dict(period=period, seed=seed, day=date, **_effects(values)))
            totals.append(dict(period=period, seed=seed, **_effects(
                {key: r["return_bps"] for key, r in accounts.items()})))
    return daily, totals


def analyze(groups, baseline, cohort, policy, *, latency_ms=0, impact_bps=0):
    """Mean test-period D−B−C+A in bp across all seeds, or None with a reason.

    Both selectors use the same number of symbols per decision. Sector counts
    can differ. Zero-candidate frames still allow exits from existing holdings. Gaps,
    unlike observed no-trade intervals, preclude a complete paired estimate.
    """
    if (policy not in ("carry", "liquidate") or type(latency_ms) is not int
            or not 0 <= latency_ms <= 86_400_000 or type(impact_bps) is not int
            or not 0 <= impact_bps <= 2000):
        raise ValueError("합성 실험의 이월·청산 정책, 지연과 시장충격을 확인하세요.")
    result = dict(version=VERSION, policy=policy, latency_ms=latency_ms, impact_bps=impact_bps,
                  mode="synthetic_frozen_intents", counterfactual=True, order_enabled=False,
                  external_requests=0, rows=[], pairs=[], daily=[], totals=[],
                  interaction_bps=None, reason="")
    try:
        _verify(groups, baseline, cohort)
        panels, result["pairs"] = _panels(groups, cohort)
        result["rows"] = list(_accounts(groups, baseline, panels, policy, latency_ms, impact_bps))
        _require(not any(r["liquidation_failures"] for r in result["rows"]),
                 "당일 청산에 실패한 계좌가 있어 결합 효과를 보류합니다.")
        result["daily"], result["totals"] = _paired(result["rows"])
        final = [r for r in result["totals"] if r["period"] == "test"]
        result["interaction_bps"] = fmean(r["interaction_bps"] for r in final)
    except _Unavailable as exc:
        result["reason"] = str(exc)
    except (KeyError, TypeError, ValueError, IndexError):
        result["reason"] = _MISMATCH
    return result
