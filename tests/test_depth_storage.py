"""Storage Manager integration with profile-local, disposable synthetic files only."""
from contextlib import closing
from copy import deepcopy
from importlib.util import find_spec
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase, skipUnless
from unittest.mock import patch

from app.argos_modules import load
from app.argos_scope import open_scope
from app import argos_storage as storage


START = 1704067200000
DAY = 86400000


def sample(day=0, symbol="005930", seconds=5):
    rows = []
    for i in range(seconds):
        ts = START+DAY*day+i*1000
        fields = dict(ts=ts, exchange_ts=ts, symbol=symbol)
        rows.append(dict(fields, kind="book", bids=[[70000,101+i],[69900,3]], asks=[[70100,13]]))
        rows.append(dict(fields, kind="tick", price=70000, volume=10, cumulative=(i+1)*10, side=1))
    return rows


class Catalog(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(prefix="argos-storage-test-")
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.scope = open_scope(self.base/"demo.sqlite3")
        self.store = storage.Storage(self.scope, "fixture")
        self.addCleanup(self.store.close)
        self.data = self.store.load()
        self.free = patch.object(storage.shutil, "disk_usage", return_value=SimpleNamespace(free=100*storage.GB))
        self.disk = self.free.start()
        self.addCleanup(self.free.stop)

    def test_isolated_storage_catalog_and_compare_and_swap(self):
        self.assertEqual(self.data["revision"],0)
        self.assertFalse(self.store.catalog.exists())
        other = storage.Storage(self.scope,"fixture")
        self.addCleanup(other.close)
        pending = other.load()
        self.store.save(self.data)
        self.assertEqual(self.data,other.load())
        with self.assertRaises(storage.Conflict):
            other.save(pending)
        foreign = storage.Storage(self.scope,"another-identity")
        self.addCleanup(foreign.close)
        with self.assertRaises(sqlite3.DatabaseError):
            foreign.load()
        with closing(sqlite3.connect(self.store.catalog)) as db, db:
            storage.verify_catalog(db,self.scope,"fixture")
            db.execute("UPDATE catalog SET payload = '{}'")
        with self.assertRaises(sqlite3.DatabaseError):
            self.store.load()

    def test_temporary_scope_cleanup(self):
        temp = storage.Storage(open_scope(":memory:"),"fixture")
        self.addCleanup(temp.close)
        temp.save(temp.load())
        self.assertTrue(temp.catalog.exists())
        self.assertFalse(temp.view(temp.load())["can_choose"])
        temp.close()
        self.assertFalse(temp.catalog.parent.exists())

    def test_strict_settings(self):
        self.assertEqual(storage.settings(self.data["settings"]),storage.DEFAULTS)
        for bad in (dict(max_gb=0), dict(free_gb=True), dict(book_days=3651), dict(tick_days=-1),
                    dict(bar_days="3"),dict(levels=2),dict(sample_ms=False),dict(codec="other"),
                    dict(on_full="delete"),dict(path="unexpected")):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                storage.settings(dict(storage.DEFAULTS,**bad))
        with self.assertRaises(ValueError):
            storage.settings({})

    def test_root_and_partition_paths_cannot_escape(self):
        for folder in ("relative","//example.invalid/remote",str(self.base/"*"),
                       str(self.base/"nested"/"..")):
            with self.subTest(folder=folder), self.assertRaises(ValueError):
                self.store.root(dict(self.data,folder=folder))
        batch = dict(source="demo",symbol="005930",id="b"*32,day="2024-01-01")
        self.assertTrue(storage._part(self.base,batch,"book").is_relative_to(self.base))
        for invalid in (dict(source="../"),dict(id=".."*16),dict(symbol="../abc"),dict(day="../2024")):
            with self.subTest(invalid=invalid),self.assertRaises(ValueError):
                storage._part(self.base,dict(batch,**invalid),"book")
        with self.assertRaises(ValueError):
            storage._part(self.base,batch,"../orders")

    def test_capacity_blocks_even_when_early_warning_enabled(self):
        self.data["settings"].update(max_gb=10,free_gb=3,on_full="warn")
        self.disk.return_value.free = 3500000000
        self.assertTrue(self.store.view(self.data)["warning"])
        self.store._capacity(self.data,500000000)
        with self.assertRaises(ValueError):
            self.store._capacity(self.data,500000001)
        self.disk.return_value.free = 100*storage.GB
        self.store._capacity(self.data,10*storage.GB)
        with self.assertRaises(ValueError):
            self.store._capacity(self.data,10*storage.GB+1)
        self.disk.return_value.free = storage.GB
        with self.assertRaises(ValueError):
            self.store.append(self.data,[sample()],"demo")
        self.assertFalse(self.store.catalog.exists())


@skipUnless(find_spec("_duckdb"),"Parquet integration needs _duckdb")
class PartTests(TestCase):
    setUp = Catalog.setUp

    def add(self, groups=None):
        return self.store.append(self.data,groups or [sample()],"demo")

    def test_round_trip_and_incremental_manifest(self):
        a, = self.add()
        self.assertEqual(self.store.verify(self.data),(3,0))
        self.assertEqual(self.store.verify(self.data,backup=True),(3,3))
        self.assertEqual(self.store.verify(self.data,backup=True),(3,0))
        b, = self.add([sample(1)])
        self.assertEqual(self.store.verify(self.data,backup=True),(6,3))
        self.assertEqual(self.store.read(self.store.load(),[b["id"],a["id"]]),sample()+sample(1))
        root = self.store.root(self.data)
        self.assertEqual(self.store.view(self.data)["bytes"],sum(p.stat().st_size for p in (root/"demo").rglob("*.parquet")))
        self.assertEqual(len(list((root/"backup").glob("manifest-*.json"))),2)
        manifest = json.loads((root/"backup"/"manifest-2.json").read_text(encoding="utf8"))
        self.assertEqual(manifest["binding"],self.store.binding)
        self.assertEqual(manifest["catalog"],self.data)

    def test_checksum_and_size_reject_reads_and_copies(self):
        a, = self.add()
        path = storage._part(self.store.root(self.data),a,"book")
        original = path.read_bytes()
        for changed in (original[:-10], bytes([original[0]^1])+original[1:]):
            path.write_bytes(changed)
            with self.assertRaises(ValueError):
                self.store.read(self.data,[a["id"]])
            with self.assertRaises(ValueError):
                self.store.verify(self.data,backup=True)
        path.write_bytes(original)
        self.assertEqual(self.store.read(self.data,[a["id"]]),sample())

    def test_bad_backup_never_overwrites_primary_or_silently_repairs(self):
        a, = self.add()
        self.store.verify(self.data,backup=True)
        target = storage._part(self.store.root(self.data)/"backup",a,"tick")
        target.write_bytes(b"damaged")
        with self.assertRaises(ValueError):
            self.store.verify(self.data,backup=True)
        self.assertEqual(target.read_bytes(),b"damaged")
        self.assertEqual(self.store.read(self.data,[a["id"]]),sample())

    def test_selected_groups_must_have_matching_source_symbol_depth_and_distinct_time(self):
        a,b,c,d = self.add([sample(),sample(),sample(1,"000660"),sample(2)])
        e, = self.store.append(self.data,[sample(3)],"import")
        self.data["settings"].update(levels=1,sample_ms=500)
        f, = self.add([sample(4)])
        for ids in ([],["missing"],[a["id"],a["id"]], [a["id"],b["id"]],[a["id"],c["id"]],
                    [a["id"],e["id"]],[a["id"],f["id"]]):
            with self.subTest(ids=ids),self.assertRaises(ValueError):
                self.store.read(self.data,ids)
        d["files"]["book"]["count"] = 300001
        with self.assertRaises(ValueError):
            self.store.read(self.data,[d["id"]])

    def test_failed_second_batch_never_publishes_first(self):
        root = self.store.root(self.data)
        with self.assertRaises(ValueError):
            self.add([sample(),[dict(sample(1)[0],extra="unexpected")]])
        self.assertEqual(list(root.rglob("*.parquet")),[])
        self.assertFalse(self.store.catalog.exists())
        self.assertEqual(self.data,self.store.load())

    def test_interrupted_publication_leaves_previous_revision(self):
        a, = self.add()
        root = self.store.root(self.data)
        before = set(root.rglob("*.parquet"))
        with patch.object(self.store,"save",side_effect=storage.Conflict),self.assertRaises(storage.Conflict):
            self.add([sample(1)])
        self.assertEqual(set(root.rglob("*.parquet")),before)
        self.assertEqual(self.store.read(self.store.load(),[a["id"]]),sample())

    def test_expiry_skips_pinned_and_referenced_parts_and_preserves_backup(self):
        self.data["settings"].update(book_days=1,tick_days=1,bar_days=1)
        a,b,c = self.add([sample(),sample(1),sample(2)])
        a["pinned"] = True
        self.data["runs"].append(dict(batch_ids=[b["id"]]))
        self.store.save(self.data)
        self.store.verify(self.data,backup=True)
        size = sum(part["bytes"] for part in c["files"].values())
        self.assertEqual(self.store.view(self.data)["expired_bytes"],size)
        self.assertEqual(self.store.prune(self.data),3)
        self.assertEqual(self.store.prune(self.data),0)
        saved = self.store.load()
        self.assertEqual(saved["batches"],[a,b])
        self.assertEqual(self.store.read(saved,[a["id"],b["id"]]),sample()+sample(1))
        root = self.store.root(self.data)
        self.assertEqual(len(list((root/"backup").rglob("*.parquet"))),9)

    def test_partial_prune_prevents_incomplete_replay(self):
        self.data["settings"].update(book_days=1,tick_days=3650,bar_days=3650)
        a, = self.add()
        self.assertEqual(self.store.prune(self.data),1)
        saved = self.store.load()
        self.assertEqual(set(saved["batches"][0]["files"]),{"tick","bar"})
        with self.assertRaises(ValueError):
            self.store.read(saved,[a["id"]])

    def test_failed_prune_keeps_existing_files_and_catalog(self):
        self.data["settings"].update(book_days=1,tick_days=1,bar_days=1)
        a, = self.add()
        previous = deepcopy(self.data)
        path = storage._part(self.store.root(self.data),a,"bar")
        path.write_bytes(b"damaged")
        with self.assertRaises(ValueError):
            self.store.prune(self.data)
        self.assertEqual(self.data,previous)
        self.assertEqual(self.store.load(),previous)
        self.assertTrue(storage._part(self.store.root(previous),a,"tick").is_file())

    def test_demo_persist_reopen_replay_equals_direct_analysis(self):
        research = load("investment.microstructure")
        rows = research.demo()
        direct = research.run(rows,{})
        groups = [rows[i:i+1080] for i in range(0,len(rows),1080)]
        batches = self.add(groups)
        again = storage.Storage(self.scope,"fixture")
        self.addCleanup(again.close)
        restored = again.read(again.load(),[b["id"] for b in reversed(batches)])
        self.assertEqual(restored,rows)
        self.assertEqual(research.run(restored,{}),direct)
