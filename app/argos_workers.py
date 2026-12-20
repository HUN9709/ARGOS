"""Disposable compute processes. The launcher owns storage, credentials and account locks."""
from contextlib import closing, suppress
import json
import multiprocessing
import os
import threading

_jobs = {}
_lock = threading.Lock()


def cancel_computation(thread):
    with _lock:
        job = _jobs.get(thread)
        if job:
            job.stop()


def compute(kind, payload, progress=None):
    job = Job(kind)
    thread = threading.current_thread()
    with _lock:
        _jobs[thread] = job
    try:
        return job.run(payload, progress)
    finally:
        with _lock:
            _jobs.pop(thread, None)


class WorkerStopped(RuntimeError):
    pass


def _pack(payload):
    return json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()


def _compute(kind, payload, emit):
    if kind == "lab":
        from app.argos_experiment import experiment
        return experiment(progress=emit, **payload)
    if kind == "forward":
        from app.argos_forward import experiment
        return experiment(payload, emit)
    if kind == "study46":
        from app.argos_study46 import experiment
        return experiment(payload, emit)
    if kind == "studio":
        from app.argos_studio import train
        return train(payload, emit)
    if kind == "shadow":
        from app.argos_shadow import diagnose
        return diagnose(**payload)
    if kind == "decision":
        from datetime import datetime, timezone, timedelta
        from app.argos_modules import load
        strategy = load("investment.observation")
        report = payload["report"]
        if payload["time_live"]:
            # Run the full allocation for new cutoffs before stamping completion. Using
            # the previous prefix's timestamps here would skip work on the new rows.
            strategy.evaluate({k: v for k, v in report.items() if k != "completed_at"}, payload["account"])
            completed = report.setdefault("completed_at", {})
            stamp = datetime.now(timezone(timedelta(hours=9))).isoformat(timespec="milliseconds")
            for row in report["decisions"]:
                completed.setdefault(row["occurred"], stamp)
        evaluation = strategy.evaluate(report, payload["account"])
        return dict(evaluation=evaluation, assessment=strategy.assess(report),
                    completed=report.get("completed_at"))
    if kind in ("rehearsal", "kiwoom_fixture"):
        from app.argos_modules import load
        module = "trading.kiwoom_orders" if kind == "kiwoom_fixture" else "trading.rehearsal"
        return load(module).simulate(payload["evaluation"], payload["scenario"], used=set(payload["used"]))
    if kind == "training_data":
        from app.argos_scope import AppScope
        from app.argos_training_data import dataset
        from pathlib import Path
        scope = AppScope(**dict(payload["scope"], db=Path(payload["scope"]["db"])))
        return dataset(scope, payload["ledger_id"], payload["run_id"])
    raise ValueError("Unknown worker")


def _child(channel, kind, blob):
    # Only allow known offline entry points. Never pass a session, ledger, key or HTTP server.
    with closing(channel):
        for key in tuple(os.environ):
            if any(s in key.upper() for s in ("API_KEY", "APPKEY", "SECRET", "TOKEN", "PASSWORD", "KIWOOM")):
                del os.environ[key]
        def emit(count, message):
            channel.send_bytes(_pack(["progress", count, message]))
        try:
            result = _compute(kind, json.loads(blob), emit)
            channel.send_bytes(_pack(["done", result]))
        except Exception:
            # Provider errors, traces and any in-flight inputs stay off the control channel.
            with suppress(OSError):
                channel.send_bytes(b'["failed"]')


class Job:
    """A bounded child lifetime also covers a hung or partially written reply."""
    def __init__(self, kind, seconds=120):
        self.kind, self.seconds = kind, seconds
        self.process = None
        self.cancelled = threading.Event()
        self.expired = threading.Event()

    def stop(self):
        self.cancelled.set()
        child = self.process
        try:
            if child is not None and child.is_alive():
                child.terminate()
        except (ValueError, OSError):
            pass  # Already reaped by the waiting thread.

    def _expire(self):
        self.expired.set()
        self.stop()

    def run(self, payload, progress=None):
        if self.cancelled.is_set():
            raise WorkerStopped()
        blob = _pack(payload)
        ctx = multiprocessing.get_context("spawn")
        reader, writer = ctx.Pipe(duplex=False)
        proc = ctx.Process(target=_child, args=(writer, self.kind, blob),
                           daemon=True, name="ARGOS-" + self.kind)
        watchdog = threading.Timer(self.seconds, self._expire)
        watchdog.daemon = True
        try:
            proc.start()
            self.process = proc
            if self.cancelled.is_set():
                self.stop()
                raise WorkerStopped()
            writer.close()
            watchdog.start()
            while not self.cancelled.is_set():
                if not reader.poll(.10):
                    if not proc.is_alive() and not reader.poll():
                        break
                    continue
                message = json.loads(reader.recv_bytes(128 * 1024 * 1024))
                if self.cancelled.is_set():
                    break
                if message[0] == "done":
                    return message[1]
                if message[0] != "progress":
                    raise WorkerStopped()
                if progress:
                    progress(*message[1:])
            raise WorkerStopped()
        except (EOFError, OSError, ValueError):
            raise WorkerStopped() from None
        finally:
            watchdog.cancel()
            if watchdog.ident is not None:
                watchdog.join()
            reader.close()
            writer.close()
            self.process = None
            if proc.pid is not None:
                proc.join(.35)
                if proc.is_alive():
                    proc.terminate()
                    proc.join(1)
            proc.close()
