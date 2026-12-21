"""Offline Kronos golden checks and shared-model throughput with synthetic bars only."""
from argparse import ArgumentParser
from pathlib import Path
from statistics import median
import sys
from time import perf_counter

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from app.argos_rl_data import DEFAULTS,prepare
from importlib import import_module
kronos = import_module("modules.argos-ai.rl_kronos")
ASSETS = ROOT/"local"/"rl-models"
# KronosPredictor at 67b630e67f6a18c9e9be918d9b4337c960db1e9a, CPU FP32, top_k=1.
CLOSES = {
    "small": {8:70085.6484375, 24:70257.46875, 64:70605.28125},
    "base": {8:70080.4921875, 24:70257.46875, 64:70595.890625},
}


def fixture(n,offset=0):
    from datetime import datetime,timedelta
    first = datetime.fromisoformat("2026-12-18T09:05:00+09:00")
    rows = []
    for i in range(n):
        price = 70000+10*i+offset
        rows.append(dict(ts=(first+timedelta(minutes=5*i)).isoformat(),open=price,high=price+30,
                         low=price-20,close=price+5,volume=7000+50*(i%7)+i*offset))
    return rows


def verify(variant,device):
    import torch
    if device=="cuda":
        torch.cuda.empty_cache()
        torch.cuda.reset_peak_memory_stats()
    model = kronos.SharedPredictor(ASSETS,variant,device=device)
    for n, expected in CLOSES[variant].items():
        bars = fixture(n)
        actual = model.predict_batch({"900000":bars})["900000"]
        assert abs((1+actual)*bars[-1]["close"] - expected)<0.01
    print("PASS reference",variant,device,"8/24/64 bars",flush=True)

    watch = {f"9{j:05d}":fixture(64,j*50) for j in range(20)}
    results = model.predict_batch(watch)
    assert set(results)==set(watch) and all(type(v) is float for v in results.values())
    delays = []
    for _ in range(10):
        start = perf_counter()
        replay = model.predict_batch(watch)
        delays.append(1000*(perf_counter()-start))
        assert replay == results
    print("PASS 20 symbols single batch x10",variant,"median ms",round(median(delays),3),
          "max ms",round(max(delays),3),flush=True)
    del model
    payload = prepare(dict(DEFAULTS,device=device,kronos=variant),None)
    forecasts, info = kronos.predict(payload,None,lambda *a:None,model_root=ASSETS,device=device)
    assert len(forecasts)==len(payload["days"])
    assert all(len(row)==len(day["bars"]) and row[:7]==[0.]*7
               for row,day in zip(forecasts,payload["days"]))
    assert info["forecasts"]==sum(len(row)-7 for row in forecasts)
    print("PASS rolling",variant,len(forecasts),"days",info["forecasts"],"forecasts",
          info["elapsed_ms"],"ms incl. load",info["forecast_id"],flush=True)
    if device=="cuda":
        print("CUDA peak tensor MiB",round(torch.cuda.max_memory_allocated()/2**20,2),
              "reserved MiB",round(torch.cuda.max_memory_reserved()/2**20,2),flush=True)


if __name__=="__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--model",choices=("small","base","both"),default="small")
    parser.add_argument("--device",choices=("cpu","cuda"),default="cpu")
    args = parser.parse_args()
    import torch
    torch.set_num_threads(4)
    print("Torch",torch.__version__,args.device,
          torch.cuda.get_device_name(0) if args.device=="cuda" else "",flush=True)
    for selected in ("small","base") if args.model=="both" else (args.model,):
        verify(selected,args.device)
