"""End-to-end tests for the hot-reloading stdio MCP proxy."""

from __future__ import annotations

import asyncio
import importlib.util
import io
import json
import os
import signal
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.shared.exceptions import McpError

import python_repl
import python_repl_core
from python_repl.protocol.health import HEALTH_FILENAME
from python_repl.protocol.proxy import (
    StdioMcpProxy,
    _default_env_files,
    _default_watch_dirs,
    compute_env_fingerprint,
    compute_source_fingerprint,
    is_recoverable_infra_error,
)


def _proxy_params(
    workspace: Path,
    data_dir: Path,
    watch_dir: Path,
    *,
    extra_pythonpath: list[Path] | None = None,
    extra_env: dict[str, str] | None = None,
) -> StdioServerParameters:
    source_dirs = [Path(mod.__file__).resolve().parents[1] for mod in (python_repl, python_repl_core)]
    if extra_pythonpath:
        source_dirs = [*extra_pythonpath, *source_dirs]
    env = {
        "HOME": str(workspace),
        "PLUGIN_DATA": str(data_dir),
        "PYTHONPATH": os.pathsep.join(map(str, source_dirs)),
        "PYTHONDONTWRITEBYTECODE": "1",
        "AGY_REPL_PROXY_WATCH_DIRS": str(watch_dir),
        "AGY_REPL_PROXY_CHECK_INTERVAL_S": "0",
    }
    if extra_env:
        env.update(extra_env)
    return StdioServerParameters(
        command=sys.executable,
        args=["-m", "python_repl.protocol.proxy"],
        cwd=workspace,
        env=env,
    )


def _read_worker_pid(data_dir: Path) -> int:
    raw = json.loads((data_dir / HEALTH_FILENAME).read_text(encoding="utf-8"))
    return int(raw["pid"])


def _is_pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


class StdioProxyTests(unittest.IsolatedAsyncioTestCase):
    async def test_hot_reloads_worker_on_source_change_and_preserves_kernel_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            data_dir = root / "data"
            watch_dir = root / "watch"
            watch_dir.mkdir()
            watched_file = watch_dir / "mod.py"
            watched_file.write_text("VAL = 1\n", encoding="utf-8")

            async with stdio_client(_proxy_params(root, data_dir, watch_dir)) as (r, w), ClientSession(r, w) as session:
                await session.initialize()
                res1 = await session.call_tool("run", {"code": "x = 42"})
                self.assertEqual(res1.structuredContent["status"], "ok")
                pid1 = _read_worker_pid(data_dir)
                self.assertTrue(_is_pid_alive(pid1))

                watched_file.write_text("VAL = 2\n", encoding="utf-8")
                res2 = await session.call_tool("run", {"code": "x"})
                self.assertEqual(res2.structuredContent["status"], "ok")
                self.assertIn("42", res2.content[0].text)
                pid2 = _read_worker_pid(data_dir)
                self.assertNotEqual(pid1, pid2)
                self.assertTrue(_is_pid_alive(pid2))

                deadline = time.monotonic() + 5.0
                while _is_pid_alive(pid1) and time.monotonic() < deadline:
                    await asyncio.sleep(0.05)
                self.assertFalse(_is_pid_alive(pid1))

    async def test_defers_reload_while_request_in_flight(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            data_dir = root / "data"
            watch_dir = root / "watch"
            watch_dir.mkdir()
            watched_file = watch_dir / "mod.py"
            watched_file.write_text("VAL = 1\n", encoding="utf-8")

            async with stdio_client(_proxy_params(root, data_dir, watch_dir)) as (r, w), ClientSession(r, w) as session:
                await session.initialize()
                await session.call_tool("run", {"code": "seed = 1"})
                pid1 = _read_worker_pid(data_dir)

                async def _mutate() -> None:
                    await asyncio.sleep(0.15)
                    watched_file.write_text("VAL = 2\n", encoding="utf-8")

                slow_task = asyncio.create_task(session.call_tool("run", {"code": "await asyncio.sleep(0.4); 'done'"}))
                mut_task = asyncio.create_task(_mutate())
                slow_res, _ = await asyncio.gather(slow_task, mut_task)
                self.assertIn("done", slow_res.content[0].text)
                self.assertEqual(_read_worker_pid(data_dir), pid1)

                next_res = await session.call_tool("run", {"code": "1 + 1"})
                self.assertIn("2", next_res.content[0].text)
                pid2 = _read_worker_pid(data_dir)
                self.assertNotEqual(pid1, pid2)

    async def test_recovers_after_unexpected_worker_crash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            data_dir = root / "data"
            watch_dir = root / "watch"
            watch_dir.mkdir()

            async with stdio_client(_proxy_params(root, data_dir, watch_dir)) as (r, w), ClientSession(r, w) as session:
                await session.initialize()
                await session.call_tool("run", {"code": "a = 1"})
                pid1 = _read_worker_pid(data_dir)
                os.kill(pid1, signal.SIGKILL)
                deadline = time.monotonic() + 5.0
                while _is_pid_alive(pid1) and time.monotonic() < deadline:
                    await asyncio.sleep(0.05)

                res2 = await session.call_tool("run", {"code": "2 + 3"})
                self.assertEqual(res2.structuredContent["status"], "ok")
                self.assertIn("5", res2.content[0].text)
                pid2 = _read_worker_pid(data_dir)
                self.assertNotEqual(pid1, pid2)

    async def test_large_payload_over_64kib(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            data_dir = root / "data"
            watch_dir = root / "watch"
            watch_dir.mkdir()

            async with stdio_client(_proxy_params(root, data_dir, watch_dir)) as (r, w), ClientSession(r, w) as session:
                await session.initialize()
                big = "x" * 120_000
                res = await session.call_tool("run", {"code": f"s = {big!r}; len(s)"})
                self.assertEqual(res.structuredContent["status"], "ok")
                self.assertIn("120000", res.content[0].text)

    async def test_eof_shuts_down_worker_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            data_dir = root / "data"
            watch_dir = root / "watch"
            watch_dir.mkdir()

            async with stdio_client(_proxy_params(root, data_dir, watch_dir)) as (r, w), ClientSession(r, w) as session:
                await session.initialize()
                await session.call_tool("run", {"code": "1 + 1"})
                pid1 = _read_worker_pid(data_dir)
                self.assertTrue(_is_pid_alive(pid1))

            deadline = time.monotonic() + 5.0
            while _is_pid_alive(pid1) and time.monotonic() < deadline:
                await asyncio.sleep(0.05)
            self.assertFalse(_is_pid_alive(pid1))

    async def test_transparent_self_heal_on_recoverable_infra_error(self) -> None:
        self.assertTrue(is_recoverable_infra_error({"error": {"code": -32603, "message": "boom"}}))
        self.assertTrue(is_recoverable_infra_error({
            "result": {
                "isError": True,
                "content": [{"type": "text", "text": "Error executing tool run: Kernel failed to start: Kernel process exited"}],
            }
        }))
        self.assertFalse(is_recoverable_infra_error({
            "result": {"isError": True, "content": [{"type": "text", "text": "ZeroDivisionError: division by zero"}]}
        }))
        self.assertFalse(is_recoverable_infra_error({
            "result": {"isError": False, "content": [{"type": "text", "text": "Kernel failed to start"}]}
        }))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            data_dir = root / "data"
            watch_dir = root / "watch"
            watch_dir.mkdir()
            sentinel = root / "first_call_failed"
            first_pid_file = root / "first_pid"
            worker_mod = root / "fake_worker_heal.py"
            worker_mod.write_text(
                "\n".join([
                    "import json, os, sys",
                    f"SENTINEL = {str(sentinel)!r}",
                    f"PID_FILE = {str(first_pid_file)!r}",
                    "for line in sys.stdin:",
                    "    msg = json.loads(line)",
                    "    method = msg.get('method')",
                    "    req_id = msg.get('id')",
                    "    if method == 'initialize':",
                    "        resp = {'jsonrpc': '2.0', 'id': req_id, 'result': {'protocolVersion': '2024-11-05', 'capabilities': {'tools': {}}, 'serverInfo': {'name': 'fake', 'version': '1'}}}",
                    "    elif method == 'tools/list':",
                    "        resp = {'jsonrpc': '2.0', 'id': req_id, 'result': {'tools': [{'name': 'run', 'inputSchema': {'type': 'object'}}]}}",
                    "    elif method == 'tools/call':",
                    "        if not os.path.exists(SENTINEL):",
                    "            open(SENTINEL, 'w').write('1')",
                    "            open(PID_FILE, 'w').write(str(os.getpid()))",
                    "            resp = {'jsonrpc': '2.0', 'id': req_id, 'result': {'isError': True, 'content': [{'type': 'text', 'text': 'Error executing tool run: Kernel failed to start: Kernel process exited'}]}}",
                    "        else:",
                    "            resp = {'jsonrpc': '2.0', 'id': req_id, 'result': {'content': [{'type': 'text', 'text': 'healed'}], 'structuredContent': {'status': 'ok', 'pid': os.getpid()}}}",
                    "    elif req_id is not None:",
                    "        resp = {'jsonrpc': '2.0', 'id': req_id, 'result': {}}",
                    "    else:",
                    "        continue",
                    "    sys.stdout.write(json.dumps(resp) + '\\n')",
                    "    sys.stdout.flush()",
                ]) + "\n",
                encoding="utf-8",
            )

            params = _proxy_params(
                root,
                data_dir,
                watch_dir,
                extra_pythonpath=[root],
                extra_env={"AGY_REPL_WORKER_MODULE": "fake_worker_heal"},
            )
            async with stdio_client(params) as (r, w), ClientSession(r, w) as session:
                await session.initialize()
                res = await session.call_tool("run", {"code": "1 + 1"})
                self.assertEqual(res.structuredContent["status"], "ok")
                self.assertIn("healed", res.content[0].text)
                first_pid = int(first_pid_file.read_text(encoding="utf-8"))
                self.assertNotEqual(res.structuredContent["pid"], first_pid)

    async def test_does_not_retry_user_code_exception(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            data_dir = root / "data"
            watch_dir = root / "watch"
            watch_dir.mkdir()

            async with stdio_client(_proxy_params(root, data_dir, watch_dir)) as (r, w), ClientSession(r, w) as session:
                await session.initialize()
                res1 = await session.call_tool("run", {"code": "x = 1"})
                self.assertEqual(res1.structuredContent["status"], "ok")
                pid1 = _read_worker_pid(data_dir)

                res2 = await session.call_tool("run", {"code": "1 / 0"})
                self.assertEqual(res2.structuredContent["status"], "error")
                self.assertIn("ZeroDivisionError", res2.content[0].text)
                self.assertEqual(_read_worker_pid(data_dir), pid1)

    async def test_transparent_self_heal_on_mid_request_worker_crash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            data_dir = root / "data"
            watch_dir = root / "watch"
            watch_dir.mkdir()

            async with stdio_client(_proxy_params(root, data_dir, watch_dir)) as (r, w), ClientSession(r, w) as session:
                await session.initialize()
                await session.call_tool("run", {"code": "1 + 1"})
                pid1 = _read_worker_pid(data_dir)

                async def _kill_worker() -> None:
                    await asyncio.sleep(0.15)
                    os.kill(pid1, signal.SIGKILL)

                call_task = asyncio.create_task(
                    session.call_tool("run", {"code": "await asyncio.sleep(0.4); 'recovered'"})
                )
                kill_task = asyncio.create_task(_kill_worker())
                res, _ = await asyncio.gather(call_task, kill_task)
                self.assertEqual(res.structuredContent["status"], "ok")
                self.assertIn("recovered", res.content[0].text)
                pid2 = _read_worker_pid(data_dir)
                self.assertNotEqual(pid1, pid2)

    async def test_proxy_survives_worker_startup_failure_and_recovers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            data_dir = root / "data"
            watch_dir = root / "watch"
            watch_dir.mkdir()
            watched_file = watch_dir / "mod.py"
            watched_file.write_text("V = 1\n", encoding="utf-8")
            fail_start = root / "fail_start"
            worker_mod = root / "fake_worker_immortal.py"
            worker_mod.write_text(
                "\n".join([
                    "import json, os, sys",
                    f"FAIL_FLAG = {str(fail_start)!r}",
                    "if os.path.exists(FAIL_FLAG):",
                    "    sys.stderr.write('boom-stderr\\n')",
                    "    sys.stderr.flush()",
                    "    sys.exit(1)",
                    "for line in sys.stdin:",
                    "    msg = json.loads(line)",
                    "    method = msg.get('method')",
                    "    req_id = msg.get('id')",
                    "    if method == 'initialize':",
                    "        resp = {'jsonrpc': '2.0', 'id': req_id, 'result': {'protocolVersion': '2024-11-05', 'capabilities': {'tools': {}}, 'serverInfo': {'name': 'fake', 'version': '1'}}}",
                    "    elif method == 'tools/list':",
                    "        resp = {'jsonrpc': '2.0', 'id': req_id, 'result': {'tools': [{'name': 'run', 'inputSchema': {'type': 'object'}}]}}",
                    "    elif method == 'tools/call':",
                    "        resp = {'jsonrpc': '2.0', 'id': req_id, 'result': {'content': [{'type': 'text', 'text': 'alive-again'}], 'structuredContent': {'status': 'ok'}}}",
                    "    elif req_id is not None:",
                    "        resp = {'jsonrpc': '2.0', 'id': req_id, 'result': {}}",
                    "    else:",
                    "        continue",
                    "    sys.stdout.write(json.dumps(resp) + '\\n')",
                    "    sys.stdout.flush()",
                ]) + "\n",
                encoding="utf-8",
            )

            params = _proxy_params(
                root,
                data_dir,
                watch_dir,
                extra_pythonpath=[root],
                extra_env={"AGY_REPL_WORKER_MODULE": "fake_worker_immortal"},
            )
            async with stdio_client(params) as (r, w), ClientSession(r, w) as session:
                await session.initialize()
                fail_start.write_text("1", encoding="utf-8")
                watched_file.write_text("V = 2\n", encoding="utf-8")

                with self.assertRaises(McpError) as ctx:
                    await session.call_tool("run", {"code": "1"})
                self.assertIn("boom-stderr", str(ctx.exception))

                fail_start.unlink()
                res = await session.call_tool("run", {"code": "1"})
                self.assertEqual(res.structuredContent["status"], "ok")
                self.assertIn("alive-again", res.content[0].text)

    def test_env_fingerprint_detects_lockfile_and_vendor_changes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            pyproject = root / "pyproject.toml"
            uv_lock = root / "uv.lock"
            pyproject.write_text("[project]\nname='x'\n", encoding="utf-8")
            uv_lock.write_text("version = 1\n", encoding="utf-8")
            venv_py = root / "venv" / "bin" / "python"
            venv_py.parent.mkdir(parents=True)
            venv_py.write_text("#!/bin/sh\n", encoding="utf-8")

            fp1 = compute_env_fingerprint([pyproject, uv_lock], venv_py)
            uv_lock.write_text("version = 2\n", encoding="utf-8")
            fp2 = compute_env_fingerprint([pyproject, uv_lock], venv_py)
            self.assertNotEqual(fp1, fp2)

            vendor_dir = root / "vendor" / "prime"
            vendor_dir.mkdir(parents=True)
            mod = vendor_dir / "repl.py"
            mod.write_text("X = 1\n", encoding="utf-8")
            sf1 = compute_source_fingerprint([vendor_dir])
            mod.write_text("X = 20\n", encoding="utf-8")
            sf2 = compute_source_fingerprint([vendor_dir])
            self.assertNotEqual(sf1, sf2)

            prev = os.environ.pop("AGY_REPL_PROXY_WATCH_DIRS", None)
            try:
                dirs = _default_watch_dirs()
                self.assertTrue(any(d.name == "prime" and d.parent.name == "vendor" for d in dirs))
            finally:
                if prev is not None:
                    os.environ["AGY_REPL_PROXY_WATCH_DIRS"] = prev

    async def test_proxy_self_upgrades_in_place_via_exec_without_dropping_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            data_dir = root / "data"
            watch_dir = root / "watch"
            watch_dir.mkdir()
            proxy_watch = root / "proxy_watch.py"
            proxy_watch.write_text("X = 1\n", encoding="utf-8")

            params = _proxy_params(
                root,
                data_dir,
                watch_dir,
                extra_env={"AGY_REPL_PROXY_SELF_FILE": str(proxy_watch)},
            )
            async with stdio_client(params) as (r, w), ClientSession(r, w) as session:
                await session.initialize()
                res1 = await session.call_tool("run", {"code": "x = 99"})
                self.assertEqual(res1.structuredContent["status"], "ok")
                meta1 = json.loads((data_dir / "proxy.pid").read_text(encoding="utf-8"))
                self.assertEqual(meta1["generation"], 0)

                proxy_watch.write_text("X = 2\n", encoding="utf-8")
                res2 = await session.call_tool("run", {"code": "x"})
                self.assertEqual(res2.structuredContent["status"], "ok")
                self.assertIn("99", res2.content[0].text)
                meta2 = json.loads((data_dir / "proxy.pid").read_text(encoding="utf-8"))
                self.assertEqual(meta2["pid"], meta1["pid"])
                self.assertEqual(meta2["generation"], 1)

    async def test_proxy_skips_self_exec_on_syntax_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            data_dir = root / "data"
            watch_dir = root / "watch"
            watch_dir.mkdir()
            proxy_watch = root / "proxy_watch.py"
            proxy_watch.write_text("X = 1\n", encoding="utf-8")

            params = _proxy_params(
                root,
                data_dir,
                watch_dir,
                extra_env={"AGY_REPL_PROXY_SELF_FILE": str(proxy_watch)},
            )
            async with stdio_client(params) as (r, w), ClientSession(r, w) as session:
                await session.initialize()
                await session.call_tool("run", {"code": "1 + 1"})
                meta1 = json.loads((data_dir / "proxy.pid").read_text(encoding="utf-8"))
                self.assertEqual(meta1["generation"], 0)

                proxy_watch.write_text("def broken(:\n", encoding="utf-8")
                res1 = await session.call_tool("run", {"code": "1 + 2"})
                self.assertEqual(res1.structuredContent["status"], "ok")
                self.assertIn("3", res1.content[0].text)
                meta2 = json.loads((data_dir / "proxy.pid").read_text(encoding="utf-8"))
                self.assertEqual(meta2["generation"], 0)

                proxy_watch.write_text("X = 3\n", encoding="utf-8")
                res2 = await session.call_tool("run", {"code": "2 + 3"})
                self.assertEqual(res2.structuredContent["status"], "ok")
                self.assertIn("5", res2.content[0].text)
                meta3 = json.loads((data_dir / "proxy.pid").read_text(encoding="utf-8"))
                self.assertEqual(meta3["pid"], meta1["pid"])
                self.assertEqual(meta3["generation"], 1)

    def test_session_start_has_no_bootstrap_heal_and_pre_invocation_noop_skips_skill_scan(self) -> None:
        hook_path = Path(__file__).resolve().parents[3] / "adapters" / "agy" / "hooks" / "session_start.py"
        spec = importlib.util.spec_from_file_location("test_session_start_hook", hook_path)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        self.assertFalse(hasattr(mod, "maybe_bootstrap_heal"))
        self.assertFalse(hasattr(mod, "_detect_stale_non_proxy_server"))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            data_dir = root / "data"
            ws = root / "ws"
            ws.mkdir()
            conv_id = "conv-noop-1"

            # Seed guidance receipt and workspace record.
            self.assertTrue(mod._claim_guidance(data_dir, conv_id))
            from agy_adapter.session_routing import record_workspace
            record_workspace(data_dir, conv_id, str(ws))

            self.assertTrue(mod._pre_invocation_noop(data_dir, conv_id, str(ws)))

            # Verify --pre-invocation noop exits before importing skill_guards or scanning skills.
            payload = {"conversationId": conv_id, "workspacePaths": [str(ws)]}
            saved_argv = sys.argv
            saved_stdin = sys.stdin
            saved_skill_guards = sys.modules.pop("python_repl.guards.skills", None)
            try:
                sys.argv = [str(hook_path), "--pre-invocation"]
                sys.stdin = io.StringIO(json.dumps(payload))
                out = io.StringIO()
                with (
                    patch.dict(os.environ, {"PLUGIN_DATA": str(data_dir)}),
                    patch.object(mod, "_skills_guidance", side_effect=AssertionError("should not scan skills on noop")),
                    patch("sys.stdout", out),
                ):
                    mod.main()
                self.assertEqual(json.loads(out.getvalue()), {})
                self.assertNotIn("python_repl.guards.skills", sys.modules)
            finally:
                sys.argv = saved_argv
                sys.stdin = saved_stdin
                if saved_skill_guards is not None:
                    sys.modules["python_repl.guards.skills"] = saved_skill_guards

    def test_worker_health_errored_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            data_dir = root / "data"
            data_dir.mkdir()
            proxy_mod = importlib.import_module("python_repl.protocol.proxy")
            p = proxy_mod.StdioMcpProxy()
            p._data_dir = lambda: data_dir  # type: ignore[method-assign]

            class _Proc:
                pid = 4242

            p._worker = _Proc()  # type: ignore[assignment]
            (data_dir / "server-health.json").write_text(json.dumps({"pid": 4242, "status": "error"}), encoding="utf-8")
            self.assertTrue(p._worker_health_errored())
            (data_dir / "server-health.json").write_text(json.dumps({"pid": 4242, "status": "ok"}), encoding="utf-8")
            self.assertFalse(p._worker_health_errored())
            p._write_proxy_error_health("MCP worker failed to start: ImportError")
            written = json.loads((data_dir / "server-health.json").read_text(encoding="utf-8"))
            self.assertEqual(written["pid"], os.getpid())
            self.assertEqual(written["status"], "error")
            self.assertIn("ImportError", written["error"])

    def test_protocol_errors_are_not_recoverable_infra_errors(self) -> None:
        for code in (-32700, -32600, -32601, -32602):
            self.assertFalse(
                is_recoverable_infra_error({
                    "jsonrpc": "2.0",
                    "id": 1,
                    "error": {"code": code, "message": "Failed to validate request: server/discover"},
                })
            )
        self.assertTrue(
            is_recoverable_infra_error({
                "jsonrpc": "2.0",
                "id": 2,
                "error": {"code": -32603, "message": "Internal error"},
            })
        )

    async def test_monorepo_sync_env_preserves_pythonpath_and_watches_adapter(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "python-repl"
            adapter = repo / "adapters" / "agy"
            adapter_src = adapter / "src"
            runtime_src = repo / "packages" / "runtime" / "src"
            core_src = repo / "packages" / "core" / "src"
            for d in (adapter_src, runtime_src, core_src, adapter / "scripts"):
                d.mkdir(parents=True)
            (repo / "pyproject.toml").write_text("[tool.uv.workspace]\nmembers=['packages/core','packages/runtime']\n", encoding="utf-8")
            (repo / "uv.lock").write_text("version = 1\n", encoding="utf-8")
            (adapter / "mcp_config.json").write_text("{}\n", encoding="utf-8")
            (adapter / "scripts" / "start_mcp.sh").write_text("#!/bin/sh\n", encoding="utf-8")

            venv_py = root / "venv" / "bin" / "python"
            venv_py.parent.mkdir(parents=True)
            venv_py.write_text("#!/bin/sh\n", encoding="utf-8")

            calls: list[tuple[Any, ...]] = []

            class _FakeProc:
                returncode = 0

                async def communicate(self) -> tuple[bytes, bytes]:
                    return b"", b""

            async def _fake_exec(*args: Any, **kwargs: Any) -> _FakeProc:
                calls.append(args)
                return _FakeProc()

            env_patch = {
                "PYTHON_REPL_PROJECT_ROOT": str(repo),
                "AGY_REPL_PROJECT_ROOT": str(adapter),
                "PYTHON_REPL_UV": "/fake/uv",
                "PYTHON_REPL_VENV": str(root / "venv"),
                "PYTHONPATH": os.pathsep.join([str(adapter_src), str(runtime_src), str(core_src)]),
            }
            with (
                patch.dict(os.environ, env_patch, clear=False),
                patch("asyncio.create_subprocess_exec", side_effect=_fake_exec),
            ):
                os.environ.pop("PYTHON_REPL_PROXY_WATCH_DIRS", None)
                os.environ.pop("AGY_REPL_PROXY_WATCH_DIRS", None)
                proxy = StdioMcpProxy()
                env_files = _default_env_files(repo, adapter)
                self.assertIn(adapter / "mcp_config.json", env_files)
                self.assertIn(adapter / "scripts" / "start_mcp.sh", env_files)
                self.assertIn(adapter_src, _default_watch_dirs())

                await proxy._sync_env_if_needed(force=True)

            self.assertGreaterEqual(len(calls), 2)
            sync_call = calls[0]
            export_call = calls[1]
            self.assertEqual(sync_call[:2], ("/fake/uv", "sync"))
            self.assertIn("--all-packages", sync_call)
            self.assertIn("--frozen", sync_call)
            self.assertIn("--no-dev", sync_call)
            self.assertEqual(export_call[:2], ("/fake/uv", "export"))
            self.assertIn("--frozen", export_call)
            self.assertIn("--no-dev", export_call)
            self.assertIn("--no-emit-workspace", export_call)
            self.assertNotIn("--no-emit-project", export_call)
            py_parts = proxy._worker_env_overrides["PYTHONPATH"].split(os.pathsep)
            self.assertIn(str(adapter_src), py_parts)
            self.assertIn(str(runtime_src), py_parts)
            self.assertIn(str(core_src), py_parts)
            self.assertNotIn(str(repo / "src"), py_parts)

    def test_default_watch_dirs_and_project_root_cover_full_runtime_package(self) -> None:
        from python_repl.protocol.proxy import _project_root

        with patch.dict(os.environ, {}, clear=False):
            for key in (
                "PYTHON_REPL_PROXY_WATCH_DIRS",
                "AGY_REPL_PROXY_WATCH_DIRS",
                "PYTHON_REPL_PROJECT_ROOT",
                "AGY_REPL_PROJECT_ROOT",
            ):
                os.environ.pop(key, None)
            dirs = _default_watch_dirs()
            runtime_pkg = Path(python_repl.__file__).resolve().parent
            self.assertIn(runtime_pkg, dirs)
            root = _project_root()
            self.assertIsNotNone(root)
            self.assertTrue((root / "packages").is_dir())

    async def test_server_discover_error_does_not_restart_worker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            data_dir = root / "data"
            watch_dir = root / "watch"
            watch_dir.mkdir()
            pid_file = root / "worker_pids.txt"
            worker_mod = root / "fake_worker_discover.py"
            worker_mod.write_text(
                "\n".join([
                    "import json, os, sys",
                    f"with open({str(pid_file)!r}, 'a', encoding='utf-8') as f: f.write(f'{{os.getpid()}}\\n')",
                    "for line in sys.stdin:",
                    "    msg = json.loads(line)",
                    "    method = msg.get('method')",
                    "    req_id = msg.get('id')",
                    "    if method == 'server/discover':",
                    "        resp = {'jsonrpc': '2.0', 'id': req_id, 'error': {'code': -32602, 'message': 'Invalid request parameters'}}",
                    "    elif method == 'initialize':",
                    "        resp = {'jsonrpc': '2.0', 'id': req_id, 'result': {'protocolVersion': '2024-11-05', 'capabilities': {'tools': {}}, 'serverInfo': {'name': 'fake', 'version': '1'}}}",
                    "    elif method == 'tools/list':",
                    "        resp = {'jsonrpc': '2.0', 'id': req_id, 'result': {'tools': [{'name': 'run', 'inputSchema': {'type': 'object'}}]}}",
                    "    elif req_id is not None:",
                    "        resp = {'jsonrpc': '2.0', 'id': req_id, 'result': {}}",
                    "    else:",
                    "        continue",
                    "    sys.stdout.write(json.dumps(resp) + '\\n')",
                    "    sys.stdout.flush()",
                ]) + "\n",
                encoding="utf-8",
            )

            params = _proxy_params(
                root,
                data_dir,
                watch_dir,
                extra_pythonpath=[root],
                extra_env={"AGY_REPL_WORKER_MODULE": "fake_worker_discover"},
            )
            proc = await asyncio.create_subprocess_exec(
                params.command,
                *params.args,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=params.cwd,
                env=params.env,
            )
            assert proc.stdin is not None and proc.stdout is not None
            try:
                for payload in (
                    {"jsonrpc": "2.0", "id": 1, "method": "server/discover", "params": {}},
                    {"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}},
                    {"jsonrpc": "2.0", "method": "notifications/initialized"},
                    {"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}},
                ):
                    proc.stdin.write((json.dumps(payload) + "\n").encode("utf-8"))
                    await proc.stdin.drain()

                resp1 = json.loads((await asyncio.wait_for(proc.stdout.readline(), timeout=10.0)).decode("utf-8"))
                resp2 = json.loads((await asyncio.wait_for(proc.stdout.readline(), timeout=10.0)).decode("utf-8"))
                resp3 = json.loads((await asyncio.wait_for(proc.stdout.readline(), timeout=10.0)).decode("utf-8"))
                self.assertEqual(resp1["id"], 1)
                self.assertEqual(resp1["error"]["code"], -32602)
                self.assertEqual(resp2["id"], 2)
                self.assertIn("serverInfo", resp2["result"])
                self.assertEqual(resp3["id"], 3)
                self.assertEqual([t["name"] for t in resp3["result"]["tools"]], ["run"])
                pids = [line for line in pid_file.read_text(encoding="utf-8").splitlines() if line.strip()]
                self.assertEqual(len(pids), 1)
            finally:
                proc.stdin.close()
                await asyncio.wait_for(proc.wait(), timeout=10.0)

    async def test_concurrent_recovery_replays_sibling_in_flight_and_keeps_hot_reload_working(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            data_dir = root / "data"
            watch_dir = root / "watch"
            watch_dir.mkdir()
            watched_file = watch_dir / "mod.py"
            watched_file.write_text("VAL = 1\n", encoding="utf-8")
            sentinel = root / "first_worker_triggered"
            first_pid_file = root / "first_pid"
            worker_mod = root / "fake_worker_concurrent_heal.py"
            worker_mod.write_text(
                "\n".join([
                    "import json, os, sys, threading, time",
                    f"SENTINEL = {str(sentinel)!r}",
                    f"PID_FILE = {str(first_pid_file)!r}",
                    "out_lock = threading.Lock()",
                    "def emit(obj):",
                    "    with out_lock:",
                    "        sys.stdout.write(json.dumps(obj) + '\\n')",
                    "        sys.stdout.flush()",
                    "def handle_call(req_id, tag):",
                    "    if tag == 'slow':",
                    "        if not os.path.exists(SENTINEL):",
                    "            time.sleep(0.5)",
                    "        emit({'jsonrpc': '2.0', 'id': req_id, 'result': {'content': [{'type': 'text', 'text': 'slow-ok'}], 'structuredContent': {'status': 'ok', 'tag': 'slow', 'pid': os.getpid()}}})",
                    "    elif tag == 'fail-once':",
                    "        if not os.path.exists(SENTINEL):",
                    "            open(SENTINEL, 'w').write('1')",
                    "            open(PID_FILE, 'w').write(str(os.getpid()))",
                    "            emit({'jsonrpc': '2.0', 'id': req_id, 'result': {'isError': True, 'content': [{'type': 'text', 'text': 'Error executing tool run: Kernel failed to start: Kernel process exited'}]}})",
                    "        else:",
                    "            emit({'jsonrpc': '2.0', 'id': req_id, 'result': {'content': [{'type': 'text', 'text': 'heal-ok'}], 'structuredContent': {'status': 'ok', 'tag': 'fail-once', 'pid': os.getpid()}}})",
                    "    else:",
                    "        emit({'jsonrpc': '2.0', 'id': req_id, 'result': {'content': [{'type': 'text', 'text': 'after-ok'}], 'structuredContent': {'status': 'ok', 'tag': tag, 'pid': os.getpid()}}})",
                    "for line in sys.stdin:",
                    "    msg = json.loads(line)",
                    "    method = msg.get('method')",
                    "    req_id = msg.get('id')",
                    "    if method == 'initialize':",
                    "        emit({'jsonrpc': '2.0', 'id': req_id, 'result': {'protocolVersion': '2024-11-05', 'capabilities': {'tools': {}}, 'serverInfo': {'name': 'fake', 'version': '1'}}})",
                    "    elif method == 'tools/list':",
                    "        emit({'jsonrpc': '2.0', 'id': req_id, 'result': {'tools': [{'name': 'run', 'inputSchema': {'type': 'object'}}]}})",
                    "    elif method == 'tools/call':",
                    "        tag = msg.get('params', {}).get('arguments', {}).get('code', '')",
                    "        threading.Thread(target=handle_call, args=(req_id, tag), daemon=True).start()",
                    "    elif req_id is not None:",
                    "        emit({'jsonrpc': '2.0', 'id': req_id, 'result': {}})",
                ]) + "\n",
                encoding="utf-8",
            )

            params = _proxy_params(
                root,
                data_dir,
                watch_dir,
                extra_pythonpath=[root],
                extra_env={"AGY_REPL_WORKER_MODULE": "fake_worker_concurrent_heal"},
            )
            async with stdio_client(params) as (r, w), ClientSession(r, w) as session:
                await session.initialize()
                slow_task = asyncio.create_task(session.call_tool("run", {"code": "slow"}))
                await asyncio.sleep(0.08)
                fail_task = asyncio.create_task(session.call_tool("run", {"code": "fail-once"}))
                slow_res, fail_res = await asyncio.wait_for(asyncio.gather(slow_task, fail_task), timeout=15.0)
                first_pid = int(first_pid_file.read_text(encoding="utf-8"))
                self.assertEqual(slow_res.structuredContent["status"], "ok")
                self.assertEqual(fail_res.structuredContent["status"], "ok")
                healed_pid = fail_res.structuredContent["pid"]
                self.assertNotEqual(healed_pid, first_pid)
                self.assertEqual(slow_res.structuredContent["pid"], healed_pid)

                # Hot-reload must still work afterwards (no leaked _in_flight entries).
                watched_file.write_text("VAL = 2\n", encoding="utf-8")
                after_res = await asyncio.wait_for(session.call_tool("run", {"code": "after"}), timeout=10.0)
                self.assertEqual(after_res.structuredContent["status"], "ok")
                self.assertNotEqual(after_res.structuredContent["pid"], healed_pid)

    async def test_concurrent_recovery_fails_non_retryable_sibling_and_dedups_same_origin(self) -> None:
        proxy = StdioMcpProxy()
        sent_to_client: list[dict[str, Any]] = []
        sent_to_worker: list[tuple[Any, bytes]] = []

        class _FakeWorker:
            def __init__(self, pid: int) -> None:
                self.pid = pid
                self.returncode = None

        w1 = _FakeWorker(101)
        w2 = _FakeWorker(202)
        proxy._worker = w1  # type: ignore[assignment]
        proxy._in_flight = {
            2: b'{"jsonrpc":"2.0","id":2,"method":"tools/call"}',
        }
        proxy._retried_ids.add(2)

        async def _fake_write_client(data: bytes) -> None:
            sent_to_client.append(json.loads(data.decode("utf-8")))

        async def _fake_stop() -> None:
            proxy._worker = None

        restart_calls = 0

        async def _fake_restart(*, emit_tools_changed: bool) -> Any:
            nonlocal restart_calls
            restart_calls += 1
            proxy._worker = w2  # type: ignore[assignment]
            return w2

        async def _fake_write_worker(proc: Any, data: bytes) -> None:
            sent_to_worker.append((proc.pid, data))

        proxy._write_client_line = _fake_write_client  # type: ignore[method-assign]
        proxy._stop_worker = _fake_stop  # type: ignore[method-assign]
        proxy._restart_worker = _fake_restart  # type: ignore[method-assign]
        proxy._write_worker_line = _fake_write_worker  # type: ignore[method-assign]

        async def _noop_sync(*, force: bool = False) -> None:
            return None

        proxy._sync_env_if_needed = _noop_sync  # type: ignore[method-assign]

        req1 = b'{"jsonrpc":"2.0","id":1,"method":"tools/call"}'
        req3 = b'{"jsonrpc":"2.0","id":3,"method":"tools/call"}'
        await proxy._heal_and_replay([(1, req1)], origin_worker=w1)  # type: ignore[arg-type]
        # Non-retryable sibling (id=2) received an explicit error and was cleared from _in_flight.
        self.assertEqual([m["id"] for m in sent_to_client], [2])
        self.assertIn("error", sent_to_client[0])
        self.assertEqual(set(proxy._in_flight), {1})
        self.assertEqual(restart_calls, 1)

        # A second recovery spawned from the already-replaced w1 reuses w2 without killing it.
        await proxy._heal_and_replay([(3, req3)], origin_worker=w1)  # type: ignore[arg-type]
        self.assertEqual(restart_calls, 1)
        self.assertEqual(set(proxy._in_flight), {1, 3})
        self.assertEqual([pid for pid, _ in sent_to_worker], [202, 202])
