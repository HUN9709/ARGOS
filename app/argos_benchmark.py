"""Phase 4.6 L. Compare one completed run, never pool datasets, folds or holdouts across runs."""
from math import isfinite
from statistics import median

from app.argos_forward import account_rows, check, STRATEGIES, SEEDS
from app.argos_walk import session_start

_COSTS = ("fee_bps", "tax_bps", "slippage_bps", "impact_bps")


def validate(data, record, splits):
    """Check the evidence on load and before publication. No new fits or price access."""
    report, parts = data["report"], data["evidence"]
    design, cfg = record["plan"], record["config"]
    market = design.get("market")
    costs = {k: cfg[k] for k in _COSTS}
    for part, split, fold in zip(parts, splits, report["folds"], strict=True):
        lo, hi = split["test"]
        dates = (market["dates"][lo:hi] if market else
                 [session_start(i).date().isoformat() for i in range(lo, hi)])
        check(part["test_dates"] == fold["test"] == [dates[0], dates[-1]]
              and part["test_id"] == fold["test_id"])
        for account in part["accounts"]:
            check(account["initial"] == design["initial"] and account["costs"] == costs
                  and account["latency_ms"] == cfg["latency_ms"] and account["policy"] == cfg["policy"]
                  and account["external_requests"] == 0 and account["promoted"] is False
                  and [d["day"] for d in account["days"]] == dates)
            previous = design["initial"]
            for day in account["days"]:
                check(day["equity"] == previous + day["profit"] and previous > 0
                      and day["return_pct"] == 100 * day["profit"] / previous)
                previous = day["equity"]
            for field in ("fee", "tax", "slippage", "impact", "turnover_krw"):
                check(account[field] == sum(d[field] for d in account["days"]))
    expected = account_rows(parts)
    check(report["rows"] == [{k: v for k, v in r.items() if k != "days"} for r in expected])
    compare(report, record)


def _summary(rows, name, hold):
    returns = [row["return_pct"] for row in rows]
    return dict(strategy=name, seeds=len(rows), idle_seeds=sum(r["fills"] == 0 for r in rows),
                return_pct=median(returns), low_pct=min(returns), high_pct=max(returns),
                excess_hold_pp=median(r["return_pct"] - hold[r["seed"]] for r in rows),
                max_drawdown_pct=median(r["max_drawdown_pct"] for r in rows),
                costs=median(r["costs"] for r in rows), fills=median(r["fills"] for r in rows))


def compare(report, record):
    """Project an already verified report without mutating its archived evidence."""
    market = record["plan"].get("market")
    source = market["source"] if market else "synthetic"
    data_id = market["id"] if market else None
    check(report.get("data_id") == data_id and report.get("dataset", "synthetic") == source
          and report["phase"] in ("walk", "final") and report["promoted"] is False
          and report["external_requests"] == 0)
    schedule = record["plan"]["schedule"]
    splits = schedule["folds"] if report["phase"] == "walk" else [schedule["final"]]
    check(len(report["folds"]) == len(splits)
          and report["days"] == sum(s["test"][1]-s["test"][0] for s in splits))
    accounts = {}
    for row in report["rows"]:
        key = row["strategy"], row["seed"]
        check(row["period"] == "test" and row["reconciled"] is True
              and type(row["seed"]) is int and key not in accounts
              and all(type(row[k]) in (int, float) and isfinite(row[k])
                      for k in ("return_pct", "max_drawdown_pct"))
              and all(type(row[k]) is int and row[k] >= 0 for k in ("costs", "fills")))
        accounts[key] = row
    check(set(accounts) == {(name, s) for name in STRATEGIES for s in SEEDS})
    hold = {s: accounts["hold", s]["return_pct"] for s in SEEDS}
    # Interest-free cash has no model, orders or fees. Pair zero with every hold run
    # for its contrast, but don't count it as three independent observations.
    rows = [dict(strategy="cash", seeds=1, idle_seeds=1, return_pct=0, low_pct=0, high_pct=0,
                 excess_hold_pp=-median(hold.values()), max_drawdown_pct=0, costs=0, fills=0)]
    rows.extend(_summary([accounts[name, s] for s in SEEDS], name, hold) for name in STRATEGIES)
    warnings = []
    if source in ("synthetic", "demo"):
        warnings.append("합성 자료로 계산했습니다. 실제 투자 성과를 보여 주지 않습니다.")
    if market:
        warnings.append("전체 선택 기간에서 누락 또는 불완전한 공통 거래일 "
                        f'{market["skipped_days"]}일을 제외했습니다. 거래량 0인 봉은 {market["zero_minutes"]:,}개입니다.')
        if market["source"] == "csv":
            warnings.append("CSV의 출처와 권리변동 반영 여부는 별도 확인이 필요합니다.")
        warnings.append("선택한 종목만 평가했습니다. 당시 상장폐지·탈락 종목을 빠뜨리면 생존 편향이 생길 수 있습니다.")
    if any(r["liquidation_failures"] for r in report["rows"]):
        warnings.append("장 마감에 청산하지 못한 계좌가 있습니다. 평가액에 보유 주식이 포함됩니다.")
    return dict(source=source, data_id=data_id, days=report["days"],
                start=report["folds"][0]["test"][0], end=report["folds"][-1]["test"][1],
                symbols=market["symbols"] if market else [],
                skipped_days=market["skipped_days"] if market else None, warnings=warnings, rows=rows)
