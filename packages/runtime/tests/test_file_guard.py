"""Tests for the observed-only optimistic CAS file_guard in workbench tools."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from python_repl.manager import KernelManager
from python_repl.workbench.builtin_tools import (
    FileStampTracker,
    ToolCallError,
    create_builtin_tools,
    edit_many_impl,
)
from python_repl.workbench.inspect_tools import read_many, read_symbol


class FileGuardUnitTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    async def test_unseen_file_is_allowed_for_write_edit_and_edit_many(self) -> None:
        """Unseen paths must stay editable so native host read_file -> REPL edit works."""
        tracker = FileStampTracker()
        tools = create_builtin_tools(file_guard=tracker)
        target = self.root / "native_read.py"
        target.write_text("value = 1\n", encoding="utf-8")

        res = await tools["edit"](str(target), "value = 1", "value = 2")
        self.assertEqual(res["applied"], 1)
        self.assertEqual(target.read_text(encoding="utf-8"), "value = 2\n")

        other = self.root / "native_write.txt"
        other.write_text("before\n", encoding="utf-8")
        wres = await tools["write"](str(other), "after\n")
        self.assertEqual(wres["operation"], "update")
        self.assertEqual(other.read_text(encoding="utf-8"), "after\n")

        third = self.root / "native_many.py"
        third.write_text("k = 'a'\n", encoding="utf-8")
        em = await edit_many_impl([(str(third), "k = 'a'", "k = 'b'")], file_guard=tracker)
        self.assertEqual(em["totalFiles"], 1)
        self.assertEqual(third.read_text(encoding="utf-8"), "k = 'b'\n")

    async def test_external_modification_blocks_write_and_edit_until_reread_or_force(self) -> None:
        tracker = FileStampTracker()
        tools = create_builtin_tools(file_guard=tracker)
        target = self.root / "watched.py"
        target.write_text("a = 1\nb = 2\n", encoding="utf-8")

        await tools["read"](str(target))
        # External edit changes an unrelated line and bumps mtime.
        target.write_text("a = 1\nb = 999\n", encoding="utf-8")
        st = target.stat()
        os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))

        with self.assertRaises(ToolCallError) as edit_ctx:
            await tools["edit"](str(target), "a = 1", "a = 10")
        self.assertIn("External modification detected", str(edit_ctx.exception))
        self.assertIn("force=True", str(edit_ctx.exception))

        with self.assertRaises(ToolCallError) as write_ctx:
            await tools["write"](str(target), "clobbered\n")
        self.assertIn("External modification detected", str(write_ctx.exception))
        self.assertEqual(target.read_text(encoding="utf-8"), "a = 1\nb = 999\n")

        # Re-reading refreshes the stamp and unblocks edit.
        await tools["read"](str(target))
        res = await tools["edit"](str(target), "a = 1", "a = 10")
        self.assertEqual(res["applied"], 1)
        self.assertEqual(target.read_text(encoding="utf-8"), "a = 10\nb = 999\n")

        # External edit again -> force=True explicitly overrides.
        target.write_text("a = 10\nb = 1000\n", encoding="utf-8")
        st2 = target.stat()
        os.utime(target, ns=(st2.st_atime_ns, st2.st_mtime_ns + 5_000_000_000))
        forced = await tools["write"](str(target), "forced = True\n", force=True)
        self.assertEqual(forced["operation"], "update")
        self.assertEqual(target.read_text(encoding="utf-8"), "forced = True\n")

    async def test_atomic_rename_and_symlink_tracking(self) -> None:
        tracker = FileStampTracker()
        tools = create_builtin_tools(file_guard=tracker)
        real = self.root / "real.py"
        link = self.root / "link.py"
        real.write_text("x = 1\n", encoding="utf-8")
        link.symlink_to(real)

        # Observe via symlink, then atomically replace target with same size & different content.
        await tools["read"](str(link))
        tmp = self.root / "real.py.tmp"
        tmp.write_text("x = 2\n", encoding="utf-8")
        os.replace(tmp, real)

        with self.assertRaises(ToolCallError) as ctx:
            await tools["write"](str(real), "x = 3\n")
        self.assertIn("External modification detected", str(ctx.exception))
        self.assertIn("inode replaced", str(ctx.exception))

    async def test_noop_touch_with_identical_bytes_is_allowed(self) -> None:
        tracker = FileStampTracker()
        tools = create_builtin_tools(file_guard=tracker)
        target = self.root / "touched.py"
        target.write_text("keep = 1\n", encoding="utf-8")

        await tools["read"](str(target))
        st = target.stat()
        os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns + 10_000_000_000))

        res = await tools["edit"](str(target), "keep = 1", "keep = 2")
        self.assertEqual(res["applied"], 1)
        self.assertEqual(target.read_text(encoding="utf-8"), "keep = 2\n")

    async def test_partial_read_read_many_read_symbol_and_edit_many_preflight(self) -> None:
        tracker = FileStampTracker()
        tools = create_builtin_tools(file_guard=tracker)
        f1 = self.root / "mod1.py"
        f2 = self.root / "mod2.py"
        f1.write_text("def alpha():\n    return 1\n\ndef beta():\n    return 2\n", encoding="utf-8")
        f2.write_text("y = 1\n", encoding="utf-8")

        # Partial read via read_symbol records stamp on f1; read_many records stamp on f2.
        await read_symbol(f1, "alpha", file_guard=tracker)
        await read_many([str(f2)], file_guard=tracker)

        # External change to f2 blocks edit_many in preflight without touching f1.
        f2.write_text("y = 1\nz = 2\n", encoding="utf-8")
        st = f2.stat()
        os.utime(f2, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))

        with self.assertRaises(ToolCallError) as ctx:
            await edit_many_impl(
                [(str(f1), "return 1", "return 10"), (str(f2), "y = 1", "y = 2")],
                file_guard=tracker,
            )
        self.assertIn("no files were modified", str(ctx.exception))
        self.assertIn("External modification detected", str(ctx.exception))
        self.assertIn("return 1", f1.read_text(encoding="utf-8"))

        # force=True proceeds cleanly.
        em = await edit_many_impl(
            [(str(f1), "return 1", "return 10"), (str(f2), "y = 1", "y = 2")],
            force=True,
            file_guard=tracker,
        )
        self.assertEqual(em["totalFiles"], 2)
        self.assertIn("return 10", f1.read_text(encoding="utf-8"))
        self.assertIn("y = 2", f2.read_text(encoding="utf-8"))

    async def test_test_isolation_and_lru_eviction(self) -> None:
        t1 = FileStampTracker(max_entries=2)
        t2 = FileStampTracker(max_entries=2)
        tools1 = create_builtin_tools(file_guard=t1)
        tools2 = create_builtin_tools(file_guard=t2)
        files = []
        for idx in range(3):
            p = self.root / f"f{idx}.txt"
            p.write_text(f"v{idx}\n", encoding="utf-8")
            files.append(p)
            await tools1["read"](str(p))

        # LRU max_entries=2 evicted f0, kept f1 and f2.
        self.assertEqual(len(t1), 2)
        self.assertIsNone(t1.get(files[0]))
        self.assertIsNotNone(t1.get(files[1]))
        self.assertIsNotNone(t1.get(files[2]))
        # Separate tracker instance has zero shared state.
        self.assertEqual(len(t2), 0)
        res = await tools2["write"](str(files[2]), "independent\n")
        self.assertEqual(res["operation"], "update")

    async def test_live_kernel_wires_file_guard(self) -> None:
        manager = KernelManager(data_dir=self.root / "data", skill_roots=[], project_skill_roots=[], auto_snapshot=False)
        self.addAsyncCleanup(manager.shutdown_all)
        target = self.root / "live.py"
        target.write_text("x = 1\n", encoding="utf-8")

        r1 = await manager.run_code("await read('live.py')", cwd=self.root)
        self.assertEqual(r1["status"], "ok", r1)

        target.write_text("x = 1\ny = 2\n", encoding="utf-8")
        st = target.stat()
        os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))

        r2 = await manager.run_code("await edit('live.py', 'x = 1', 'x = 2')", cwd=self.root)
        self.assertEqual(r2["status"], "error", r2)
        self.assertIn("External modification detected", r2["error"]["evalue"])

        r3 = await manager.run_code("await edit('live.py', 'x = 1', 'x = 2', force=True)", cwd=self.root)
        self.assertEqual(r3["status"], "ok", r3)
        self.assertEqual(target.read_text(encoding="utf-8"), "x = 2\ny = 2\n")


if __name__ == "__main__":
    unittest.main()
