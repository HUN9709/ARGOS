"""Disposable research profiles only. No broker keys, model download or order path."""
from contextlib import closing
from copy import deepcopy
from hashlib import sha256
import os
from pathlib import Path
import sqlite3
from threading import Event
import time
import unittest
from unittest.mock import patch

import test_history_http as harness
from app import argos_backup as backup
from app.argos_forward import DEFAULT
from app.argos_rl import Conflict
from app.argos_rl_data import DEFAULTS, RequestError, checked, comparison, prepare, _interval
from app.argos_rl_runtime import Runtime, Halt, idle_usage, _env
from argos_app import LocalApp


def wait(predicate):
    for _ in range(400):
        if predicate():
            return
        time.sleep(.01)
    raise AssertionError("timed out")


class RLTests(unittest.TestCase):
    close = harness.HistoryHTTP.close
    tearDown = harness.HistoryHTTP.tearDown
    request = harness.HistoryHTTP.request
    job = harness.HistoryHTTP.job

    def setUp(self):
        harness.HistoryHTTP.setUp(self)
        self.d = self.app.rl
        self.enterContext(patch.object(Runtime,"probe",return_value=dict(ready=True,cuda=False,small=False,
                              base=False,cores=8,ram_gb=12,vram_gb=0,gpu="",reason="")))
        self.worker = self.enterContext(patch.object(Runtime,"run",side_effect=self.done))

    def done(self,payload,folder,progress,stop):
        artifacts = []
        for name in ("ppo","recurrent"):
            path = folder/(name+".policy.json")
            raw = b'{"policy": 1}'
            path.write_bytes(raw)
            artifacts.append(dict(artifact=path.name,strategy=name,sha256=sha256(raw).hexdigest()))
        progress(100,"done",idle_usage())
        return dict(training=artifacts,order_enabled=False)

    def send(self,action="submit",target=None,**changes):
        args = dict(config=dict(DEFAULTS,**changes)) if target is None else dict(id=target)
        self.d.command(dict(action=action,revision=self.d.state()["revision"],**args))
        return self.d.state()["jobs"][0]["id"]

    def status(self):
        return self.d.state()["jobs"][0]["status"]

    def test_http_authorization_and_malformed(self):
        for route in ("/rl","/rl/export?id="+"b"*32):
            self.request(route,expected=403,**{"X-Argos-Session":""})
            self.request(route,expected=403,Host="example.invalid")
        self.request("/rl",{},403,Origin="https://example.invalid")
        self.request("/rl",{},403,**{"Content-Type":"text/plain"})
        self.request("/rl",b'{"action":"pause","action":"cancel"}',400)
        self.request("/rl/export?id=../escape",expected=400)
        self.request("/rl",dict(action="submit",revision=0,config=dict(DEFAULTS,executable="evil")),400)
        self.request("/rl",dict(action="submit",revision=0,config=dict(DEFAULTS,device="cuda")),400)
        self.request("/rl",dict(action="order",revision=0,id="a"*32),400)
        self.request("/rl",dict(action="submit",revision=1,config=DEFAULTS),409)
        self.worker.assert_not_called()
        self.assertFalse(self.d.store.path.exists())

    def test_http_roundtrip_restart_backup_and_weights(self):
        before = deepcopy(self.app.app.account)
        data = self.request("/rl",dict(action="submit",revision=0,config=DEFAULTS),202)
        uid = data["jobs"][0]["id"]
        wait(lambda:self.status()=="completed")
        route = "/rl/export?id="+uid
        payload = self.request(route)
        self.assertEqual(set(payload["policies"]),{"ppo","recurrent"})
        self.assertEqual(before,self.app.app.account)
        scope = self.app.scope
        self.close()
        saved = backup.create(scope)
        backup.verify(scope,saved["id"])
        self.app = LocalApp(0,self.path)
        self.assertEqual(payload,self.request(route))
        with closing(sqlite3.connect(self.app.rl.store.path)) as db,db:
            db.execute("UPDATE rl_weights SET weights=x'00'")
        self.request(route,expected=503)
        self.close()
        with self.assertRaises((sqlite3.DatabaseError,backup.BackupError)):
            backup.create(scope)
        backup.verify(scope,saved["id"])

    def test_named_binding_and_input_corruption(self):
        self.close()
        self.app = LocalApp(0,self.path,owner="tester",account="other")
        self.d = self.app.rl
        uid = self.send()
        wait(lambda:self.status()=="completed")
        scope = self.app.scope
        self.close()
        backup.verify(scope,backup.create(scope)["id"])
        with closing(sqlite3.connect(self.d.store.path)) as db,db:
            db.execute("UPDATE rl_inputs SET compressed=x'00'")
        with self.assertRaises(sqlite3.DatabaseError):
            self.d.export(uid)

    def test_queue_pause_cancel_stale_and_restart(self):
        self.app.feed.active = "busy"
        uid = self.send()
        self.assertEqual(self.status(),"queued")
        self.assertTrue(self.d.state()["blocked"])
        with self.assertRaises(Conflict):
            self.d.command(dict(action="pause",revision=0,id=uid))
        self.send("pause",uid)
        self.assertEqual(self.status(),"paused")
        self.send("resume",uid)
        self.close()
        self.app = LocalApp(0,self.path)
        self.d = self.app.rl
        self.assertEqual(self.status(),"paused")
        self.send("cancel",uid)
        self.assertEqual(self.status(),"cancelled")
        self.worker.assert_not_called()
        with self.assertRaises(RequestError):
            self.send("resume",uid)

    def test_priority_and_fifo_without_parallel_training(self):
        calls = []
        started = Event()
        def slow(payload,folder,progress,stop):
            calls.append(payload["config"]["seed"])
            if len(calls)==1:
                started.set()
                wait(stop)
                raise Halt("paused")
            return self.done(payload,folder,progress,stop)
        self.worker.side_effect = slow
        self.send(idle_only=False)
        self.assertTrue(started.wait(3))
        self.send(seed=51)
        with patch.object(self.app.app.modes,"can_trade",return_value=True):
            wait(lambda:self.d.running is None)
            self.assertTrue(all(j["status"]=="queued" for j in self.d.state()["jobs"]))
            self.assertEqual(calls,[46])
        self.d.wake.set()
        wait(lambda:self.status()=="completed")
        self.assertEqual(calls,[46,46,51])

    def test_failure_retry_does_not_replace_previous_policy(self):
        old = self.send()
        wait(lambda:self.status()=="completed")
        saved = self.d.export(old)
        self.worker.side_effect = OSError("private-disk-path")
        uid = self.send()
        wait(lambda:self.status()=="failed")
        self.assertNotIn("private-disk-path",str(self.d.state()))
        self.worker.side_effect = self.done
        self.send("retry",uid)
        wait(lambda:self.status()=="completed")
        self.assertEqual(saved,self.d.export(old))

    def test_pressure_and_unavailable_hardware(self):
        for opts in (dict(threads=12),dict(ram_gb=51),dict(kronos="base"),dict(device="cuda")):
            with self.assertRaises(RequestError):
                self.send(**opts)
        self.worker.side_effect = Halt("ram")
        uid = self.send()
        wait(lambda:self.status()=="paused")
        self.assertIn("RAM",self.d.state()["jobs"][0]["message"])
        self.send("cancel",uid)
        with self.assertRaises(RequestError):
            self.d.export(uid)

    def test_same_profile_second_writer_cannot_replace_active_job(self):
        from app.argos_rl_store import Journal
        self.app.feed.active = "busy"
        uid = self.send()
        with closing(Journal(self.app.scope,self.app.app.account["account_id"])) as competing:
            with self.assertRaises(OSError):
                competing.save(competing.load())
        self.assertEqual(self.d.state()["jobs"][0]["id"],uid)
        self.send("cancel",uid)

    def test_unexpected_restart_never_trains_without_user_action(self):
        self.app.feed.active = "busy"
        uid = self.send()
        path = self.d.store.path
        snapshot = path.read_bytes()
        self.close()
        path.write_bytes(snapshot)
        self.app = LocalApp(0,self.path)
        self.d = self.app.rl
        self.assertEqual(self.status(),"paused")
        self.worker.assert_not_called()
        self.send("resume",uid)
        wait(lambda:self.status()=="completed")
        self.assertEqual(self.d.export(uid)["job"]["attempts"],1)

    def test_completed_history_walk_excludes_final(self):
        summary = self.job("demo")["last"]["summary"]
        quality = harness.HistoryHTTP.prepare(self,summary)["quality"]
        f = self.app.forward
        row = f.command(dict(action="register",revision=f.state()["revision"],label="자료",
                             config=dict(DEFAULT,epochs=1),dataset_token=quality["token"]))["registration"]
        self.assertEqual(self.d.state()["datasets"],[])
        f.command(dict(action="walk",revision=f.state()["revision"],registration_id=row["id"]))
        f.thread.join(100)
        self.assertFalse(f.state()["error"],f.state()["error"])
        option, = self.d.state()["datasets"]
        cfg = dict(DEFAULTS,dataset=option["id"],source="history",symbol=option["symbols"][0])
        data = prepare(cfg,f)
        cutoff = row["plan"]["schedule"]["final"]["test"][0]
        self.assertEqual([d["date"] for d in data["days"]],row["plan"]["market"]["dates"][:cutoff])
        self.assertEqual(f.state()["next_action"],"final")
        with patch.object(f.history_source,"selected_rows",return_value=f.history_source.selected_rows(row,True)):
            with self.assertRaises(RequestError):
                prepare(cfg,f)
        with self.assertRaises(RequestError):
            prepare(dict(cfg,symbol="000000"),f)
        self.assertEqual(f.state()["next_action"],"final")


class ResearchInput(unittest.TestCase):
    def test_worker_does_not_receive_provider_config(self):
        fields = {"PYTHONPATH":"untrusted","OPENAI_API_KEY":"not-a-key","KIWOOM_APPKEY":"not-a-key",
                  "APCA_API_SECRET_KEY":"not-a-key","HF_TOKEN":"not-a-key","OMP_NUM_THREADS":"77"}
        with patch.dict(os.environ,fields):
            env = _env(3)
        self.assertEqual(env["OMP_NUM_THREADS"],"3")
        self.assertEqual(env["HF_HUB_OFFLINE"],"1")
        self.assertFalse((set(fields)-{"OMP_NUM_THREADS"}) & env.keys())

    def test_cadence_seed_input_and_integrity(self):
        original = prepare(DEFAULTS,None)
        self.assertEqual(original["data_id"],prepare(dict(DEFAULTS,seed=47),None)["data_id"])
        for width in (1,5,15):
            rows = prepare(dict(DEFAULTS,interval=width),None)
            self.assertEqual((rows["train_days"],len(rows["days"])),(8,12))
            self.assertEqual(len(rows["days"][0]["bars"]),375//width)
        for changes in (dict(epochs=True),dict(interval=2),dict(seed=-1),dict(symbol="005930"),
                        dict(width=32.),dict(width=64),dict(model="ppo",device="cuda"),dict(kronos="large"),dict(threads=0)):
            with self.assertRaises(RequestError):
                checked(dict(DEFAULTS,**changes))

    def test_pairing_no_fake_confidence_and_comparison_identity(self):
        self.assertEqual(_interval([0]*4),(None,None))
        self.assertEqual(_interval([.125]*6),(.125,.125))
        data = prepare(DEFAULTS,None)
        def run(**opts):
            payload = dict(data,config=dict(DEFAULTS,**opts))
            report = dict(order_enabled=False,rows=[dict(strategy=name,return_pct=0,max_drawdown_pct=0,
                turnover_pct=0,fills=0,costs=0,profit=0,days=[
                    dict(day=d["date"],return_pct=0,max_drawdown_pct=0,profit=0,turnover=0,costs=0,fills=0)
                    for d in data["days"][8:]])
                for name in ("cash","hold","rule","ppo","recurrent")])
            return comparison(payload,report)
        baseline = run()
        self.assertIsNone(baseline["rows"][-1]["ci_low"])
        corrupt = deepcopy(baseline)
        corrupt["rows"][0]["days"][0]["costs"] = 1
        with self.assertRaises(RequestError):
            comparison(data,corrupt)
        self.assertEqual(baseline["fingerprint"],run(kronos="base")["fingerprint"])
        self.assertEqual(baseline["fingerprint"],run(width=256)["fingerprint"])
        self.assertNotEqual(baseline["fingerprint"],run(cost_bps=40)["fingerprint"])
        self.assertNotEqual(baseline["fingerprint"],run(seed=47)["fingerprint"])
