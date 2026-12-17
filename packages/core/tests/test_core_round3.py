"""Round 3 stability, fault-injection, and boundary tests for python-repl-core."""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from python_repl_core.kernel_client import (
    CellResult,
    KernelClient,
    KernelProtocolError,
    KernelTimeoutInterruptError,
)
from python_repl_core.output_budget import bound_text, compact_text
from python_repl_core.skill_discovery import discover_python_skills, find_repo_root
from python_repl_core.skills_runtime import _SkillsNamespace


class OutputBudgetRound3Tests(unittest.TestCase):
    def test_compact_text_bounds_utf8_and_normalizes_non_str(self) -> None:
        self.assertEqual(compact_text(123, 10), "<invalid text>")
        self.assertEqual(compact_text("a\nb\tc", 20), "a b c")
        cjk = "测试" * 20
        bounded = compact_text(cjk, 16)
        self.assertTrue(bounded.endswith("…"))
        self.assertLessEqual(len(bounded.encode("utf-8")), 16)

    def test_bound_text_exact_threshold_and_overflow_spill(self) -> None:
        exact = bound_text("abcde", max_chars=5)
        self.assertFalse(exact.truncated)
        self.assertIsNone(exact.overflow_path)
        self.assertEqual(exact.text, "abcde")

        unlimited = bound_text("abcde" * 100, max_chars=0)
        self.assertFalse(unlimited.truncated)
        self.assertEqual(unlimited.total_chars, 500)

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "spill"
            raw = ("HEAD-" + "x" * 1000) + ("y" * 1000 + "-TAIL")
            spilled = bound_text(raw, max_chars=400, overflow_dir=out_dir, overflow_name="chan.txt")
            self.assertTrue(spilled.truncated)
            self.assertEqual(spilled.total_chars, len(raw))
            self.assertIsNotNone(spilled.overflow_path)
            saved = Path(spilled.overflow_path or "")
            self.assertTrue(saved.is_file())
            self.assertEqual(saved.read_text(encoding="utf-8"), raw)
            self.assertTrue(spilled.text.startswith("HEAD-"))
            self.assertTrue(spilled.text.endswith("-TAIL"))
            self.assertIn("chars omitted out of", spilled.text)

        no_dir = bound_text("z" * 600, max_chars=300, overflow_dir=None)
        self.assertTrue(no_dir.truncated)
        self.assertIsNone(no_dir.overflow_path)
        self.assertNotIn("full output saved to", no_dir.text)


class SkillDiscoveryAndRuntimeRound3Tests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def _make_skill(self, parent: Path, folder: str, mod_name: str, *, code: str = "OK = True\n", doc: str | None = None) -> Path:
        skill = parent / folder
        (skill / "src" / mod_name).mkdir(parents=True, exist_ok=True)
        (skill / "src" / mod_name / "__init__.py").write_text(code, encoding="utf-8")
        (skill / "SKILL.md").write_text(
            doc if doc is not None else f"---\nname: {folder}\ndescription: Fixture {folder}\n---\n# {folder}\n",
            encoding="utf-8",
        )
        return skill

    def test_find_repo_root_walks_up_and_falls_back_when_no_git(self) -> None:
        nested = self.root / "plain" / "a" / "b"
        nested.mkdir(parents=True)
        self.assertEqual(find_repo_root(nested), nested)

        repo = self.root / "repo"
        (repo / ".git").mkdir(parents=True)
        deep = repo / "pkg" / "sub"
        deep.mkdir(parents=True)
        self.assertEqual(find_repo_root(deep), repo)

    def test_discovery_deduplicates_symlinks_and_skips_keyword_names(self) -> None:
        skills_root = self.root / "skills"
        real_skill = self._make_skill(skills_root, "alpha-tool", "alpha_tool")
        (skills_root / "for").mkdir(parents=True)
        (skills_root / "for" / "SKILL.md").write_text("---\nname: class\n---\n", encoding="utf-8")
        (skills_root / "alias-alpha").symlink_to(real_skill)

        found = discover_python_skills(skill_roots=[skills_root])
        self.assertEqual([entry.import_name for entry in found], ["alpha_tool"])

    def test_discovery_records_malformed_frontmatter_without_dropping_skill(self) -> None:
        skills_root = self.root / "skills"
        self._make_skill(skills_root, "bad-doc", "bad_doc", doc="---\nunclosed\n")
        found = discover_python_skills(skill_roots=[skills_root])
        self.assertEqual(len(found), 1)
        self.assertIsNotNone(found[0].document_error)

    def test_add_entries_overwrite_false_preserves_existing_and_flags_new_conflicts(self) -> None:
        s1 = self._make_skill(self.root / "r1", "one-tool", "one_tool")
        s2 = self._make_skill(self.root / "r2", "dup-tool", "dup_tool")
        s3 = self._make_skill(self.root / "r3", "dup-tool", "dup_tool")
        ns = _SkillsNamespace()
        ns._register_all([
            {
                "name": "one-tool",
                "import_name": "one_tool",
                "description": "orig",
                "directory": str(s1),
                "source_root": str(s1 / "src"),
                "is_project": False,
            }
        ])
        added = ns._add_entries(
            [
                {
                    "name": "one-tool",
                    "import_name": "one_tool",
                    "description": "replacement",
                    "directory": str(s1),
                    "source_root": str(s1 / "src"),
                    "is_project": True,
                },
                {
                    "name": "dup-tool",
                    "import_name": "dup_tool",
                    "description": "d1",
                    "directory": str(s2),
                    "source_root": str(s2 / "src"),
                    "is_project": False,
                },
                {
                    "name": "dup-tool",
                    "import_name": "dup_tool",
                    "description": "d2",
                    "directory": str(s3),
                    "source_root": str(s3 / "src"),
                    "is_project": False,
                },
            ],
            overwrite=False,
        )
        self.assertEqual(added, [])
        self.assertEqual(ns._entries["one_tool"]["description"], "orig")
        self.assertIn("dup_tool", ns._conflicts)

    def test_register_and_bind_missing_does_not_emit_retry_and_handles_multiple_repos(self) -> None:
        events: list[tuple[str, str | None]] = []
        repo_a = self.root / "repo-a"
        repo_b = self.root / "repo-b"
        (repo_a / ".git").mkdir(parents=True)
        (repo_b / ".git").mkdir(parents=True)
        self._make_skill(repo_a / ".agents" / "skills", "skill-a", "skill_a", code="TAG = 'A'\n")
        self._make_skill(repo_b / ".agents" / "skills", "skill-b", "skill_b", code="TAG = 'B'\n")

        orig_cwd = Path.cwd()
        self.addCleanup(os.chdir, orig_cwd)
        os.chdir(self.root)

        ns = _SkillsNamespace(
            on_retry=lambda k, err: events.append((k, err)),
            project_roots=[Path(".agents") / "skills"],
        )
        ns._register_all([])
        os.chdir(repo_a)
        self.assertEqual([r["name"] for r in asyncio.run(ns.list())], ["skill-a"])
        os.chdir(repo_b)
        self.assertEqual(sorted(r["name"] for r in asyncio.run(ns.list())), ["skill-a", "skill-b"])
        self.assertEqual(ns.skill_a.TAG, "A")
        self.assertEqual(ns.skill_b.TAG, "B")
        self.assertEqual(events, [])

    def test_empty_project_roots_disables_dynamic_chdir_discovery(self) -> None:
        repo = self.root / "repo-ignored"
        (repo / ".git").mkdir(parents=True)
        self._make_skill(repo / ".agents" / "skills", "ignored-skill", "ignored_skill")
        orig_cwd = Path.cwd()
        self.addCleanup(os.chdir, orig_cwd)
        os.chdir(self.root)
        ns = _SkillsNamespace(project_roots=[])
        os.chdir(repo)
        self.assertEqual(asyncio.run(ns.list()), [])

    def test_ensure_unknown_and_document_error_return_failed_dicts(self) -> None:
        skill = self._make_skill(self.root / "skills", "bad-doc2", "bad_doc2")
        ns = _SkillsNamespace()
        ns._register_all([
            {
                "name": "bad-doc2",
                "import_name": "bad_doc2",
                "description": "",
                "directory": str(skill),
                "source_root": str(skill / "src"),
                "is_project": False,
                "document_error": "invalid frontmatter",
            }
        ])
        unknown = asyncio.run(ns.ensure("never-heard"))
        self.assertEqual(unknown["status"], "failed")
        self.assertIn("Unknown skill", unknown["reason"])

        broken = asyncio.run(ns.ensure("bad-doc2"))
        self.assertEqual(broken["status"], "failed")
        self.assertIn("invalid frontmatter", broken["reason"])

    def test_reload_evicts_submodules_and_updates_loaded_tree(self) -> None:
        skill = self._make_skill(self.root / "skills", "rel-tool", "rel_tool", code="from .sub import VAL\n")
        (skill / "src" / "rel_tool" / "sub.py").write_text("VAL = 1\n", encoding="utf-8")
        ns = _SkillsNamespace()
        ns._register_all([
            {
                "name": "rel-tool",
                "import_name": "rel_tool",
                "description": "reloadable",
                "directory": str(skill),
                "source_root": str(skill / "src"),
                "is_project": False,
            }
        ])
        asyncio.run(ns._prepare_all())
        ns._bind_all()
        self.assertEqual(ns.rel_tool.VAL, 1)

        (skill / "src" / "rel_tool" / "sub.py").write_text("VAL = 2\n", encoding="utf-8")
        res = asyncio.run(ns.reload("rel-tool"))
        self.assertEqual(res["status"], "reloaded")
        self.assertIn("rel_tool.sub", res["reloaded_modules"])
        self.assertEqual(ns.rel_tool.VAL, 2)


class KernelClientProtocolRound3Tests(unittest.IsolatedAsyncioTestCase):
    async def test_interrupt_timeout_raises_dedicated_error_and_reaps_child_process(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            vendor = root / "vendor"
            (vendor / "rlm").mkdir(parents=True)
            (vendor / "rlm" / "__init__.py").write_text("", encoding="utf-8")
            (vendor / "rlm" / "repl.py").write_text(
                "import json, signal, sys, time\n"
                "signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
                "print(json.dumps({'event': 'ready', 'protocol': 3, 'python': '3.14'}), flush=True)\n"
                "for raw in sys.stdin:\n"
                "    req = json.loads(raw)\n"
                "    t = req.get('type')\n"
                "    if t == 'execute':\n"
                "        if req['code'] == 'hang':\n"
                "            time.sleep(30)\n"
                "        else:\n"
                "            print(json.dumps({'event': 'result', 'id': req['id'], 'text': 'ok'}), flush=True)\n"
                "            print(json.dumps({'event': 'done', 'id': req['id'], 'status': 'ok'}), flush=True)\n",
                encoding="utf-8",
            )
            compat = root / "compat"
            compat.mkdir()

            client = KernelClient(python_exe=sys.executable, vendor_dir=vendor, compat_dir=compat)
            await client.start()
            proc = client._proc
            self.assertIsNotNone(proc)
            assert proc is not None

            ok = await client.execute("quick", timeout_s=5.0)
            self.assertEqual(ok.status, "ok")
            self.assertEqual(ok.result, "ok")

            orig_wait_for = asyncio.wait_for

            async def fast_interrupt_timeout(awaitable, timeout):
                # Shorten only the 5s interrupt grace window so the fault-injection test finishes in <0.2s.
                return await orig_wait_for(awaitable, timeout=0.08 if timeout == 5.0 else timeout)

            with patch("python_repl_core.kernel_client.asyncio.wait_for", side_effect=fast_interrupt_timeout):
                with self.assertRaises(KernelTimeoutInterruptError) as ctx:
                    await client.execute("hang", timeout_s=0.05)

            self.assertIsInstance(ctx.exception, KernelProtocolError)
            self.assertIn("failed to interrupt", str(ctx.exception))
            self.assertFalse(client.alive)
            self.assertIsNotNone(proc.returncode)

    async def test_client_handles_utf8_cjk_output_and_clean_shutdown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            vendor = root / "vendor"
            (vendor / "rlm").mkdir(parents=True)
            (vendor / "rlm" / "__init__.py").write_text("", encoding="utf-8")
            (vendor / "rlm" / "repl.py").write_text(
                "import json, sys\n"
                "print(json.dumps({'event': 'ready', 'protocol': 3, 'python': '3.14'}), flush=True)\n"
                "for raw in sys.stdin:\n"
                "    req = json.loads(raw)\n"
                "    t = req.get('type')\n"
                "    if t == 'execute':\n"
                "        print(json.dumps({'event': 'stdout', 'id': req['id'], 'text': '你好-αβγ\\n'}), flush=True)\n"
                "        print(json.dumps({'event': 'result', 'id': req['id'], 'text': repr(req['code'])}), flush=True)\n"
                "        print(json.dumps({'event': 'done', 'id': req['id'], 'status': 'ok'}), flush=True)\n",
                encoding="utf-8",
            )
            compat = root / "compat"
            compat.mkdir()
            client = KernelClient(python_exe=sys.executable, vendor_dir=vendor, compat_dir=compat)
            await client.start()
            for idx in range(5):
                res: CellResult = await client.execute(f"cell-{idx}-数据")
                self.assertEqual(res.status, "ok")
                self.assertEqual(res.stdout, "你好-αβγ\n")
                self.assertEqual(res.result, repr(f"cell-{idx}-数据"))
            await client.shutdown()
            self.assertFalse(client.alive)

    async def test_execute_when_stopped_mid_queue_raises_protocol_error(self) -> None:
        client = KernelClient(python_exe=sys.executable, vendor_dir=Path(), compat_dir=Path())
        client._proc = object()  # type: ignore[assignment]
        client.alive = True
        await client._exec_lock.acquire()
        task = asyncio.create_task(client.execute("1 + 1"))
        await asyncio.sleep(0.02)
        client.alive = False
        client._exec_lock.release()
        with self.assertRaisesRegex(KernelProtocolError, "Kernel stopped"):
            await task

    async def test_kernel_timeout_interrupt_error_inherits_kernel_protocol_error(self) -> None:
        err = KernelTimeoutInterruptError("timed out")
        self.assertIsInstance(err, KernelProtocolError)
        self.assertIsInstance(err, RuntimeError)

    async def test_request_serializes_behind_exec_lock_and_fails_fast_when_dead(self) -> None:
        client = KernelClient(python_exe=sys.executable, vendor_dir=Path(), compat_dir=Path())
        client.alive = False
        with self.assertRaisesRegex(KernelProtocolError, "Kernel is not running"):
            await client.list_names()

        client._started = True
        with self.assertRaisesRegex(KernelProtocolError, "Kernel is not running"):
            await client.execute("1 + 1")

        # Verify _request waits on _exec_lock rather than racing an in-flight cell.
        client.alive = True
        await client._exec_lock.acquire()
        req_task = asyncio.create_task(client.list_names())
        await asyncio.sleep(0.02)
        self.assertFalse(req_task.done())
        client.alive = False
        client._exec_lock.release()
        with self.assertRaisesRegex(KernelProtocolError, "Kernel is not running"):
            await req_task

    async def test_raw_fd_and_null_id_output_routes_only_to_user_cells(self) -> None:
        core_root = Path(__file__).resolve().parents[1]
        client = KernelClient(
            python_exe=sys.executable,
            vendor_dir=core_root / "vendor" / "prime",
            compat_dir=core_root / "src" / "python_repl_core" / "compat",
        )
        await client.start()
        try:
            user_res = await client.execute(
                "import os, sys\n"
                "os.write(1, b'raw-out\\n')\n"
                "sys.stdout.buffer.write(b'buf-out\\n')\n"
                "os.write(2, b'raw-err\\n')\n"
                "123"
            )
            self.assertEqual(user_res.status, "ok")
            self.assertIn("raw-out\n", user_res.stdout)
            self.assertIn("buf-out\n", user_res.stdout)
            self.assertIn("raw-err\n", user_res.stderr)
            self.assertEqual(user_res.result, "123")

            # runtime_bootstrap=True control cells must not absorb id:None raw fd writes.
            ctrl_res = await client.execute(
                "import os\nos.write(1, b'stray-raw\\n')\nprint('tagged-ctrl')",
                runtime_bootstrap=True,
            )
            self.assertEqual(ctrl_res.status, "ok")
            self.assertEqual(ctrl_res.stdout, "tagged-ctrl\n")
            self.assertNotIn("stray-raw", ctrl_res.stdout)

            # host_request_sync must unblock cleanly with host-unsupported error envelope.
            host_res = await client.execute(
                "import rlm.repl as _r\n_r.host_request_sync({'op': 'ping'})"
            )
            self.assertEqual(host_res.status, "ok")
            self.assertIn("not supported", host_res.result or "")
        finally:
            await client.shutdown()


if __name__ == "__main__":
    unittest.main()
