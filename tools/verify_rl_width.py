"""Offline width sweep of the 4.6-M policies. Run verify_rl_matrix.py first."""
import json
from pathlib import Path
from shutil import copyfile
from statistics import median
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.argos_rl_data import DEFAULTS, prepare
from app.argos_rl_runtime import Runtime, _env

WIDTHS = (32, 128, 256)
SEEDS = (46, 47, 48)
CONFIG = dict(DEFAULTS, source="demo", interval=5, model="both", device="cuda", kronos="off")
OUTPUT = ROOT / "build" / "rl_width.json"


def check(ok, message):
    if not ok:
        raise AssertionError(message)


def train(trainer, width, seed, baseline):
    payload = prepare(dict(CONFIG, seed=seed, width=width), None)
    check(payload["data_id"] == baseline["data_id"] and payload["train_days"] == 8
          and len(payload["days"]) == 12, "Unexpected data split")
    rows = []
    with TemporaryDirectory(prefix="argos-width-") as temp:
        full, replay = Path(temp) / "full", Path(temp) / "replay"
        replay.mkdir()

        def snapshot(*_):
            # Retain each policy's first atomic checkpoint for an independent restart.
            for name in trainer.POLICIES:
                src = full / (name + ".json")
                if src.exists() and not (replay / src.name).exists():
                    copyfile(src, replay / src.name)

        run = trainer.run(payload, full, snapshot)
        resumed = trainer.run(payload, replay, lambda *_: None)
        check(run["rows"] == resumed["rows"] and run["order_enabled"] is False, "Resume ledger mismatch")
        for info, restored in zip(run["training"], resumed["training"], strict=True):
            name = info["strategy"]
            prior = next(r for r in baseline["rows"] if r["strategy"] == name)
            fit = next(t for t in baseline["training"] if t["strategy"] == name)
            row = next(r for r in run["rows"] if r["strategy"] == name)
            check(info["resumed_epochs"] == 0 and restored["resumed_epochs"] == 1
                  and info["sha256"] == restored["sha256"], "Resume policy mismatch")
            check(info["steps"] == fit["steps"] and info["device"] == fit["device"]
                  and info["width"] == width, "Training configuration mismatch")
            check([r["day"] for r in row["days"]] == [d["day"] for d in prior["days"]], "Evaluation dates changed")
            if width == 32:
                check(all(prior[k] == v for k, v in row.items()), "Default ledger differs from matrix")
                check(info["parameters"] == fit["parameters"] and abs(info["loss"] - fit["loss"]) < 1e-7,
                      "Default training differs from matrix")
            rows.append(dict(row, **{k: info[k] for k in ("parameters", "loss", "device", "steps", "sha256")},
                             width=width, seed=seed, fit_s=info["seconds"], resumed_epochs=restored["resumed_epochs"],
                             checkpoint_bytes=(full / (name + ".json")).stat().st_size,
                             policy_bytes=(full / info["artifact"]).stat().st_size,
                             delta_vs_default_pp=round(row["return_pct"] - prior["return_pct"], 8)))
    return rows


def worker():
    sys.path.insert(0, str(ROOT / "modules" / "argos-ai"))
    import rl_ppo as ppo
    import rl_train as trainer

    matrix = json.loads(OUTPUT.with_name("rl_matrix.json").read_bytes())
    check(ppo.WIDTH == 32 and all(CONFIG[k] == v for k, v in matrix["config"].items()), "Defaults changed")
    baseline = {r["seed"]: r for r in matrix["runs"] if r["mode"] == "off"}
    torch = ppo.torch
    torch.set_num_threads(CONFIG["threads"])
    torch.set_num_interop_threads(1)
    torch.backends.cudnn.deterministic = True
    torch.backends.cudnn.benchmark = False
    torch.backends.cudnn.allow_tf32 = False
    capacity = torch.cuda.get_device_properties(0).total_memory
    torch.cuda.set_per_process_memory_fraction(min(1., CONFIG["vram_gb"]*2**30/capacity), 0)
    rows, groups = [], []
    metrics = ("return_pct", "max_drawdown_pct", "profit", "costs", "fills", "loss", "fit_s")
    for width in WIDTHS:
        for seed in SEEDS:
            rows.extend(train(trainer, width, seed, baseline[seed]))
        for name in trainer.POLICIES:
            group = [r for r in rows if r["width"] == width and r["strategy"] == name]
            medians = {k: median(r[k] for r in group) for k in metrics}
            summary = dict(width=width, strategy=name, parameters=group[0]["parameters"],
                           no_fills=sum(r["fills"] == 0 for r in group),
                           losses=sum(r["profit"] < 0 for r in group), median=medians,
                           seed_returns_pct=[r["return_pct"] for r in group])
            groups.append(summary)
            print(json.dumps(summary), flush=True)
    result = dict(config={k: v for k, v in CONFIG.items() if k != "seed"}, seeds=SEEDS, widths=WIDTHS,
                  train_dates=matrix["train_dates"], eval_dates=matrix["eval_dates"],
                  data_id=baseline[46]["data_id"], default_matrix_matches=2 * len(SEEDS),
                  gpu=torch.cuda.get_device_name(), torch=str(torch.__version__),
                  notes=["Temporary policies reloaded and matched after resuming both models from epoch one.",
                         "Daily mean net percent and worst intraday drawdown percent on four shared demo dates.",
                         "Loss is the final PPO training objective. Profit and costs are four-day KRW totals.",
                         "fit_s includes checkpoint writes and one snapshot. First run includes warmup."],
                  summary=groups, rows=rows)
    Path("result.json").write_text(json.dumps(result, allow_nan=False), encoding="utf-8")


def main():
    started = perf_counter()
    runtime = Runtime()
    runtime.check(CONFIG)
    with TemporaryDirectory(prefix="argos-width-run-") as folder:
        subprocess.run([str(runtime.python), "-I", "-B", str(Path(__file__).resolve()), "--worker"],
                       env=_env(CONFIG["threads"]), cwd=folder, stdin=subprocess.DEVNULL, check=True)
        report = json.loads((Path(folder) / "result.json").read_bytes())
    report["wall_seconds"] = round(perf_counter() - started, 2)
    OUTPUT.write_text(json.dumps(report, allow_nan=False, indent=2), encoding="utf-8")
    print(f"Passed {len(report['rows'])} trials in {report['wall_seconds']}s. Report {OUTPUT.name}")


if __name__ == "__main__":
    if sys.argv[1:] == ["--worker"]:
        worker()
    else:
        main()
