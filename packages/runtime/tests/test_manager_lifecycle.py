"""Lifecycle tests for snapshot caching, adaptive debounce, idle reclamation, and disk GC."""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from python_repl.manager import KernelManager
from python_repl.snapshot_paths import snapshot_paths
from python_repl_core.snapshot_store import compact_snapshot, open_snapshot


class ManagerLifecycleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.data = self.root / "data"

    def new_manager(self, **kwargs) -> KernelManager:
        manager = KernelManager(data_dir=self.data, skill_roots=[], project_skill_roots=[], **kwargs)
        self.addAsyncCleanup(manager.shutdown_all)
        return manager

    def test_immutable_blob_cache_reuses_and_invalidates_across_protocol_and_deletion(self) -> None:
        core_root = Path(__file__).resolve().parents[3] / "packages" / "core"
        sources = [str(core_root / "vendor/prime"), str(core_root / "src/python_repl_core/compat")]
        with patch.object(sys, "path", sources + sys.path), patch.object(sys, "dont_write_bytecode", True):
            import dill
            from python_repl_core import snapshot_names
            from rlm import repl

            snapshot_names.install_snapshot_names(dill._dill, legacy_underscore_aliases=False)
            snapshot_names._SNAPSHOT_BLOB_CACHE.clear()
            snap = self.root / "cache.dill"
            man = self.root / "cache.manifest.json"
            big_text = "alpha-" * 500
            ns = {"big_text": big_text, "tag": "small"}

            calls = 0
            real_dump = dill.dump

            def counted_dump(obj, file, *args, **kwargs):
                nonlocal calls
                if obj is big_text:
                    calls += 1
                return real_dump(obj, file, *args, **kwargs)

            orig_proto = dill.settings["protocol"]
            try:
                dill.settings["protocol"] = 4
                with patch.object(dill, "dump", counted_dump):
                    repl._snapshot_state(ns, str(snap), str(man), 8 << 20, 2 << 20, False)
                    self.assertEqual(calls, 1)
                    self.assertIn(id(big_text), snapshot_names._SNAPSHOT_BLOB_CACHE)
                    self.assertNotIn(id(ns["tag"]), snapshot_names._SNAPSHOT_BLOB_CACHE)

                    # Re-snapshotting unchanged immutable big_text reuses cached blob.
                    repl._snapshot_state(ns, str(snap), str(man), 8 << 20, 2 << 20, False)
                    self.assertEqual(calls, 1)

                    # Protocol change invalidates the cached blob.
                    dill.settings["protocol"] = 5
                    repl._snapshot_state(ns, str(snap), str(man), 8 << 20, 2 << 20, False)
                    self.assertEqual(calls, 2)

                    # Deleting big_text evicts it from the blob cache.
                    del ns["big_text"]
                    repl._snapshot_state(ns, str(snap), str(man), 8 << 20, 2 << 20, False)
                    self.assertNotIn(id(big_text), snapshot_names._SNAPSHOT_BLOB_CACHE)
            finally:
                dill.settings["protocol"] = orig_proto
                snapshot_names._SNAPSHOT_BLOB_CACHE.clear()

    async def test_adaptive_debounce_skips_inline_save_and_flushes_on_shutdown(self) -> None:
        manager = self.new_manager(heavy_snapshot_bytes=1024, heavy_snapshot_ms=10_000.0, auto_snapshot_debounce_s=60.0)
        first = await manager.run_code("payload = 'X' * 5000", cwd=self.root)
        self.assertEqual(first["status"], "ok", first)

        managed = manager._kernels["default"]
        self.assertGreaterEqual(managed.last_snapshot_bytes, 1024)
        self.assertFalse(managed.snapshot_dirty)

        # Next cell updates state; heavy threshold triggers debounce instead of synchronous snapshot.
        second = await manager.run_code("followup = 42", cwd=self.root)
        self.assertEqual(second["status"], "ok", second)
        self.assertTrue(managed.snapshot_dirty)
        self.assertIsNotNone(managed.debounce_task)

        # Shutdown flushes the dirty snapshot before stopping the kernel.
        await manager.shutdown_all()

        reopened = self.new_manager()
        res = await reopened.run_code("(len(payload), followup)", cwd=self.root)
        self.assertEqual(res["status"], "ok", res)
        self.assertEqual(res["result"], "(5000, 42)")

    async def test_adaptive_debounce_timer_flushes_in_background(self) -> None:
        manager = self.new_manager(heavy_snapshot_bytes=1024, heavy_snapshot_ms=10_000.0, auto_snapshot_debounce_s=0.1)
        await manager.run_code("payload = 'Y' * 4000", cwd=self.root)
        await manager.run_code("step_two = 'saved-by-debounce'", cwd=self.root)
        managed = manager._kernels["default"]
        self.assertTrue(managed.snapshot_dirty)
        await asyncio.sleep(0.35)
        self.assertFalse(managed.snapshot_dirty)

        # Simulate unclean loss after debounce flushed: next manager restores step_two.
        await managed.client.shutdown()
        managed.ownership.close()
        manager._kernels.clear()

        res = await self.new_manager().run_code("step_two", cwd=self.root)
        self.assertEqual(res["result"], "'saved-by-debounce'")

    async def test_reclaim_idle_respects_live_tasks_and_restores_clean_kernels(self) -> None:
        manager = self.new_manager(idle_timeout_s=0.05)
        await manager.run_code("kept = 99", kernel="clean", cwd=self.root)
        await manager.run_code(
            "import asyncio\n"
            "bg = asyncio.create_task(asyncio.sleep(10))\n"
            "busy = 1",
            kernel="busy",
            cwd=self.root,
        )
        await asyncio.sleep(0.1)
        reclaimed = await manager.reclaim_idle()
        self.assertEqual(reclaimed, ["clean"])
        self.assertNotIn("clean", manager._kernels)
        self.assertIn("busy", manager._kernels)

        # Clean kernel restores seamlessly on next cell.
        res = await manager.run_code("kept + 1", kernel="clean", cwd=self.root)
        self.assertEqual(res["result"], "100")
        self.assertTrue(res["restored"]["restored"])

        await manager.run_code("bg.cancel()\ntry:\n    await bg\nexcept asyncio.CancelledError:\n    pass", kernel="busy")

    async def test_compact_snapshot_and_gc_storage_respect_locks_and_evict_stale(self) -> None:
        manager = self.new_manager(
            snapshot_ttl_days=1.0,
            max_snapshot_disk_bytes=5_000,
            overflow_ttl_days=1.0,
            max_overflow_disk_bytes=100,
        )
        await manager.run_code("v = '1' * 100", kernel="active", cwd=self.root)
        await manager.run_code("v = '2' * 200", kernel="old", cwd=self.root)
        await manager.run_code("v = '3' * 2000", kernel="extra", cwd=self.root)

        # Shut down 'old' and 'extra' so their locks are released, leaving 'active' locked.
        for name in ("old", "extra"):
            m = manager._kernels.pop(name)
            await m.client.shutdown()
            m.ownership.close()

        # Produce multiple generations on 'old' and verify compact_snapshot respects active reader.
        snap_old, man_old = snapshot_paths(self.data, Path("old"))
        store_old = snap_old.parent / (".snapshot-" + __import__("hashlib").sha256(snap_old.name.encode()).hexdigest())
        with open_snapshot(snap_old, man_old) as held:
            self.assertIsNotNone(held)
            # Without competing writer, compact_snapshot keeps current while skipping locked generation if held.
            self.assertTrue(compact_snapshot(snap_old, man_old))
            self.assertTrue(held.payload.exists())

        # Age 'old' past TTL and create stale overflow files.
        stale_ts = time.time() - 5 * 86400
        for target in (snap_old, man_old, *store_old.rglob("*")):
            if target.exists():
                os.utime(target, (stale_ts, stale_ts), follow_symlinks=False)

        ov_dir = self.data / "overflow" / "old"
        ov_dir.mkdir(parents=True, exist_ok=True)
        stale_ov = ov_dir / "old.txt"
        stale_ov.write_text("Z" * 50, encoding="utf-8")
        os.utime(stale_ov, (stale_ts, stale_ts))
        fresh_ov = ov_dir / "big.txt"
        fresh_ov.write_text("W" * 500, encoding="utf-8")

        rg_dir = self.data / "routing-guidance"
        rg_dir.mkdir(parents=True, exist_ok=True)
        stale_rg = rg_dir / "old-guidance"
        stale_rg.write_text("", encoding="utf-8")
        os.utime(stale_rg, (stale_ts, stale_ts))
        ws_dir = self.data / "session-routing" / "workspaces"
        ws_dir.mkdir(parents=True, exist_ok=True)
        stale_ws = ws_dir / "old.json"
        stale_ws.write_text("{}", encoding="utf-8")
        os.utime(stale_ws, (stale_ts, stale_ts))
        manager.routing_ttl_days = 1.0
        manager.lock_ttl_days = 1.0

        report = manager.gc_storage()
        self.assertGreaterEqual(report["snapshots_deleted"], 1)
        self.assertGreaterEqual(report["overflow_deleted"], 2)
        self.assertEqual(report["routing_deleted"], 2)
        self.assertIn("locks_deleted", report)
        self.assertFalse(snap_old.exists())
        self.assertFalse(stale_ov.exists())
        self.assertFalse(fresh_ov.exists())
        self.assertFalse(stale_rg.exists())
        self.assertFalse(stale_ws.exists())
        # Active locked kernel's snapshot must remain untouched.
        snap_active, man_active = snapshot_paths(self.data, Path("active"))
        self.assertTrue(snap_active.exists())
        self.assertTrue(man_active.exists())

    async def test_re_resolves_stale_default_vendor_dir_and_surfaces_explicit_startup_stderr(self) -> None:
        from python_repl_core.kernel_client import KernelProtocolError

        manager = self.new_manager()
        manager.vendor_dir = self.root / "removed-vendor"
        res = await manager.run_code("1 + 1", cwd=self.root)
        self.assertEqual(res["status"], "ok", res)
        self.assertEqual(res["result"], "2")
        self.assertTrue((manager.vendor_dir / "rlm" / "repl.py").is_file())

        broken = self.new_manager(vendor_dir=self.root / "missing-explicit-vendor")
        with self.assertRaises(KernelProtocolError) as ctx:
            await broken.run_code("1 + 1", kernel="broken", cwd=self.root)
        self.assertIn("No module named", str(ctx.exception))

    async def test_stale_server_code_hint_surfaces_on_kernel_protocol_error(self) -> None:
        from unittest.mock import patch
        from python_repl import manager as mgr_mod
        from python_repl_core.kernel_client import KernelProtocolError

        broken = self.new_manager(vendor_dir=self.root / "missing-explicit-vendor")
        with patch.object(mgr_mod, "_max_source_mtime", return_value=mgr_mod._STARTUP_SOURCE_MTIME + 5.0):
            with self.assertRaises(KernelProtocolError) as ctx:
                await broken.run_code("1 + 1", kernel="stale", cwd=self.root)
        self.assertIn("server code changed on disk", str(ctx.exception))
        self.assertIn("AGY_HOST_SHELL=1", str(ctx.exception))

    async def test_default_manager_gc_storage_handles_surviving_snapshots_and_cleans_recovery(self) -> None:
        from python_repl.manager import KernelManager

        manager = KernelManager(data_dir=self.data, skill_roots=[], project_skill_roots=[])
        snap, man = snapshot_paths(self.data, Path("surviving"))
        snap.parent.mkdir(parents=True, exist_ok=True)
        snap.write_bytes(b"fresh-snapshot")
        man.write_text("{}", encoding="utf-8")

        stale_ts = time.time() - 10 * 86400
        ov_stale = self.data / "overflow" / "old" / "stale.txt"
        ov_stale.parent.mkdir(parents=True, exist_ok=True)
        ov_stale.write_text("old-overflow", encoding="utf-8")
        os.utime(ov_stale, (stale_ts, stale_ts))

        rec_old = self.data / "recovery" / "old" / "copies" / ("a" * 32)
        rec_old.mkdir(parents=True, exist_ok=True)
        for fname in ("values.dill", "manifest.json"):
            p = rec_old / fname
            p.write_text("{}", encoding="utf-8")
            os.utime(p, (stale_ts, stale_ts))

        rec_fresh = self.data / "recovery" / "fresh" / "copies" / ("b" * 32)
        rec_fresh.mkdir(parents=True, exist_ok=True)
        (rec_fresh / "manifest.json").write_text("{}", encoding="utf-8")

        report = manager.gc_storage()
        self.assertEqual(report["snapshots_deleted"], 0)
        self.assertEqual(report["overflow_deleted"], 1)
        self.assertEqual(report["recovery_deleted"], 2)
        self.assertTrue(snap.exists())
        self.assertFalse(ov_stale.exists())
        self.assertFalse(rec_old.exists())
        self.assertTrue((rec_fresh / "manifest.json").exists())

    async def test_cancelled_reset_retains_ownership_flock_until_worker_finishes(self) -> None:
        import fcntl
        import threading
        from unittest.mock import patch
        from python_repl import manager as mgr_mod

        manager = self.new_manager()
        await manager.run_code("x = 1", kernel="rst", cwd=self.root)
        entered = threading.Event()
        release = threading.Event()
        orig_reset = mgr_mod.reset_snapshot

        def slow_reset(snap_path: Path, man_path: Path) -> None:
            entered.set()
            release.wait(timeout=5.0)
            orig_reset(snap_path, man_path)

        lock_path = self.data / "locks" / "rst.lock"
        with patch.object(mgr_mod, "reset_snapshot", side_effect=slow_reset):
            task = asyncio.create_task(manager.kernel_state("reset", kernel="rst"))
            while not entered.is_set():
                await asyncio.sleep(0.01)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            # Worker thread must still hold the flock while reset_snapshot is running.
            probe = lock_path.open("a+b")
            try:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(probe.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                probe.close()
            release.set()
            # Once the worker completes, the flock is released.
            deadline = time.monotonic() + 5.0
            while True:
                probe = lock_path.open("a+b")
                try:
                    fcntl.flock(probe.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise
                    await asyncio.sleep(0.01)
                finally:
                    probe.close()



    async def test_max_active_kernels_evicts_oldest_idle_kernels_to_cap(self) -> None:
        manager = KernelManager(
            data_dir=self.data,
            skill_roots=[],
            project_skill_roots=[],
            auto_snapshot=False,
            max_active_kernels=12,
        )
        try:
            for idx in range(20):
                await manager.run_code(f"k = {idx}", kernel=f"k-{idx:02d}", cwd=self.root)
            self.assertLessEqual(len(manager._kernels), 12)
            self.assertIn("k-19", manager._kernels)
            self.assertNotIn("k-00", manager._kernels)
        finally:
            await manager.shutdown_all()


if __name__ == "__main__":
    unittest.main()
