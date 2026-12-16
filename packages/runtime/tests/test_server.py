"""End-to-end tests for agy-python-repl and python-repl-core."""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from python_repl.manager import KernelManager
from agy_adapter.session_routing import SERVER_NAME, resolve_execution_context


class AgyPythonReplTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.skill_root = self.tmp_dir / "skills"
        demo_skill = self.skill_root / "demo-math"
        (demo_skill / "src" / "demo_math").mkdir(parents=True)
        (demo_skill / "SKILL.md").write_text(
            "---\nname: demo-math\ndescription: Demo math helper\n---\n# Demo Math\nUse add(a, b).\n",
            encoding="utf-8",
        )
        (demo_skill / "src" / "demo_math" / "__init__.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n",
            encoding="utf-8",
        )

        self.manager = KernelManager(
            data_dir=self.tmp_dir / "data",
            skill_roots=[self.skill_root],
            project_skill_roots=[],
            max_output_chars=400,
        )

    async def asyncTearDown(self) -> None:
        await self.manager.shutdown_all()
        self._tmp.cleanup()

    async def test_state_persists_and_top_level_await_works(self) -> None:
        r1 = await self.manager.run_code("import asyncio\nawait asyncio.sleep(0)\nx = 40 + 2")
        self.assertEqual(r1["status"], "ok")

        r2 = await self.manager.run_code("x * 2")
        self.assertEqual(r2["status"], "ok")
        self.assertEqual(r2["result"], "84")

    async def test_shared_workbench_contract_survives_restart(self) -> None:
        contract = Path(__file__).resolve().parents[3] / "packages" / "core" / "tests" / "workbench_contract.py"

        async def run(source):
            result = await self.manager.run_code(source, cwd=self.tmp_dir)
            self.assertEqual(result["status"], "ok", result.get("error"))

        await run(contract.read_text(encoding="utf-8"))
        await run("copy_id, copied_count, copied_rows = await check_before_restart(repl, plain_legacy_receipt=False)")
        self.assertEqual((await self.manager.kernel_state("restart"))["status"], "ok")
        await run("await check_after_restart(repl, copy_id, copied_count, copied_rows)")

    async def test_named_kernels_are_isolated(self) -> None:
        await self.manager.run_code("secret = 'alpha'", kernel="k1")
        r = await self.manager.run_code("'secret' in globals()", kernel="k2")
        self.assertEqual(r["result"], "False")

    async def test_skills_namespace_and_import_guard(self) -> None:
        r_list = await self.manager.run_code(
            "any(skill['import_name'] == 'demo_math' for skill in await skills.list())"
        )
        self.assertEqual(r_list["status"], "ok")
        self.assertEqual(r_list["result"], "True")

        r_call = await self.manager.run_code("from skills import demo_math\ndemo_math.add(19, 23)")
        self.assertEqual(r_call["status"], "ok")
        self.assertEqual(r_call["result"], "42")

    async def test_output_budget_spills_overflow_to_disk(self) -> None:
        r = await self.manager.run_code("print('A' * 1000)")
        self.assertEqual(r["status"], "ok")
        self.assertTrue(r["truncated"])
        self.assertEqual(len(r["overflow_files"]), 1)
        overflow_path = Path(r["overflow_files"][0])
        self.assertTrue(overflow_path.is_file())
        self.assertEqual(len(overflow_path.read_text(encoding="utf-8").strip()), 1000)

    async def test_snapshot_reset_and_restore (self) -> None:
        await self.manager.run_code("payload = {'count': 7}")
        snap = await self.manager.kernel_state("snapshot", kernel="default")
        self.assertEqual(snap["status"], "ok")

        # Mutate state, then restore from the saved snapshot.
        await self.manager.run_code("payload = {'count': 99}")
        restored = await self.manager.kernel_state("restore", kernel="default")
        self.assertEqual(restored["status"], "ok")

        # Reset clears both the live kernel and its persisted snapshot.
        await self.manager.kernel_state("reset", kernel="default")
        r_missing = await self.manager.run_code("'payload' in globals()", kernel="default")
        self.assertEqual(r_missing["result"], "False")

    async def test_auto_snapshot_and_auto_restore_across_manager_restart(self) -> None:
        session_id = "conv-1234"
        await self.manager.run_code("state_val = {'step': 99}", kernel=session_id)
        await self.manager.shutdown_all()

        fresh_manager = KernelManager(
            data_dir=self.tmp_dir / "data",
            skill_roots=[self.skill_root],
            project_skill_roots=[],
            max_output_chars=400,
        )
        try:
            res = await fresh_manager.run_code("state_val['step'] + 1", kernel=session_id)
            self.assertEqual(res["status"], "ok")
            self.assertEqual(res["result"], "100")
            self.assertIn("restored", res)
            self.assertTrue(res["restored"]["restored"])
            self.assertIn("state_val", res["restored"]["saved_names"])
        finally:
            await fresh_manager.shutdown_all()

    async def test_timeout_returns_timeout_result_without_cancelled_error(self) -> None:
        import time
        from python_repl.display import render_run_code
        from python_repl.protocol.mcp_server import mcp

        run_tool = next(tool for tool in await mcp.list_tools() if tool.name == "run")
        self.assertIn("timeout_seconds", run_tool.description or "")
        to_prop = run_tool.inputSchema["properties"]["timeout_seconds"]
        self.assertEqual(to_prop["default"], 60.0)
        self.assertIn("60", to_prop.get("description", ""))

        started = time.monotonic()
        r = await self.manager.run_code("import asyncio\nawait asyncio.sleep(10)", timeout_seconds=0.05)
        elapsed = time.monotonic() - started
        self.assertEqual(r["status"], "timeout")
        self.assertEqual(r["timeout_seconds"], 0.05)
        self.assertIn("0.05s cell limit", render_run_code(r))
        self.assertIn("timeout_seconds", render_run_code(r))
        self.assertIn("`run`", render_run_code(r))
        self.assertLess(elapsed, 2.0)
        from unittest.mock import AsyncMock, patch
        import python_repl.protocol.mcp_server as srv
        with patch.object(srv._default_server, "resolve_context", return_value=("default", Path("."))):
            with patch.object(srv._default_server.manager, "run_code", new=AsyncMock(return_value={"status": "timeout", "timeout_seconds": 150.0})) as mock_run:
                clamped = await srv._default_server.run_code("1+1", timeout_seconds=180.0)
        self.assertEqual(mock_run.await_args.kwargs["timeout_seconds"], 150.0)
        self.assertEqual(clamped.structuredContent["timeout_clamped_from"], 180.0)
        self.assertIn("clamped to 150s", clamped.content[0].text)
        self.assertIn("background monitor", clamped.content[0].text)
        rendered_bash_to = render_run_code(
            {"status": "timeout", "timeout_seconds": 60.0, "bash_timeout_note": True}
        )
        self.assertIn("bash(timeoutMs=...)", rendered_bash_to)
        self.assertIn("60s default cell limit", rendered_bash_to)

    async def test_concurrent_first_cells_preserve_both_variables(self) -> None:
        import asyncio
        r1, r2 = await asyncio.gather(
            self.manager.run_code("x = 1", kernel="conv-race"),
            self.manager.run_code("y = 2", kernel="conv-race"),
        )
        self.assertEqual(r1["status"], "ok")
        self.assertEqual(r2["status"], "ok")
        r3 = await self.manager.run_code("x + y", kernel="conv-race")
        self.assertEqual(r3["result"], "3")

    async def test_kernel_state_list_is_scoped_to_session(self) -> None:
        await self.manager.run_code("a = 1", kernel="conv-a")
        await self.manager.run_code("b = 2", kernel="conv-b")
        listed = await self.manager.kernel_state("list", kernel="conv-a")
        active_names = [k["name"] for k in listed["active_kernels"]]
        self.assertEqual(active_names, ["conv-a"])
        self.assertEqual(listed["saved_snapshots"], ["conv-a"])

    def run_hook(self, event: str, payload: dict) -> dict:
        root = Path(__file__).resolve().parents[3] / "adapters" / "agy"
        group = json.loads((root / "hooks.json").read_text())["agy-python-repl-session"][event][0]
        handler = group["hooks"][0] if event in ("PreToolUse", "PostToolUse") else group
        env = {**os.environ, "HOME": str(self.tmp_dir), "PLUGIN_DATA": str(self.tmp_dir / "hook_data"),
               "PATH": os.pathsep.join((str(Path(sys.executable).parent), os.defpath))}
        result = subprocess.run(shlex.split(handler["command"]), cwd=root, input=json.dumps(payload),
                                env=env, text=True, capture_output=True, check=True, timeout=handler["timeout"])
        return json.loads(result.stdout)

    def resolve_hook_call(self, tool, args):
        data = self.tmp_dir / "hook_data"
        return resolve_execution_context(data, tool, args, managed=True)

    def test_hook_matcher_selects_the_repl_and_deferred_dispatch(self) -> None:
        config = Path(__file__).resolve().parents[3] / "adapters" / "agy" / "hooks.json"
        group = json.loads(config.read_text(encoding="utf-8"))["agy-python-repl-session"]["PreToolUse"][0]
        matcher = re.compile(group["matcher"])
        for name in (
            f"mcp_{SERVER_NAME}_run",
            f"mcp_{SERVER_NAME}_kernel_state",
            "call_mcp_tool",
        ):
            self.assertIsNotNone(matcher.search(name), name)
        for name in (
            "mcp_agy-python-repl_agy-python-repl_run_code",
            "mcp_agy-python-repl_agy-python-repl_kernel_state",
            "mcp_agy-python-repl_conversation_run_code",
            "mcp_agy-python-repl_conversation_kernel_state",
            "mcp_other_run",
            "run",
            "run_command",
            "other_call_mcp_tool",
        ):
            self.assertIsNone(matcher.search(name), name)

    def test_session_binding_for_direct_and_deferred_repl_tools(self) -> None:
        server = SERVER_NAME
        workspace = str(self.tmp_dir / "workspace")
        for tool, original in (("run", {"code": "1 + 1"}), ("kernel_state", {"action": "vars"}),
                               ("kernel_state", {"action": "restart"})):
            direct = f"mcp_{server}_{tool}"
            calls = (
                {"id": f"direct-{tool}", "name": direct, "args": original},
                {
                    "id": f"deferred-{tool}",
                    "name": "call_mcp_tool",
                    "args": {"ServerName": server, "ToolName": tool, "Arguments": original},
                },
            )
            for call in calls:
                with self.subTest(tool=tool, form=call["name"]):
                    result = self.run_hook("PreToolUse", {
                        "conversationId": "conv-abc", "workspacePaths": [workspace], "toolCall": call,
                    })
                    self.assertEqual(result, {"decision": "allow"})
                    self.assertEqual(self.resolve_hook_call(tool, original)[1], Path(workspace))
                    post = self.run_hook("PostToolUse", {
                        "conversationId": "conv-abc", "workspacePaths": [workspace], "toolCall": call,
                    })
                    self.assertEqual(post, {})

    def test_session_binding_preserves_explicit_args_without_overwrite(self) -> None:
        for idx, cwd in enumerate(("/workspace/data", "/workspace/other")):
            with self.subTest(cwd=cwd):
                call = {
                    "id": f"explicit-{idx}",
                    "name": f"mcp_{SERVER_NAME}_run",
                    "args": {"code": "2 + 2", "cwd": cwd},
                }
                result = self.run_hook("PreToolUse", {
                    "conversationId": "conv-abc", "cwd": "/workspace", "toolCall": call,
                })
                self.assertEqual(result, {"decision": "allow"})
                self.assertEqual(self.resolve_hook_call("run", call["args"])[1], Path(cwd))
                self.assertEqual(self.run_hook("PostToolUse", {"conversationId": "conv-abc", "toolCall": call}), {})

    def test_server_defaults_fastmcp_log_level_to_warning(self) -> None:
        import importlib
        from unittest.mock import patch
        import python_repl.protocol.mcp_server as server_mod
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AGY_REPL_LOG_LEVEL", None)
            importlib.reload(server_mod)
            self.assertEqual(server_mod.mcp.settings.log_level, "WARNING")
        with patch.dict(os.environ, {"AGY_REPL_LOG_LEVEL": "info"}, clear=False):
            importlib.reload(server_mod)
            self.assertEqual(server_mod.mcp.settings.log_level, "INFO")
        importlib.reload(server_mod)

    def test_other_mcp_tools_keep_their_original_arguments(self) -> None:
        server = SERVER_NAME
        for call in (
            {"name": "run", "args": {}},
            {"name": "mcp_other_plugin_run", "args": {}},
            {"name": "call_mcp_tool", "args": {"ServerName": f"other-{server}", "ToolName": "run"}},
            {"name": "call_mcp_tool", "args": {"ServerName": server, "ToolName": "open_kernel_panel"}},
        ):
            with self.subTest(call=call):
                result = self.run_hook("PreToolUse", {"conversationId": "conv-abc", "toolCall": call})
                self.assertEqual(result, {"decision": "allow"})

    def test_source_review_guidance_reaches_new_and_open_conversations_once(self) -> None:
        def invocation(conversation, number, steps, prompt):
            return self.run_hook("PreInvocation", {"conversationId": conversation, "invocationNum": number,
                                 "initialNumSteps": steps, "lastUserInput": prompt})

        start = self.run_hook("SessionStart", {"conversationId": "new-review"})
        msg = start["injectSteps"][0]["systemMessage"]["systemMessage"]
        for word in (f"mcp_{SERVER_NAME}_run", f"mcp_{SERVER_NAME}_kernel_state",
                     f"ServerName={SERVER_NAME}", "ToolName='run'|'kernel_state'", "call_mcp_tool", "repl.help()"):
            self.assertIn(word, msg)
        self.assertEqual(invocation("new-review", 0, 2, "Compare the three implementations."), {})
        self.assertEqual(invocation("new-review", 21, 51, "Compare the three implementations."), {})
        self.assertEqual(invocation("new-review", 0, 53, "请从上次的文件核对这一点。"), {})

        old = invocation("existing-review", 17, 42, "請比較這些實作。")
        self.assertEqual(old, start)
        self.assertEqual(self.run_hook("SessionStart", {"conversationId": "existing-review"}), {})
        self.assertEqual(invocation("existing-review", 0, 73, "Check that again."), {})
        markers = [p for p in (self.tmp_dir / "hook_data").rglob("*") if p.is_file()]
        self.assertEqual(len(markers), 2)
        self.assertTrue(all(re.fullmatch(r"[0-9a-f]{64}", p.name) for p in markers))
        self.assertTrue(all(p.read_bytes() == b"" for p in markers))

    def test_concurrent_session_start_and_model_calls_share_one_reminder(self) -> None:
        payload = {"conversationId": "parallel-review", "invocationNum": 0, "initialNumSteps": 1}
        with ThreadPoolExecutor(max_workers=6) as jobs:
            results = list(jobs.map(lambda event: self.run_hook(event, payload),
                                    ["SessionStart", *(["PreInvocation"] * 5)]))
        self.assertEqual(sum("injectSteps" in reply for reply in results), 1)

    def test_unwritable_receipt_still_guides_start_and_keeps_model_calls_quiet(self) -> None:
        (self.tmp_dir / "hook_data").write_text("unavailable")
        request = {"conversationId": "read-only", "lastUserInput": "Compare these files."}
        self.assertIn("injectSteps", self.run_hook("SessionStart", request))
        for number in (0, 1, 23, 0):
            self.assertEqual(self.run_hook("PreInvocation", {**request, "invocationNum": number}), {})

    def test_session_start_announces_tool_access_and_any_saved_state(self) -> None:
        request = {"conversationId": "conv-xyz"}
        fresh = self.run_hook("SessionStart", request)
        msg = fresh["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn(f"mcp_{SERVER_NAME}_run", msg)
        self.assertIn(f"mcp_{SERVER_NAME}_kernel_state", msg)
        self.assertIn("call_mcp_tool", msg)
        self.assertIn("repl.help()", msg)
        self.assertLess(len(msg), 220)
        self.assertNotIn("snapshot", msg.lower())

        snap_dir = self.tmp_dir / "hook_data" / "snapshots"
        snap_dir.mkdir(parents=True)
        (snap_dir / "conv-xyz.dill").write_bytes(b"stub")
        (snap_dir / "conv-xyz.manifest.json").write_text(
            json.dumps({"savedNames": ["df", "records", "glob"]}), encoding="utf-8",
        )
        resumed = self.run_hook("SessionStart", request)
        msg = resumed["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("first run cell", msg)
        self.assertIn("snapshot", msg)
        self.assertIn("df, records", msg)
        self.assertIn("await repl.restore_binding('glob')", msg)
        self.assertNotIn("repl.prune", msg)

        (snap_dir / "conv-xyz.manifest.json").write_text(
            json.dumps({"savedNames": [f"var_{i}" for i in range(45)]}), encoding="utf-8",
        )
        large = self.run_hook("SessionStart", request)
        self.assertIn("repl.prune(keep=[...])", large["injectSteps"][0]["systemMessage"]["systemMessage"])


class StyleHintTests(unittest.IsolatedAsyncioTestCase):
    async def test_compact_cell_style_hint_and_rate_limit(self) -> None:
        from python_repl.display import render_run_code
        from python_repl.manager import KernelManager, _compact_cell_hint

        self.assertIsNone(_compact_cell_hint("x = '# not a comment\n# also string'"))
        self.assertIsNone(_compact_cell_hint("x = 1\n"))
        self.assertIsNone(_compact_cell_hint("\n".join(f"x{i} = {i}" for i in range(10)) + "\n\n" + "\n".join(f"y{i} = {i}" for i in range(10))))
        self.assertIsNotNone(_compact_cell_hint("# single comment\nx = 1"))
        self.assertIsNotNone(_compact_cell_hint("x = 1\n\ny = 2"))
        self.assertIsNotNone(_compact_cell_hint("\n".join(f"x{i} = {i}" for i in range(20)) + "\n\n\ny = 2"))

        with tempfile.TemporaryDirectory() as tmp:
            mgr = KernelManager(data_dir=Path(tmp))
            try:
                r1 = await mgr.run_code("# step 1\na = 1\n# step 2\nb = 2", kernel="style-k", cwd=Path(tmp))
                self.assertIn("style_hint", r1)
                self.assertIn("omit # comments", render_run_code(r1))
                r2 = await mgr.run_code("# step 3\nc = 3\n# step 4\nd = 4", kernel="style-k", cwd=Path(tmp))
                self.assertNotIn("style_hint", r2)
            finally:
                await mgr.shutdown_all()


if __name__ == "__main__":
    unittest.main()
