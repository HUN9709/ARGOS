"""Phase 4.6 M/O. Reuse only the already exposed part of a historical walk."""
from collections import defaultdict
from datetime import datetime, timedelta
from hashlib import sha256
import json
from math import isfinite
import random
import re

from app.argos_regular_tape import demo_rows
from app.argos_timing import KST

VERSION = "argos.rl.v1"
DEFAULTS = dict(source="demo",dataset="",symbol="980001",interval=5,seed=46,epochs=4,model="both",width=32,
                kronos="off",device="cpu",threads=4,ram_gb=8,vram_gb=8,cost_bps=20,slip_bps=2,
                capital=10_000_000,idle_only=True)
LIMITS = dict(seed=(1,999999),epochs=(1,100),threads=(1,16),ram_gb=(2,64),vram_gb=(1,24),
              cost_bps=(0,500),slip_bps=(0,200),capital=(100_000,1_000_000_000))


class RequestError(ValueError):
    """Only fixed messages from this class may be returned to the browser."""


def require(ok, msg="연구 조건과 입력 자료를 확인하세요."):
    if not ok:
        raise RequestError(msg)


def pack(o):
    return json.dumps(o,ensure_ascii=False,allow_nan=False,separators=(",",":"),sort_keys=True).encode()


def digest(o):
    return sha256(pack(o)).hexdigest()


def checked(cfg):
    require(type(cfg) is dict and cfg.keys()==DEFAULTS.keys())
    for key,(lo,hi) in LIMITS.items():
        require(type(cfg[key]) is int and lo<=cfg[key]<=hi)
    require(type(cfg["idle_only"]) is bool and type(cfg["interval"]) is int and cfg["interval"] in (1,5,15)
            and type(cfg["width"]) is int and cfg["width"] in (32,128,256)
            and cfg["model"] in ("both","ppo","recurrent") and cfg["kronos"] in ("off","small","base")
            and cfg["device"] in ("cpu","cuda") and type(cfg["dataset"]) is str and type(cfg["symbol"]) is str)
    require(not (cfg["model"]=="ppo" and cfg["kronos"]=="off" and cfg["device"]=="cuda"),
            "단독 PPO는 CPU를 선택하세요. CUDA는 LSTM 또는 Kronos에 사용합니다.")
    if cfg["source"]=="demo":
        require(cfg["dataset"]=="" and cfg["symbol"]==DEFAULTS["symbol"])
    else:
        require(cfg["source"]=="history" and re.fullmatch("[0-9a-f]{32}",cfg["dataset"])
                and re.fullmatch("[0-9]{6}",cfg["symbol"]))
    return cfg.copy()


def _walks(registry):
    # Caller holds registry.lock. Never inspect or claim any new holdout.
    registry._load()
    for entry in reversed(list(registry.history.values())):
        if entry["phase"]!="walk" or entry["status"]!="complete":
            continue
        record = registry.records[entry["registration_id"]]
        market = record["plan"].get("market")
        if market:
            cutoff = record["plan"]["schedule"]["final"]["test"][0]
            dates = market["dates"][:cutoff]
            if len(dates)>=4:
                yield entry["id"],record,market,dates


def datasets(registry):
    with registry.lock:
        return [dict(id=uid,source=m["source"],symbols=m["symbols"],start=dates[0],end=dates[-1])
                for uid,_,m,dates in _walks(registry)]


def _session(day, rows, minutes, regular):
    # Exclude the closing auction and trim to complete 15-minute windows so that
    # the same raw minutes are compared for all selectable cadences.
    ordered = sorted(rows,key=lambda r:r["time"])
    require(ordered and len(ordered)==len({r["time"] for r in ordered}))
    start = datetime.fromisoformat(day+"T"+ordered[0]["time"]).replace(tzinfo=KST)
    if regular:
        ordered = [r for r in ordered if r["time"]<"15:20"]
    length = len(ordered)//15*15
    require(length>=45,"연속된 1분봉이 하루 45개 이상 필요합니다.")
    for i,r in enumerate(ordered[:length]):
        require(r["time"]==(start+timedelta(minutes=i)).strftime("%H:%M") and r["interval"]=="1m",
                "분봉이 누락된 구간은 학습할 수 없습니다.")
    bars = []
    for i in range(0,length,minutes):
        block = ordered[i:i+minutes]
        bars.append(dict(ts=(start+timedelta(minutes=i+minutes)).isoformat(),
                         open=block[0]["open"],close=block[-1]["close"],
                         high=max(r["high"] for r in block),low=min(r["low"] for r in block),
                         volume=sum(r["volume"] for r in block)))
    return dict(date=day,bars=bars)


def prepare(cfg,registry):
    cfg = checked(cfg)
    groups = defaultdict(list)
    if cfg["source"]=="demo":
        rows = demo_rows(days=12,seed=46)
        source,regular = "demo",True
        dates = sorted({r["date"] for r in rows})
    else:
        with registry.lock:
            match = next((x for x in _walks(registry) if x[0]==cfg["dataset"]),None)
            require(match,"완료한 순차 평가의 자료를 선택하세요.")
            uid,record,market,dates = match
            require(cfg["symbol"] in market["symbols"])
            registry._fetch(uid)  # verify the checksummed evidence, never read a final run
            rows = registry.history_source.selected_rows(record,False)
            source,regular = market["source"],"calendar" in market
        visible = set(dates)
        require(all(r["date"] in visible for r in rows),"최종 평가 구간이 섞여 학습을 거부했습니다.")
    # The saved source digest and this job's input digest serve different purposes.
    for row in rows:
        if row["symbol"]==cfg["symbol"]:
            groups[row["date"]].append(row)
    require(sorted(groups)==dates and len(dates)>=4)
    days = [_session(day,groups[day],cfg["interval"],regular) for day in dates]
    require(sum(len(d["bars"]) for d in days)<=100_000,"학습은 10만 봉 이하로 구간을 선택하세요.")
    require(cfg["kronos"]=="off" or all(len(d["bars"])>=9 for d in days),
            "Kronos는 매일 완성 봉 9개 이상이 필요합니다. 더 짧은 간격을 선택하세요.")
    train = min(len(days)-2,len(days)*7//10)
    return dict(config=cfg,days=days,symbol=cfg["symbol"],train_days=train,origin=source,
                data_id=digest([VERSION,source,cfg["symbol"],days]))


def _interval(deltas):
    # Circular moving-block bootstrap on paired evaluation days, not individual fills.
    n = len(deltas)
    if n<5:
        return None,None
    length = max(2,round(n**(1/3)))
    generator = random.Random(460)
    means = []
    for _ in range(1000):
        sample = []
        while len(sample)<n:
            first = generator.randrange(n)
            sample.extend(deltas[(first+i)%n] for i in range(length))
        means.append(sum(sample[:n])/n)
    means.sort()
    return round(means[24],8),round(means[974],8)


def comparison(payload,report):
    cfg = payload["config"]
    test = [d["date"] for d in payload["days"][payload["train_days"]:]]
    choices = ["cash","hold","rule"] + (["ppo","recurrent"] if cfg["model"]=="both" else [cfg["model"]])
    require(report["order_enabled"] is False and sorted(r["strategy"] for r in report["rows"])==sorted(choices))
    hold = next(r for r in report["rows"] if r["strategy"]=="hold")
    for row in report["rows"]:
        require([d["day"] for d in row["days"]]==test and all(
            type(row[k]) in (float,int) and isfinite(row[k]) for k in ("return_pct","max_drawdown_pct",
                                                                        "turnover_pct","fills","costs")))
        require(row["costs"]>=0 and row["fills"]>=0 and row["max_drawdown_pct"]<=0)
        # Check the currency ledger independently of the worker's percentages.
        days = row["days"]
        capital = cfg["capital"]
        require(all(type(day[k]) is int and (k=="profit" or day[k]>=0)
                    for day in days for k in ("fills","costs","profit","turnover")))
        require(all(day["max_drawdown_pct"]<=0 and
                    abs(100*day["profit"]/capital-day["return_pct"])<1e-7 for day in days))
        require(all(row[k]==sum(d[k] for d in days) for k in ("costs","profit","fills")))
        require(row["max_drawdown_pct"]==min(d["max_drawdown_pct"] for d in days)
                and abs(row["turnover_pct"]-100*sum(d["turnover"] for d in days)/(capital*len(days)))<1e-7)
        values = [d["return_pct"] for d in days]
        require(all(isfinite(v) for v in values) and abs(sum(values)/len(values)-row["return_pct"])<1e-4)
        delta = [a-b["return_pct"] for a,b in zip(values,hold["days"],strict=True)]
        low,high = _interval(delta)
        row.update(excess_hold_pp=round(sum(delta)/len(test),8),ci_low=low,ci_high=high)
    warnings = list(report.get("warnings",[]))
    if payload["origin"]=="demo":
        warnings.append("합성 자료 실험입니다. 실제 시장에서의 수익성을 판단할 수 없습니다.")
    else:
        warnings.append("선택한 종목의 공개된 연구 기간만 사용했습니다. 생존 편향과 권리변동을 확인하세요.")
    if len(test)<5:
        warnings.append("검증 5일 미만으로 일별 보유 대비 차이의 신뢰구간은 계산하지 않습니다.")
    policy = {k:cfg[k] for k in ("seed","interval","capital","epochs","cost_bps","slip_bps","symbol","device")}
    report.update(fingerprint=digest([VERSION,payload["data_id"],payload["train_days"],test,policy]),
                  warnings=warnings,train_days=payload["train_days"],eval_days=len(test),
                  start=payload["days"][0]["date"],end=test[-1],eval_start=test[0],origin=payload["origin"])
    return report
