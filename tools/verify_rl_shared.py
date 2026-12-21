"""Offline, opt-in 4.6-M joint inference smoke test using 20 synthetic KR streams."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import random
from statistics import median
import sys
from tempfile import TemporaryDirectory
from time import perf_counter


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
os.environ.setdefault("CUBLAS_WORKSPACE_CONFIG",":4096:8")

from app.argos_rl_data import DEFAULTS, prepare
from importlib import import_module


def synth(index):
    """Different synthetic prices and volumes, one common observation clock."""
    rng = random.Random(10_000+index)
    price = 10_000*(index+1)
    start = datetime.fromisoformat("2026-12-18T09:00:00+09:00")
    bars = []
    for i in range(1,65):
        close = round(price*(1+rng.uniform(-.005,.005)))
        bars.append(dict(ts=(start+timedelta(minutes=5*i)).isoformat(),open=price,
                         high=max(price,close)+10,low=min(price,close)-10,close=close,
                         volume=rng.randint(5000,500000)))
        price = close
    return bars


def check(model_root, variant, device, width=32):
    import torch
    trainer = import_module("modules.argos-ai.rl_train")
    market = import_module("modules.argos-ai.rl_market")
    kronos = import_module("modules.argos-ai.rl_kronos")
    gpu = device=="cuda"
    if gpu and not torch.cuda.is_available():
        raise RuntimeError("CUDA 장치가 없습니다.")
    if gpu:
        torch.cuda.reset_peak_memory_stats()
    begin = perf_counter()
    torch.set_num_threads(2)
    panel = prepare(dict(DEFAULTS,kronos=variant,device=device,threads=2,width=width),None)
    predictor = kronos.SharedPredictor(model_root,variant,device=device)
    # Training uses the same frozen predictor. Only the subsequent independent
    # 20-symbol session counts toward timed inference.
    sources, groups = kronos._window_data(panel["days"],5)
    forecasts,_,_ = kronos._evaluate(sources,groups,predictor.engine,lambda *_:None)
    with TemporaryDirectory(prefix="argos-rl-joint-") as tmp:
        trained = trainer.run(panel,tmp,lambda *_:None,forecasts=forecasts)
        assert all(m["parameters"] == (width*(width+15)+3 + (8*width*(width+1) if m["strategy"]=="recurrent" else 0))
                   for m in trained["training"])
        policies = {m["strategy"]:trainer.load_policy(Path(tmp)/m["artifact"],m["device"],m["sha256"])
                    for m in trained["training"]}
    ppo, recurrent = policies["ppo"], policies["recurrent"]
    symbols = [f"99{i:04d}" for i in range(20)]
    bars = {s:synth(i) for i,s in enumerate(symbols)}
    states = {}
    ledger = {name:{s:i%2 for i,s in enumerate(symbols)} for name in policies}
    times, checks = [], []
    if gpu:
        torch.cuda.synchronize()
        torch.cuda.reset_peak_memory_stats()
    start = perf_counter()
    with ThreadPoolExecutor(max_workers=2) as pool:
        # A real stream may arrive in a different order at each step.
        for step, count in enumerate(range(12,65)):
            t = perf_counter()
            order = symbols[step%20:]+symbols[:step%20]
            watch = {s:bars[s][:count] for s in order}
            published = predictor.predict_batch(watch)
            assert len(published)==20 and all(n is not None for n in published.values())
            features = [market.observation(watch[s],published[s]) for s in order]
            old = tuple(torch.cat([states[s][k] for s in order],dim=1) for k in range(2)) if states else None
            exposure = {name:[held[s] for s in order] for name,held in ledger.items()}
            # The policies consume exactly the same immutable forecast batch.
            left = pool.submit(ppo.predict,features,exposure["ppo"])
            right = pool.submit(recurrent.predict,features,exposure["recurrent"],old)
            plain,none = left.result()
            actions,memory = right.result()
            assert none is None and len(actions)==len(plain)==20
            for i,s in enumerate(order):
                # Synthetic requested targets only. No account or broker adapter.
                ledger["ppo"][s],ledger["recurrent"][s] = plain[i],actions[i]
                states[s] = tuple(x[:,i:i+1].clone() for x in memory)
            if gpu:
                torch.cuda.synchronize()
            if step:
                times.append((perf_counter()-t)*1000)
            checks.append((order,features,exposure,plain,actions))
    elapsed = perf_counter()-start
    peak = dict(allocated_mib=round(torch.cuda.max_memory_allocated()/2**20,2),
                reserved_mib=round(torch.cuda.max_memory_reserved()/2**20,2)) if gpu else None

    # Isolated single-symbol rollouts must reproduce all 53 batched decisions
    # per policy and final memory, despite the changing order.
    for s in symbols:
        isolated = None
        for order,features,exposure,plain,actions in checks:
            i = order.index(s)
            assert ppo.predict([features[i]],[exposure["ppo"][i]])[0]==[plain[i]]
            actual,isolated = recurrent.predict([features[i]],[exposure["recurrent"][i]],isolated)
            assert actual==[actions[i]]
        for separate,shared in zip(isolated,states[s]):
            torch.testing.assert_close(separate,shared,atol=1e-5,rtol=1e-4)
    return dict(variant=variant,width=width,device=device,streams=20,rounds=len(checks),bars=[12,64],
                shared_forecasts=len(checks)*20,matched_actions=len(checks)*40,
                all_memories_matched=True,elapsed_seconds=round(elapsed,4),
                median_ms=round(median(times),3),p95_ms=round(sorted(times)[int(len(times)*.95)],3),
                vram=peak,setup_seconds=round(start-begin,4),order_enabled=False)


if __name__=="__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--models",type=Path,default=ROOT/"local"/"rl-models")
    parser.add_argument("--variant",choices=("base","small"),default="small")
    parser.add_argument("--device",choices=("cuda","cpu"),default="cuda")
    parser.add_argument("--width",type=int,choices=(32,128,256),default=32)
    args = parser.parse_args()
    print(json.dumps(check(args.models,args.variant,args.device,args.width),ensure_ascii=False))
