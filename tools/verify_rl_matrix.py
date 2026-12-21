"""4.6-M offline sensitivity check. One fixed demo panel, three seeds, three feature modes."""
from hashlib import sha256
import json
from pathlib import Path
from statistics import median
import sys
from tempfile import TemporaryDirectory
from time import monotonic

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.argos_rl_data import DEFAULTS, prepare
from app.argos_rl_runtime import Runtime

SEEDS = (46, 47, 48)
MODES = ("off", "small", "base")
POLICIES = ("ppo", "recurrent")
METRICS = ("return_pct", "max_drawdown_pct", "costs", "fills", "profit", "turnover_pct")
OUTPUT = ROOT / "build" / "rl_matrix.json"


def check(condition, message):
    if not condition:
        raise AssertionError(message)


def trial(runtime, cfg, panel):
    payload = prepare(cfg, None)
    check(payload["data_id"] == panel["data_id"] and payload["days"] == panel["days"]
          and payload["train_days"] == panel["train_days"], "Market panel mismatch")
    n = payload["train_days"]
    test = [day["date"] for day in payload["days"][n:]]
    steps = sum(len(day["bars"]) - 1 for day in payload["days"][:n]) * cfg["epochs"]
    runtime.check(cfg)
    with TemporaryDirectory(prefix="argos-matrix-") as folder:
        run = runtime.run(payload, Path(folder), lambda *_: None, lambda: False)
        check(run["order_enabled"] is False and run["origin"] == "demo", "Offline demo only")
        check([t["strategy"] for t in run["training"]] == list(POLICIES), "Missing policy")
        for t in run["training"]:
            name = t["strategy"]
            check(t["device"] == ("cpu" if name == "ppo" else "cuda"), "Unexpected device")
            check(t["steps"] == steps and t["resumed_epochs"] == 0, "Wrong training split or stale checkpoint")
            raw = (Path(folder) / (name + ".policy.json")).read_bytes()
            body = json.loads(raw)["body"]
            check(sha256(raw).hexdigest() == t["sha256"] and body["signature"] == run["signature"]
                  and body.get("width",32) == cfg["width"] and body["kronos"] == cfg["kronos"]
                  and body["strategy"] == name, "Mismatched artifact")
    meta = run["kronos"]
    if cfg["kronos"] == "off":
        check(meta is None, "Forecast supplied in off mode")
    else:
        check(meta["model"] == "Kronos-" + cfg["kronos"] and meta["device"] == "cuda"
              and meta["forecasts"] > 0, "Wrong Kronos input")
    for row in run["rows"]:
        check([d["day"] for d in row["days"]] == test, "Held-out dates differ")
        check(all(sum(d[k] for d in row["days"]) == row[k] for k in ("profit", "fills", "costs"))
              and row["max_drawdown_pct"] == min(d["max_drawdown_pct"] for d in row["days"]),
              "Ledger totals differ")
    return dict(run, seed=cfg["seed"], mode=cfg["kronos"], data_id=payload["data_id"])


def select(run, strategy):
    return next(r for r in run["rows"] if r["strategy"] == strategy)


def summarize(runs):
    check(len({r["signature"] for r in runs}) == len(runs), "Reused training signature")
    for seed in SEEDS:
        check(len({r["fingerprint"] for r in runs if r["seed"] == seed}) == 1,
              "Within-seed comparison conditions differ")
    check(len({r["fingerprint"] for r in runs}) == len(SEEDS), "Mixed cross-seed comparisons")
    baseline = {name: select(runs[0], name) for name in ("cash", "hold", "rule")}
    check(all(select(r, name) == row for name, row in baseline.items() for r in runs),
          "Baseline depends on policy inputs")
    summary = {}
    off = {r["seed"]: r for r in runs if r["mode"] == "off"}
    for mode in MODES:
        group = [r for r in runs if r["mode"] == mode]
        if mode != "off":
            check(len({r["kronos"]["forecast_id"] for r in group}) == 1, "Forecast changed with policy seed")
        block = {k: max(r[k] for r in group) for k in ("peak_ram_gb", "peak_vram_gb", "elapsed_s")}
        for name in POLICIES:
            rows = [select(r, name) for r in group]
            med = {k: median(row[k] for row in rows) for k in METRICS}
            delta = {str(r["seed"]): round(select(r, name)["return_pct"]
                        - select(off[r["seed"]], name)["return_pct"], 8) for r in group}
            block[name] = dict(median=med, no_fill_runs=sum(row["fills"] == 0 for row in rows),
                               delta_vs_off_pp=delta)
        summary[mode] = block
    for key in ("model_id", "forecast_id"):
        check(len({r["kronos"][key] for r in runs if r["kronos"]}) == 2, "Kronos variants not separated")
    return baseline, summary


def main():
    started = monotonic()
    runtime = Runtime()
    cfg = dict(DEFAULTS, source="demo", interval=5, model="both", device="cuda")
    panel = prepare(cfg, None)
    dates = [d["date"] for d in panel["days"]]
    n = panel["train_days"]
    check(dates == sorted(set(dates)) and n == 8 and len(dates) == 12, "Unexpected train/test split")
    runs = []
    for seed in SEEDS:
        for mode in MODES:
            run = trial(runtime, dict(cfg, seed=seed, kronos=mode), panel)
            runs.append(run)
            print(seed, mode, "daily_net_pct / worst_intraday_pct / costs_krw / fills",
                  *(f'{name} ' + ' / '.join(str(round(select(run, name)[k], 6)) for k in METRICS[:4])
                    for name in POLICIES), flush=True)
    baseline, summary = summarize(runs)
    report = dict(config={k: v for k, v in cfg.items() if k not in ("seed", "kronos")},
                  seeds=SEEDS, modes=MODES, train_dates=dates[:n], eval_dates=dates[n:],
                  notes=["Compare feature modes within seed. Repeated seeds use the same four demo days.",
                         "Returns are daily mean net percent, drawdown the worst intraday percent.",
                         "Peak worker RSS and Torch reserved memory in GiB. Timings are indicative."],
                  baseline=baseline, summary=summary, runs=runs, wall_seconds=round(monotonic()-started, 2))
    OUTPUT.parent.mkdir(exist_ok=True)
    OUTPUT.write_text(json.dumps(report, ensure_ascii=False, allow_nan=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, indent=2))
    print(f"Passed {len(runs)} offline runs in {report['wall_seconds']}s. Report {OUTPUT.name}")


if __name__ == "__main__":
    main()
