"""Unit tests for harness-agnostic REPL storage TTL and disk-budget GC."""
from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path

from python_repl_core.storage_gc import (
    DEFAULT_LOCK_TTL_DAYS,
    DEFAULT_OVERFLOW_TTL_DAYS,
    DEFAULT_SNAPSHOT_TTL_DAYS,
    StateDirRule,
    gc_storage,
    snapshot_paths,
    try_lock_storage,
)


class StorageGCTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.data = self.root / "data"

    def test_defaults_are_tightened_and_harness_agnostic(self) -> None:
        self.assertEqual(DEFAULT_SNAPSHOT_TTL_DAYS, 7.0)
        self.assertEqual(DEFAULT_OVERFLOW_TTL_DAYS, 3.0)
        self.assertEqual(DEFAULT_LOCK_TTL_DAYS, 7.0)

    def test_gc_storage_cleans_snapshots_overflow_locks_and_extra_dirs(self) -> None:
        now = time.time()
        stale = now - 10 * 86400.0

        # Active snapshot (held via lock) must stay even if old.
        active_storage = Path("active")
        active_snap, active_man = snapshot_paths(self.data, active_storage)
        active_snap.parent.mkdir(parents=True, exist_ok=True)
        active_snap.write_bytes(b"active-dill")
        active_man.write_text("{}", encoding="utf-8")
        os.utime(active_snap, (stale, stale))
        os.utime(active_man, (stale, stale))
        held_lock = try_lock_storage(self.data, active_storage)
        self.assertIsNotNone(held_lock)
        self.addCleanup(held_lock.close)

        # Stale unlocked snapshot (named-v2) must be evicted.
        stale_storage = Path("named-v2/deadbeef")
        stale_snap, stale_man = snapshot_paths(self.data, stale_storage)
        stale_snap.parent.mkdir(parents=True, exist_ok=True)
        stale_snap.write_bytes(b"stale-dill" * 50)
        stale_man.write_text("{}", encoding="utf-8")
        stale_marker = stale_snap.with_suffix(".name")
        stale_marker.write_text("conv-1:named", encoding="utf-8")
        for p in (stale_snap, stale_man, stale_marker):
            os.utime(p, (stale, stale))

        # Orphaned stale lock (no snapshot) must be evicted, while lock with live snapshot stays.
        orphan_lock = self.data / "locks" / "named-v2" / "orphan.lock"
        orphan_lock.parent.mkdir(parents=True, exist_ok=True)
        orphan_lock.write_bytes(b"")
        os.utime(orphan_lock, (stale, stale))

        fresh_snap_lock = self.data / "locks" / "kept.lock"
        fresh_snap, fresh_man = snapshot_paths(self.data, Path("kept"))
        fresh_snap.write_bytes(b"kept")
        fresh_man.write_text("{}", encoding="utf-8")
        fresh_snap_lock.write_bytes(b"")
        os.utime(fresh_snap_lock, (stale, stale))

        # Overflow files: one stale, one over disk cap.
        ov_sub = self.data / "overflow" / "conv-1"
        ov_sub.mkdir(parents=True, exist_ok=True)
        ov_stale = ov_sub / "stale.txt"
        ov_stale.write_text("x" * 20, encoding="utf-8")
        os.utime(ov_stale, (stale, stale))
        ov_big = ov_sub / "big.txt"
        ov_big.write_text("y" * 200, encoding="utf-8")

        # Caller-registered extra state directories (e.g. host guidance / routing receipts).
        custom_dir = self.data / "custom-state"
        custom_dir.mkdir(parents=True, exist_ok=True)
        custom_old = custom_dir / "old.json"
        custom_old.write_text("{}", encoding="utf-8")
        os.utime(custom_old, (stale, stale))
        custom_keep = custom_dir / "keep.json"
        custom_keep.write_text("{}", encoding="utf-8")
        custom_db = custom_dir / "state.sqlite3"
        custom_db.write_text("db", encoding="utf-8")
        os.utime(custom_db, (stale, stale))

        report = gc_storage(
            self.data,
            snapshot_ttl_days=7.0,
            max_snapshot_disk_bytes=100_000,
            overflow_ttl_days=3.0,
            max_overflow_disk_bytes=50,
            lock_ttl_days=7.0,
            extra_dirs=[
                StateDirRule(
                    path=custom_dir,
                    ttl_days=5.0,
                    exclude_names=frozenset({"state.sqlite3"}),
                    key="custom",
                ),
            ],
            now=now,
        )

        self.assertEqual(report["snapshots_deleted"], 1)
        self.assertEqual(report["overflow_deleted"], 2)
        self.assertEqual(report["locks_deleted"], 0)
        self.assertEqual(report["extra_deleted"], 1)
        self.assertEqual(report["extra_by_dir"], {"custom": 1})

        self.assertTrue(active_snap.exists())
        self.assertTrue(fresh_snap.exists())
        self.assertTrue(fresh_snap_lock.exists())
        self.assertTrue(orphan_lock.exists())
        self.assertFalse(stale_snap.exists())
        self.assertFalse(stale_marker.exists())
        self.assertFalse(ov_sub.exists())
        self.assertFalse(custom_old.exists())
        self.assertTrue(custom_keep.exists())
        self.assertTrue(custom_db.exists())

    def test_gc_storage_allows_none_disk_caps_and_ttls(self) -> None:
        now = time.time()
        snap, man = snapshot_paths(self.data, Path("default"))
        snap.parent.mkdir(parents=True, exist_ok=True)
        snap.write_bytes(b"live-snapshot")
        man.write_text("{}", encoding="utf-8")

        ov = self.data / "overflow" / "default" / "out.txt"
        ov.parent.mkdir(parents=True, exist_ok=True)
        ov.write_text("hello", encoding="utf-8")

        report = gc_storage(
            self.data,
            snapshot_ttl_days=None,
            max_snapshot_disk_bytes=None,
            overflow_ttl_days=None,
            max_overflow_disk_bytes=None,
            now=now,
        )
        self.assertEqual(report["snapshots_deleted"], 0)
        self.assertEqual(report["overflow_deleted"], 0)
        self.assertTrue(snap.exists())
        self.assertTrue(ov.exists())


if __name__ == "__main__":
    unittest.main()
