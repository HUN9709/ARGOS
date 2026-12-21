"""Disposable local Parquet files exercise oldest-first rotation under a tiny simulated quota."""
from copy import deepcopy
from importlib.util import find_spec
from types import SimpleNamespace
from unittest import TestCase, skipUnless
from unittest.mock import patch

from app import argos_storage as storage
from app.argos_scope import open_scope


def day_rows(day):
    base = 1704067200000+86400000*day
    result = []
    for number in range(5):
        ts = base+number*1000
        common = dict(ts=ts,exchange_ts=ts,symbol="005930")
        result.extend((dict(common,kind="book",bids=[[70000,101+number],[69900,3]],asks=[[70100,13]]),
                       dict(common,kind="tick",price=70000,volume=10,cumulative=10*(number+1),side=1)))
    return result


def size(batch):
    return sum(f["bytes"] for f in batch["files"].values())


@skipUnless(find_spec("_duckdb"),"Parquet integration needs _duckdb")
class OldestFirst(TestCase):
    def setUp(self):
        quota = patch.object(storage,"GB",1000)
        quota.start()
        self.addCleanup(quota.stop)
        usage = patch.object(storage.shutil,"disk_usage",return_value=SimpleNamespace(free=10**6))
        self.disk = usage.start()
        self.addCleanup(usage.stop)
        self.scope = open_scope(":memory:")
        self.store = storage.Storage(self.scope,"fifo-fixture")
        self.addCleanup(self.store.close)
        self.data = self.store.load()
        self.root = self.store.root(self.data)
        self.assertEqual(self.data["settings"]["max_gb"],30)
        self.assertEqual(self.data["settings"]["on_full"],"stop")
        self.data["settings"].update(on_full="oldest")

    def append(self,*days):
        return self.store.append(self.data,[day_rows(d) for d in days],"demo")

    def snapshot(self,base=None):
        folder = base or self.root
        return {p.relative_to(folder):p.read_bytes() for p in folder.rglob("*") if p.is_file()}

    def assert_preserved(self,previous,files):
        self.assertEqual(self.store.load(),previous)
        self.assertEqual(self.data,previous)
        self.assertEqual(self.snapshot(),files)

    def assert_verified(self):
        self.assertEqual(self.store.load(),self.data)
        view = self.store.view(self.data)
        self.assertLessEqual(view["bytes"]+view["backup_bytes"],30000)
        self.assertEqual(sum(map(len,self.snapshot().values())),view["bytes"]+view["backup_bytes"])
        self.assertEqual(self.store.verify(self.data),(len(self.data["batches"])*3,0))

    def test_quota_retires_oldest_market_day_not_first_import_or_new_data(self):
        initial = self.append(5,2,4,3,6)
        self.assertEqual(self.data["auto_removed"],0)
        fresh = self.append(1,7)
        self.assertEqual(self.data["batches"],[initial[0],*initial[2:],*fresh])
        self.assertEqual(self.data["auto_removed"],1)
        self.assertEqual(self.data["auto_bytes"],size(initial[1]))
        self.assertTrue(self.data["last_cleanup"])
        self.assertFalse(storage._part(self.root,initial[1],"book").exists())
        self.assert_verified()
        self.append(8)
        self.assertEqual(self.data["auto_removed"],2)
        self.assertEqual(self.data["auto_bytes"],size(initial[1])+size(fresh[0]))
        self.assert_verified()

    def test_pinned_and_research_inputs_survive(self):
        pinned,used,eligible,next_day,last = self.append(1,2,3,4,5)
        pinned["pinned"] = True
        self.data["runs"].append(dict(batch_ids=[used["id"]]))
        self.store.save(self.data)
        added = self.append(6,7)
        self.assertEqual(self.data["batches"],[pinned,used,next_day,last,*added])
        self.assertEqual(self.data["auto_bytes"],size(eligible))
        self.assertEqual(self.store.read(self.data,[pinned["id"],used["id"]]),day_rows(1)+day_rows(2))
        self.assert_verified()

    def test_free_space_threshold_and_multiple_victims(self):
        a,b = self.append(1,2)
        reserve = self.data["settings"]["free_gb"]*storage.GB
        self.disk.return_value.free = reserve
        c, = self.append(3)
        self.assertEqual(self.data["auto_removed"],0)
        self.disk.return_value.free = reserve-size(a)-1
        self.assertGreaterEqual(self.disk.return_value.free,0)
        incoming, = self.append(4)
        self.assertEqual(self.data["batches"],[c,incoming])
        self.assertEqual(self.data["auto_removed"],2)
        self.assertEqual(self.data["auto_bytes"],size(a)+size(b))
        self.assert_verified()

    def test_not_enough_reclaimable_space_keeps_every_original(self):
        a,b,c = self.append(1,2,3)
        b["pinned"] = True
        self.data["runs"].append(dict(batch_ids=[c["id"]]))
        self.store.save(self.data)
        self.assertLess(size(a),self.data["settings"]["free_gb"]*storage.GB)
        self.disk.return_value.free = 0
        previous,files = deepcopy(self.data),self.snapshot()
        with self.assertRaises(ValueError):
            self.append(4)
        self.assert_preserved(previous,files)

    def test_oversized_new_generation_is_never_a_victim(self):
        self.append(1)
        previous,files = deepcopy(self.data),self.snapshot()
        with self.assertRaises(ValueError):
            self.append(2,3,4,5,6,7,8)
        self.assert_preserved(previous,files)

    def test_corrupted_candidate_aborts_before_retiring_anything(self):
        first,second = self.append(1,2)
        self.disk.return_value.free = 0
        self.assertLess(size(first),self.data["settings"]["free_gb"]*storage.GB)
        path = storage._part(self.root,second,"bar")
        original = path.read_bytes()
        path.write_bytes(bytes([original[0]^1])+original[1:])
        previous,files = deepcopy(self.data),self.snapshot()
        with self.assertRaises(ValueError):
            self.append(3)
        self.assert_preserved(previous,files)

    def test_stale_writer_cannot_retire_prior_revision(self):
        self.append(1,2)
        current = self.store.load()
        current["batches"][0]["pinned"] = True
        self.store.save(current)
        previous,files = deepcopy(self.data),self.snapshot()
        self.disk.return_value.free = 4999
        with self.assertRaises(storage.Conflict):
            self.append(3)
        self.assertEqual(self.store.load(),current)
        self.assertEqual(self.data,previous)
        self.assertEqual(self.snapshot(),files)

    def test_no_deletion_in_warning_and_stop_modes(self):
        self.append(1,2,3,4,5)
        for mode in ("warn","stop"):
            self.data["settings"]["on_full"] = mode
            self.store.save(self.data)
            previous,files = deepcopy(self.data),self.snapshot()
            with self.subTest(mode=mode),self.assertRaises(ValueError):
                self.append(6,7)
            self.assert_preserved(previous,files)

    def test_backup_counts_toward_limit_but_is_never_deleted(self):
        first, = self.append(1)
        self.assertEqual(self.store.verify(self.data,backup=True),(3,3))
        backup = self.snapshot(self.root/"backup")
        self.assertGreater(sum(map(len,backup.values())),size(first))
        self.assertEqual(self.store.view(self.data)["backup_bytes"],sum(map(len,backup.values())))
        self.append(2,3,4,5)
        self.assertEqual(self.data["auto_removed"],0)
        self.append(6)
        self.assertEqual(self.data["auto_removed"],1)
        self.assertNotIn(first,self.data["batches"])
        self.assertEqual(self.snapshot(self.root/"backup"),backup)
        self.assert_verified()

    def test_backup_job_cannot_trigger_automatic_deletion(self):
        self.append(1,2,3,4,5,6)
        previous,files = deepcopy(self.data),self.snapshot(self.root/"demo")
        with self.assertRaises(ValueError):
            self.store.verify(self.data,backup=True)
        self.assertEqual(self.store.load(),previous)
        self.assertEqual(self.snapshot(self.root/"demo"),files)
        self.assert_verified()
