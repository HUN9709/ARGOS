"""Rehearse an offline history walk, real CUDA training and a profile restore."""
import argparse
from contextlib import contextmanager
from copy import deepcopy
import json
from pathlib import Path
from statistics import median
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))

from argos_app import LocalApp
from app import argos_backup
from app.argos_keys import CredentialStore
from app.argos_rl_data import DEFAULTS
from app.argos_forward import DEFAULT


@contextmanager
def profile(db):
    with LocalApp(0,db,owner="study",account="offline") as server:
        try:
            yield server
        finally:
            server.server_close()
            for service in (server.feed,server.gateway,server.lab,server.diagnostics,server.comparisons,server.app):
                service.close()


def wait_for(desk,status):
    until = monotonic()+120
    while monotonic()<until:
        state = desk.state()
        job = state["jobs"][0]
        assert not state["error"] and job["status"]!="failed", (state["error"],job["message"])
        if job["status"]==status:
            return job
        sleep(.2)
    raise AssertionError("Timeout waiting for "+status)


def send(desk,action,**fields):
    state = desk.state()
    return desk.command(dict(action=action,revision=state["revision"],**fields))


def stage(history,action,**fields):
    send(history,action,**fields)
    history.thread.join(30)
    state = history.state()
    assert not state["busy"] and not state["error"]
    return state


def sweep(desk,cfg,first):
    trials = []
    for seed in (46,47,48):
        for width in (32,128,256):
            if seed==cfg["seed"] and width==cfg["width"]:
                job = first
            else:
                send(desk,"submit",config=dict(cfg,seed=seed,width=width))
                job = wait_for(desk,"completed")
            report = job["report"]
            assert all(row["width"]==width for row in report["training"])
            assert report["rows"][:3]==first["report"]["rows"][:3]
            assert job["data_id"]==first["data_id"]
            trials.append(dict(seed=seed,width=width,rows=report["rows"],fingerprint=report["fingerprint"]))
    assert len({t["fingerprint"] for t in trials})==3
    for seed in (46,47,48):
        assert len({t["fingerprint"] for t in trials if t["seed"]==seed})==1
    for width in (32,128,256):
        for name in ("ppo","recurrent"):
            rows = [r for t in trials if t["width"]==width for r in t["rows"] if r["strategy"]==name]
            print("PASS",width,name,"net daily / fills",[(r["return_pct"],r["fills"]) for r in rows],
                  "median",median(r["return_pct"] for r in rows))
    path = ROOT/"build"/"rl_history_sweep.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(dict(source="synthetic",train_days=44,eval_days=20,sealed=20,
                         data_id=first["data_id"],trials=trials),indent=2),encoding="utf-8")


def trial(db,full):
    with profile(db) as app:
        original = deepcopy(app.app.account)
        scope = app.scope
        f, h, desk = app.forward,app.history,app.rl
        demo = stage(h,"demo")["last"]["summary"]
        panel = stage(h,"prepare",dataset_id=demo["id"],symbols=demo["symbols"],start=demo["start"],end=demo["end"])
        item = send(f,"register",label="합성 예제",config=dict(DEFAULT,epochs=1),
                    dataset_token=panel["quality"]["token"])["registration"]
        send(f,"walk",registration_id=item["id"])
        f.thread.join(120)
        assert f.state()["next_action"]=="final" and not f.state()["error"]
        source, = desk.state()["datasets"]
        dates = item["plan"]["market"]["dates"]
        cfg = dict(DEFAULTS,source="history",dataset=source["id"],symbol=source["symbols"][0],
                   width=256,device="cuda",epochs=4)
        send(desk,"submit",config=cfg)
        job = wait_for(desk,"completed")
        data = desk.export(job["id"])
        report = job["report"]
        assert len(dates)==84 and len(data["payload"]["days"])==64
        assert [x["date"] for x in data["payload"]["days"]]==dates[:-20]
        assert (report["train_days"],report["eval_days"])==(44,20)
        assert all(t["parameters"]=={"ppo":69379,"recurrent":595715}[t["strategy"]] for t in report["training"])
        assert all(v["body"]["width"]==256 for v in data["policies"].values())
        assert f.state()["next_action"]=="final" and app.app.account==original
        assert not app.gateway.enabled and not data["order_enabled"] and not app.feed.thread
        print("PASS 84 dates, 44 training, 20 validation, 20 sealed, width 256 saved")
        for row in report["rows"]:
            assert row["ci_low"]<=row["ci_high"]
            print(row["strategy"],row["return_pct"],row["fills"],row["ci_low"],row["ci_high"])
        print("PASS all five paired block intervals and unchanged account")
        if full:
            sweep(desk,cfg,job)
            assert f.state()["next_action"]=="final" and app.app.account==original
    backup = argos_backup.create(scope)
    argos_backup.verify(scope,backup["id"])
    with profile(db) as reopened:
        assert reopened.rl.export(job["id"])==data and not reopened.rl.thread
        assert reopened.forward.state()["next_action"]=="final"
    print("PASS named profile backup verified and exact export after restart")


if __name__=="__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sweep",action="store_true",help="Compare three seeds and three widths on the same 20 days.")
    args = parser.parse_args()
    with TemporaryDirectory() as tmp, patch.object(CredentialStore,"read",side_effect=AssertionError) as key:
        trial(Path(tmp)/"demo.sqlite3",args.sweep)
        key.assert_not_called()
