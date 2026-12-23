"""Existing ARGOS entry points share the CPU lease without importing the optional Lab."""
from hashlib import sha256
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from app.argos_experiment import experiment
from app.argos_research_lock import ResearchBusy, research_lease
from app.argos_rl import ResearchQueue
from app.argos_rl_data import DEFAULTS
from app.argos_rl_runtime import Halt, MESSAGES, Runtime, idle_usage
from app.argos_scope import open_scope


class ResearchLockTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        # Replace the module reference here only, leaving other tests' temp roots alone.
        temp = self.enterContext(patch("app.argos_research_lock.tempfile"))
        temp.gettempdir.return_value = str(self.root)

    def test_nested_conflict_and_release_on_success_and_error(self):
        with research_lease():
            self.assertTrue((self.root / "argos-research-v1.lock").is_file())
            with self.assertRaises(ResearchBusy), research_lease():
                self.fail("duplicate lease")
        with self.assertRaisesRegex(RuntimeError, "interrupted"), research_lease():
            raise RuntimeError("interrupted")
        with research_lease():
            pass

    def test_another_process_cannot_enter_until_release(self):
        script = """
import sys
from unittest.mock import patch
from app.argos_research_lock import ResearchBusy, research_lease
with patch("app.argos_research_lock.tempfile") as temp:
    temp.gettempdir.return_value = sys.argv[1]
    try:
        with research_lease():
            print("free")
    except ResearchBusy:
        print("busy")
"""
        def probe():
            return subprocess.check_output(
                [sys.executable, "-B", "-c", script, str(self.root)],
                cwd=Path(__file__).resolve().parents[1], timeout=10, text=True,
            ).strip()

        with research_lease():
            self.assertEqual(probe(), "busy")
        self.assertEqual(probe(), "free")

    def test_legacy_experiment_blocks_before_data_and_holds_during_progress(self):
        with patch("app.argos_experiment._synthetic") as data:
            with research_lease(), self.assertRaises(ResearchBusy):
                experiment()
            data.assert_not_called()

            def interrupt(percent, message):
                with self.assertRaises(ResearchBusy), research_lease():
                    self.fail("experiment did not acquire lease")
                raise InterruptedError

            with self.assertRaises(InterruptedError):
                experiment(progress=interrupt)
            data.assert_not_called()
        with research_lease():
            pass

    def test_runtime_reports_busy_and_holds_lock_until_worker_returns(self):
        runtime = Runtime(self.root)
        with patch.object(runtime, "_run") as worker:
            with research_lease(), self.assertRaises(Halt) as stopped:
                runtime.run({}, self.root, None, None)
            self.assertEqual(stopped.exception.code, "busy")
            worker.assert_not_called()

            def inside(*args):
                with self.assertRaises(ResearchBusy):
                    experiment()
                return "finished"

            worker.side_effect = inside
            self.assertEqual(runtime.run({}, self.root, None, None), "finished")
        with research_lease():
            pass

    def test_queue_persists_pause_and_resumes_same_job(self):
        server = SimpleNamespace(scope=open_scope(self.root / "test.sqlite3"),
                                 app=SimpleNamespace(account={"account_id": "test"}), forward=None)
        queue = ResearchQueue(server, self.root)
        self.addCleanup(queue.close)
        # Run the real queue and journal synchronously without GPU or model dependencies.
        self.enterContext(patch.object(queue, "_start", side_effect=queue._loop))
        self.enterContext(patch.object(queue, "_blocked", return_value=""))
        self.enterContext(patch.object(queue.runtime, "check"))

        def finish(payload, folder, update, stop):
            path = folder / "ppo.policy.json"
            raw = b'{"fixture":1}'
            path.write_bytes(raw)
            update(100, "done", idle_usage())
            return dict(order_enabled=False, training=[
                dict(artifact=path.name, strategy="ppo", sha256=sha256(raw).hexdigest())])

        worker = self.enterContext(patch.object(queue.runtime, "_run", side_effect=finish))
        with research_lease():
            queue.command(dict(action="submit", revision=0, config=dict(DEFAULTS, model="ppo")))
        state = queue.store.load()
        job, = state["jobs"]
        self.assertEqual(job["status"], "paused")
        self.assertEqual(job["message"], MESSAGES["busy"])
        self.assertIsNone(job["report"])
        self.assertIsNone(queue.running)
        worker.assert_not_called()
        queue.command(dict(action="resume", revision=state["revision"], id=job["id"]))
        restored, = queue.store.load()["jobs"]
        self.assertEqual(restored["id"], job["id"])
        self.assertEqual(restored["status"], "completed")
        self.assertEqual(restored["attempts"], 2)
        self.assertEqual(queue.export(job["id"])["policies"], {"ppo": {"fixture": 1}})
        worker.assert_called_once()
