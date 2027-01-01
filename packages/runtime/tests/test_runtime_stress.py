"""Round 3 runtime stress, concurrency, fault-injection, display, and lifecycle tests."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from python_repl import bootstrap as bootstrap_module
from python_repl.workbench.builtin_tools import ToolCallError, create_builtin_tools
from python_repl.display import SUMMARY_BYTES, _tilde_path, render_run_code
from python_repl.manager import KernelManager
from python_repl.manager_models import (
    _SNAPSHOT_PROTECTION_MESSAGE,
    _SNAPSHOT_PROTECTION_REMINDER,
)
from python_repl_core.kernel_client import CellResult, KernelTimeoutInterruptError


class BuiltinConcurrencyAndAliasTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.ws = self.root / "ws"
        self.ws.mkdir()
        self.tools = create_builtin_tools(capture_dir=self.root / "captures")

    async def test_concurrent_edits_across_distinct_files(self) -> None:
        files = []
        for idx in range(12):
            f = self.ws / f"mod_{idx:02d}.py"
            f.write_text(f"VAL = {idx}\n", encoding="utf-8")
            files.append(f)
        await asyncio.gather(*[
            self.tools["edit"](str(f), f"VAL = {idx}", f"VAL = {(idx + 1) * 10}")
            for idx, f in enumerate(files)
        ])
        for idx, f in enumerate(files):
            self.assertEqual(f.read_text(encoding="utf-8"), f"VAL = {(idx + 1) * 10}\n")

    async def test_concurrent_edits_same_file_do_not_drop_changes(self) -> None:
        target = self.ws / "shared.txt"
        target.write_text("\n".join(f"item_{i} = 0" for i in range(8)) + "\n", encoding="utf-8")
        await asyncio.gather(*[
            self.tools["edit"](str(target), f"item_{i} = 0", f"item_{i} = 1")
            for i in range(8)
        ])
        lines = target.read_text(encoding="utf-8").splitlines()
        self.assertEqual(lines, [f"item_{i} = 1" for i in range(8)])

    async def test_concurrent_read_glob_grep_and_bash_isolation(self) -> None:
        for i in range(6):
            (self.ws / f"note_{i}.txt").write_text(f"line-{i}\nneedle_{i}\n", encoding="utf-8")
        reads = [self.tools["read"](str(self.ws / f"note_{i}.txt")) for i in range(6)]
        greps = [self.tools["grep"](f"needle_{i}", path=str(self.ws)) for i in range(6)]
        globs = [self.tools["glob"]("note_*.txt", path=str(self.ws)) for _ in range(3)]
        bashes = [self.tools["bash"](f"printf 'out-{i}'", workdir=str(self.ws)) for i in range(4)]

        results = await asyncio.gather(*reads, *greps, *globs, *bashes)
        for i in range(6):
            self.assertIn(f"needle_{i}", results[i]["text"])
        for i in range(6):
            self.assertEqual(len(results[6 + i]["matches"]), 1)
        for j in range(3):
            self.assertEqual(len(results[12 + j]["paths"]), 6)
        for k in range(4):
            self.assertEqual(results[15 + k]["stdout"]["text"], f"out-{k}")

    async def test_edit_alias_old_new_positional_and_keyword(self) -> None:
        f = self.ws / "a.txt"
        f.write_text("before\n", encoding="utf-8")
        res = await self.tools["edit"](path=str(f), old="before", new="after")
        self.assertEqual(res["applied"], 1)
        self.assertEqual(f.read_text(encoding="utf-8"), "after\n")

    async def test_edit_alias_edits_list_short_keys(self) -> None:
        f = self.ws / "b.txt"
        f.write_text("one\ntwo\n", encoding="utf-8")
        res = await self.tools["edit"](str(f), edits=[{"old": "one", "new": "ONE"}, {"old": "two", "new": "TWO"}])
        self.assertEqual(res["applied"], 2)
        self.assertEqual(f.read_text(encoding="utf-8"), "ONE\nTWO\n")

    async def test_edit_rejects_duplicate_old_and_old_string(self) -> None:
        f = self.ws / "c.txt"
        f.write_text("x\n", encoding="utf-8")
        with self.assertRaisesRegex(TypeError, "both 'old' and 'old_string'"):
            await self.tools["edit"](str(f), old="x", old_string="x", new="y")

    async def test_bash_alias_input_cwd_and_timeout_ms(self) -> None:
        res = await self.tools["bash"]("pwd && cat", input="stdin-ok", cwd=str(self.ws), timeout_ms=5000)
        self.assertEqual(res["exitCode"], 0)
        self.assertIn("stdin-ok", res["stdout"]["text"])
        self.assertIn(self.ws.name, res["stdout"]["text"])

    async def test_bash_rejects_duplicate_input_and_stdin(self) -> None:
        with self.assertRaisesRegex(TypeError, "both 'input' and 'stdin'"):
            await self.tools["bash"]("cat", input="a", stdin="b", workdir=str(self.ws))

    async def test_write_and_read_utf8_roundtrip(self) -> None:
        target = self.ws / "nested" / "cjk.txt"
        await self.tools["write"](str(target), "第一行\n第二行\n")
        loaded = await self.tools["read"](str(target), offset=2, limit=1)
        self.assertEqual(loaded["text"], "第二行")
        self.assertEqual(loaded["lines"][0]["number"], 2)


class DisplayAndHintRound3Tests(unittest.TestCase):
    def test_tilde_path_formats_home_and_root_and_preserves_external(self) -> None:
        home = Path.home()
        self.assertEqual(_tilde_path(str(home)), "~")
        self.assertEqual(_tilde_path(str(home / ".gemini" / "test.txt")), "~/.gemini/test.txt")
        self.assertEqual(_tilde_path("/opt/external/logs/out.txt"), "/opt/external/logs/out.txt")

    def test_render_overflow_index_over_summary_bytes_uses_tilde_capture_dir(self) -> None:
        home_dir = Path.home() / ".gemini" / "overflow" / "sess"
        files = [f"f_{i:03d}_{'x' * 60}_stdout.txt" for i in range(90)]
        self.assertGreater(len("\n".join(str(home_dir / f) for f in files).encode()), SUMMARY_BYTES)
        rendered = render_run_code({
            "status": "ok",
            "truncated": True,
            "overflow_index": {"directory": str(home_dir), "files": files},
        })
        self.assertIn("Capture directory: ~/.gemini/overflow/sess", rendered)
        self.assertNotIn(str(Path.home()), rendered)

    def test_render_snapshot_manifest_formats_tilde_path(self) -> None:
        manifest = str(Path.home() / ".gemini" / "snapshots" / "default.manifest.json")
        rendered = render_run_code({
            "status": "ok",
            "snapshot_skipped_count": 1,
            "snapshot_skipped_names": ["handle"],
            "snapshot_manifest": manifest,
        })
        self.assertIn("Snapshot manifest: ~/.gemini/snapshots/default.manifest.json", rendered)
        self.assertNotIn(str(Path.home()), rendered)

    def test_render_non_skill_type_error_omits_skills_describe(self) -> None:
        rendered = render_run_code({
            "status": "error",
            "error": {
                "ename": "TypeError",
                "evalue": "dumps() got an unexpected keyword argument 'bad'",
                "traceback": ['File "<cell-1>", line 1', "TypeError: dumps() got an unexpected keyword argument 'bad'"],
            },
        })
        self.assertNotIn("skills.describe", rendered)
        self.assertIn("inspect.signature", rendered)

    def test_render_skill_type_error_keeps_skills_describe_when_not_already_hinted(self) -> None:
        rendered = render_run_code({
            "status": "error",
            "error": {
                "ename": "TypeError",
                "evalue": "run() got an unexpected keyword argument 'bad'",
                "traceback": ['File "<cell-1>", line 1', "  skills.demo.run(bad=1)", "TypeError: ..."],
            },
        })
        self.assertIn("skills.describe", rendered)

    def test_render_suppresses_duplicate_generic_hint_after_signature_line(self) -> None:
        rendered = render_run_code({
            "status": "error",
            "error": {
                "ename": "TypeError",
                "evalue": "fn() got an unexpected keyword argument 'x'",
                "traceback": ['File "<cell-1>", line 1', "Signature: demo.fn(a, b)"],
            },
        })
        self.assertNotIn("Check signature with inspect.signature", rendered)

    def test_render_dict_attribute_error_suggests_subscript(self) -> None:
        rendered = render_run_code({
            "status": "error",
            "error": {
                "ename": "AttributeError",
                "evalue": "'dict' object has no attribute 'status'",
                "traceback": ['File "<cell-1>", line 1', "AttributeError: 'dict' object has no attribute 'status'"],
            },
        })
        self.assertIn("d['status']", rendered)
        self.assertNotIn("skills.describe", rendered)

    def test_render_non_skill_attribute_error_omits_skills_describe(self) -> None:
        rendered = render_run_code({
            "status": "error",
            "error": {
                "ename": "AttributeError",
                "evalue": "'list' object has no attribute 'append_all'",
                "traceback": ['File "<cell-1>", line 1', "AttributeError: 'list' object has no attribute 'append_all'"],
            },
        })
        self.assertIn("dir(<obj>)", rendered)
        self.assertNotIn("skills.describe", rendered)

    def test_render_unawaitable_type_error_warns_before_retry(self) -> None:
        rendered = render_run_code({
            "status": "error",
            "error": {
                "ename": "TypeError",
                "evalue": "object dict can't be used in 'await' expression",
                "traceback": ["TypeError: object dict can't be used in 'await' expression"],
            },
        })
        self.assertIn("evaluated the expression before attempting to await", rendered)

    def test_render_output_truncated_mentions_grep_and_read_offset(self) -> None:
        rendered = render_run_code({"status": "ok", "truncated": True, "overflow_files": ["/tmp/out_stdout.txt"]})
        self.assertIn("grep/read the saved file", rendered)
        self.assertIn("offset=1, limit=30", rendered)
        self.assertIn("[:2000]", rendered)

    def test_render_timeout_clamped_and_bash_timeout_notes(self) -> None:
        rendered = render_run_code({
            "status": "timeout",
            "timeout_seconds": 150.0,
            "timeout_clamped_from": 300.0,
            "interrupt_failed": True,
            "bash_timeout_note": True,
        })
        self.assertIn("clamped to 150s", rendered)
        self.assertIn("did not respond to interrupt", rendered)
        self.assertIn("bash(timeoutMs=...)", rendered)
        from python_repl.manager import _should_emit_bash_timeout_note
        self.assertTrue(_should_emit_bash_timeout_note("await bash('x', timeoutMs=150000)", None, 60.0))
        self.assertTrue(_should_emit_bash_timeout_note("await bash('x', timeoutMs=150000)", 60.0, 60.0))
        self.assertFalse(_should_emit_bash_timeout_note("await bash('x', timeoutMs=30000)", 60.0, 60.0))
        r90 = render_run_code({"status": "timeout", "timeout_seconds": 90.0, "bash_timeout_note": True})
        self.assertIn("90s cell limit", r90)


class BootstrapShadowHintUnitTests(unittest.TestCase):
    def test_file_not_found_redacted_and_tilde_hints(self) -> None:
        red = FileNotFoundError(2, "No such file", "/Users/[REDACTED:WORD]/out.txt")
        self.assertIn("[REDACTED:", bootstrap_module._path_or_shadow_hint(red, str(red)) or "")

        tilde = FileNotFoundError(2, "No such file", "~/missing.txt")
        self.assertIn("does not expand '~'", bootstrap_module._path_or_shadow_hint(tilde, str(tilde)) or "")

    def test_shadowed_module_attribute_error_hint(self) -> None:
        err = AttributeError("module 'glob' has no attribute 'paths'")
        hint = bootstrap_module._path_or_shadow_hint(err, str(err))
        self.assertIn("restore_binding('glob')", hint or "")

    def test_shadowed_callable_tool_in_cell_frame_emits_restore_binding_hint(self) -> None:
        import glob as stdlib_glob

        saved = dict(bootstrap_module._ORIGINAL_BINDINGS)
        self.addCleanup(lambda: (bootstrap_module._ORIGINAL_BINDINGS.clear(), bootstrap_module._ORIGINAL_BINDINGS.update(saved)))
        bootstrap_module._ORIGINAL_BINDINGS.update({"glob": object(), "read": object(), "repl": object()})

        for label, src, exc_type in (
            ("glob", "glob('*.py')\n", TypeError),
            ("read", "read('x')\n", TypeError),
            ("repl", "repl.vars()\n", AttributeError),
        ):
            with self.subTest(label=label):
                ns = {"glob": stdlib_glob, "read": "shadow-str", "repl": 42}
                filename = f"<cell-shadow-{label}>"
                bootstrap_module.linecache.cache[filename] = (len(src), None, [src], filename)
                self.addCleanup(bootstrap_module.linecache.cache.pop, filename, None)
                try:
                    exec(compile(src, filename, "exec"), ns)
                except exc_type as exc:
                    hint = bootstrap_module._path_or_shadow_hint(exc, str(exc))
                    self.assertIn(f"restore_binding({label!r})", hint or "")


class LiveKernelSessionStressTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls._tmp.name).resolve()
        cls.ws = cls.root / "ws"
        cls.ws.mkdir()

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    async def asyncSetUp(self) -> None:
        self.manager = KernelManager(
            data_dir=self.root / f"data_{self._testMethodName}",
            skill_roots=[],
            project_skill_roots=[Path(".agents") / "skills"],
            auto_snapshot=True,
        )
        self.addAsyncCleanup(self.manager.shutdown_all)

    async def test_shadowed_prebound_tools_recover_via_restore_binding(self) -> None:
        # Shadow all 6 callable prebound tools in one kernel and verify each hint + restoration.
        await self.manager.run_code("1", cwd=self.ws)
        for name, mod_call in (
            ("glob", "import glob\nawait glob('*.py')"),
            ("read", "import json as read\nawait read('a.txt')"),
            ("write", "write = 'str'\nawait write('a.txt', 'x')"),
            ("edit", "edit = 123\nawait edit('a.txt', 'x', 'y')"),
            ("bash", "bash = {}\nawait bash('echo ok')"),
            ("grep", "grep = []\nawait grep('x')"),
        ):
            with self.subTest(tool=name):
                err = await self.manager.run_code(mod_call, cwd=self.ws)
                self.assertEqual(err["status"], "error")
                tb = "\n".join(err["error"]["traceback"])
                self.assertIn(f"restore_binding({name!r})", tb)
                restored = await self.manager.run_code(f"await repl.restore_binding({name!r})\ncallable({name})", cwd=self.ws)
                self.assertEqual(restored["result"], "True")

    async def test_rapid_sequential_cells_and_kernel_restart_preserve_state(self) -> None:
        for i in range(15):
            r = await self.manager.run_code(f"acc = globals().get('acc', 0) + {i}\nacc", cwd=self.ws)
            self.assertEqual(r["status"], "ok")
        self.assertEqual(r["result"], str(sum(range(15))))

        restarted = await self.manager.kernel_state("restart")
        self.assertEqual(restarted["status"], "ok")
        after = await self.manager.run_code("acc", cwd=self.ws)
        self.assertEqual(after["result"], str(sum(range(15))))

    async def test_multi_session_isolation_keeps_vars_cwd_and_overflow_separate(self) -> None:
        ws_a = self.root / "ws_a"
        ws_b = self.root / "ws_b"
        ws_a.mkdir(exist_ok=True)
        ws_b.mkdir(exist_ok=True)

        await self.manager.run_code("secret = 'alpha'", kernel="sess-a", cwd=ws_a)
        await self.manager.run_code("secret = 'beta'", kernel="sess-b", cwd=ws_b)

        a_check = await self.manager.run_code("(secret, Path.cwd().name)", kernel="sess-a")
        b_check = await self.manager.run_code("(secret, Path.cwd().name)", kernel="sess-b")
        self.assertEqual(a_check["result"], "('alpha', 'ws_a')")
        self.assertEqual(b_check["result"], "('beta', 'ws_b')")

        ov_a = await self.manager.run_code("print('A' * 9000)", kernel="sess-a")
        ov_b = await self.manager.run_code("print('B' * 9000)", kernel="sess-b")
        self.assertNotEqual(ov_a["overflow_files"], ov_b["overflow_files"])

    async def test_dynamic_cwd_switch_discovers_multiple_repos_and_keeps_existing_state(self) -> None:
        repo1 = self.root / "repo1"
        repo2 = self.root / "repo2"
        for idx, repo in enumerate((repo1, repo2), 1):
            (repo / ".git").mkdir(parents=True)
            sk = repo / ".agents" / "skills" / f"r{idx}-tool"
            (sk / "src" / f"r{idx}_tool").mkdir(parents=True)
            (sk / "SKILL.md").write_text(f"---\nname: r{idx}-tool\ndescription: R{idx}\n---\n# r{idx}\n", encoding="utf-8")
            (sk / "src" / f"r{idx}_tool" / "__init__.py").write_text(f"TAG = 'repo-{idx}'\n", encoding="utf-8")

        neutral = self.root / "neutral"
        neutral.mkdir(exist_ok=True)
        await self.manager.run_code("keep = 42", cwd=neutral)

        one = await self.manager.run_code("(keep, skills.r1_tool.TAG)", cwd=repo1)
        self.assertEqual(one["result"], "(42, 'repo-1')")
        two = await self.manager.run_code("(keep, skills.r1_tool.TAG, skills.r2_tool.TAG)", cwd=repo2)
        self.assertEqual(two["result"], "(42, 'repo-1', 'repo-2')")

    async def test_snapshot_protected_emits_full_once_then_reminder_until_restored(self) -> None:
        mod = self.ws / "live_dep.py"
        mod.write_text("class Item:\n    v = 9\n", encoding="utf-8")
        await self.manager.run_code("from live_dep import Item\nobj = Item()\ncounter = 1", cwd=self.ws)
        await self.manager.shutdown_all()
        mod.unlink()

        first = await self.manager.run_code("counter", cwd=self.ws)
        self.assertEqual(first["snapshot_warning"], _SNAPSHOT_PROTECTION_MESSAGE)
        for _ in range(3):
            nxt = await self.manager.run_code("counter + 1", cwd=self.ws)
            self.assertEqual(nxt["snapshot_warning"], _SNAPSHOT_PROTECTION_REMINDER)
        for _ in range(19):
            quiet = await self.manager.run_code("counter + 1", cwd=self.ws)
            self.assertNotIn("snapshot_warning", quiet)
        periodic = await self.manager.run_code("counter + 1", cwd=self.ws)
        self.assertEqual(periodic["snapshot_warning"], _SNAPSHOT_PROTECTION_REMINDER)

        mod.write_text("class Item:\n    v = 9\n", encoding="utf-8")
        restored = await self.manager.kernel_state("restore")
        self.assertEqual(restored["status"], "ok")
        clean = await self.manager.run_code("(counter, obj.v)", cwd=self.ws)
        self.assertEqual(clean["result"], "(1, 9)")
        self.assertNotIn("snapshot_warning", clean)

    async def test_interrupt_timeout_fault_reaps_pid_records_history_and_recovers(self) -> None:
        await self.manager.run_code("persisted = 77", cwd=self.ws)
        managed = self.manager._kernels["default"]
        pid = managed.client._proc.pid if managed.client._proc else None
        self.assertIsNotNone(pid)

        async def _timeout_interrupt_fail(code: str, *, timeout_s: float = 60.0) -> CellResult:
            await managed.client.shutdown()
            raise KernelTimeoutInterruptError(f"Cell timed out after {timeout_s}s and failed to interrupt")

        with patch.object(managed.client, "execute", side_effect=_timeout_interrupt_fail):
            timed = await self.manager.run_code("import time; time.sleep(99)", timeout_seconds=0.5, cwd=self.ws)

        self.assertEqual(timed["status"], "timeout")
        self.assertTrue(timed["interrupt_failed"])
        self.assertTrue(timed["kernel_recycled"])
        self.assertFalse(managed.client.alive)
        if pid is not None:
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)

        history = await self.manager.kernel_state("history")
        self.assertEqual(history["history"][0]["status"], "timeout")

        recovered = await self.manager.run_code("persisted + 3", cwd=self.ws)
        self.assertEqual(recovered["status"], "ok")
        self.assertEqual(recovered["result"], "80")

    async def test_cancelled_run_code_does_not_poison_subsequent_calls(self) -> None:
        await self.manager.run_code("base = 10", cwd=self.ws)
        running = asyncio.create_task(self.manager.run_code("import asyncio\nawait asyncio.sleep(5)", cwd=self.ws))
        await asyncio.sleep(0.15)
        running.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await running
        after = await self.manager.run_code("base + 5", cwd=self.ws)
        self.assertEqual(after["status"], "ok")
        self.assertEqual(after["result"], "15")


if __name__ == "__main__":
    unittest.main()
