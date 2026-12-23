"""Check the actual model text returned by the stdio MCP server and its kernel."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import patch

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

import python_repl
from python_repl.display import render_kernel_state, render_run_code
from agy_adapter.session_routing import SERVER_NAME
from python_repl_core.kernel_client import KernelClient


# Leave room for the host to prepend its hook notice and timestamps.
_PRELOADED_HEADER = (
    "A pre-tool hook changed the arguments of this tool call before it ran. Changed: cwd, kernel.\n\n"
    "Created At: 2000-01-01T00:00:00Z\nCompleted At: 2000-01-01T00:00:01Z\n"
).encode()


class HostOutputTests(unittest.IsolatedAsyncioTestCase):
    @asynccontextmanager
    async def server(self, root: Path | None = None, *flags: str):
        if root is None:
            root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "agy_adapter.server", *flags],
            cwd=root,
            env={
                "HOME": str(root),
                "PLUGIN_DATA": str(root / "data"),
                "PYTHONPATH": f"{Path(python_repl.__file__).resolve().parents[1]}{os.pathsep}{Path(__file__).resolve().parents[3] / 'adapters' / 'agy' / 'src'}",
                "PYTHONDONTWRITEBYTECODE": "1",
            },
        )
        async with stdio_client(params) as streams, ClientSession(*streams) as client:
            await client.initialize()
            yield root, client

    async def cell(self, client: ClientSession, code: str, **arguments) -> tuple[dict, str]:
        return await self.tool(client, "run", code=code, **arguments)

    async def tool(self, client: ClientSession, name: str, **arguments) -> tuple[dict, str]:
        reply = await client.call_tool(name, arguments)
        self.assertFalse(reply.isError, reply.content)
        text, = reply.content
        self.assertEqual(text.type, "text")
        self.assertIsInstance(reply.structuredContent, dict)
        return reply.structuredContent, text.text

    @staticmethod
    def _shown(root: Path, path: str | Path) -> str:
        return "~/" + Path(path).relative_to(root).as_posix()

    def check_captures(self, root: Path, payload: dict, text: str, expected: dict[str, str]) -> None:
        self.assertEqual(next(iter(payload)), "overflow_files")
        self.assertTrue(payload["truncated"])
        self.assertLess(len(_PRELOADED_HEADER + text.encode("utf-8")), 6 * 1024)
        visible = (_PRELOADED_HEADER + text.encode("utf-8"))[:10 * 1024]
        files = {}
        for name in payload["overflow_files"]:
            path = Path(name)
            self.assertTrue(path.resolve().is_relative_to((root / "data").resolve()))
            shown = self._shown(root, name)
            self.assertIn(shown.encode(), visible)
            self.assertLess(text.index(shown), text.index(payload["stdout"]))
            key = path.stem.split("_")[-1]
            files[key] = path.read_text(encoding="utf-8")
        self.assertEqual(files, expected)

    async def test_missing_completion_status_preserves_output_without_reporting_success(self) -> None:
        client = KernelClient(python_exe=sys.executable, vendor_dir=Path(), compat_dir=Path())
        client.alive = True

        async def finish_without_status(request, *, done):
            cell_id = request["id"]
            client._pending[cell_id] = done
            client._dispatch_frame({"event": "stdout", "id": cell_id, "text": "partial output"})
            client._dispatch_frame({"event": "done", "id": cell_id})

        with patch.object(client, "_send", finish_without_status):
            result = await client.execute("10 + 2")
        self.assertNotEqual(result.status, "ok")
        self.assertEqual(result.stdout, "partial output")
        self.assertIn("Unconfirmed", render_run_code({"status": result.status, "stdout": result.stdout}))

    async def test_large_mixed_unicode_puts_the_three_actual_files_first(self) -> None:
        async with self.server() as (root, client):
            cell = "import sys\nprint('甲'*26000)\nprint('乙'*14000, file=sys.stderr)\n'丙'*28000"
            payload, text = await self.cell(client, cell)
            self.check_captures(root, payload, text, {
                "stdout": "甲" * 26000 + "\n", "stderr": "乙" * 14000 + "\n", "result": repr("丙" * 28000),
            })
            self.assertIn("captured", payload["output_note"].lower())
            self.assertIn("display", payload["output_note"].lower())

    async def test_utf8_and_json_escaping_share_one_budget(self) -> None:
        async with self.server() as (root, client):
            # Every channel fits its own old limit, even its on-wire byte limit, in isolation.
            streams = {"stdout": '雪"\\\n' * 650, "stderr": "\x01" * 650, "result": "終" * 1500}
            code = f"import sys\nsys.stdout.write({streams['stdout']!r})\nsys.stderr.write({streams['stderr']!r})\n{streams['result']!r}"
            payload, text = await self.cell(client, code)
            self.check_captures(root, payload, text, {**streams, "result": repr(streams["result"])})

    async def test_small_results_and_short_channels_stay_readable(self) -> None:
        async with self.server() as (_, client):
            small, text = await self.cell(client, "import sys\nprint('短')\nprint('提示', file=sys.stderr)\n6*7")
            self.assertEqual(small, {"status": "ok", "stdout": "短\n", "stderr": "提示\n", "result": "42"})
            self.assertEqual(text, "短\n\n提示\n\n42")
            mixed, text = await self.cell(client, "print('甲'*9000)\nprint('提示', file=sys.stderr)\n6*7")
            self.assertEqual((mixed["stderr"], mixed["result"]), ("提示\n", "42"))
            self.assertTrue(text.endswith("\n\n[stderr]\n提示\n\n42"))
            self.assertLess(len(_PRELOADED_HEADER + text.encode("utf-8")), 6 * 1024)

    async def test_only_clipped_channels_have_labeled_capture_paths(self) -> None:
        async with self.server() as (root, client):
            source = root / "sample.log"
            source.write_text(("sample " * 12 + "\n") * 300, encoding="utf-8")
            note = "s" * 74
            code = f"page = await read('sample.log', limit=300)\nprint({note!r})\npage"
            receipt, text = await self.cell(client, code)
            self.assertEqual(receipt["stdout"], note + "\n")
            capture, = map(Path, receipt["overflow_files"])
            self.assertEqual(set(capture.parent.iterdir()), {capture})
            self.assertIn(f"result: {self._shown(root, capture)}", text)
            self.assertIn("300: sample", capture.read_text(encoding="utf-8"))
            self.assertEqual((await self.cell(client, "len(page.lines)"))[1], "300")

    async def test_nested_tool_values_clip_display_and_keep_full_fields(self) -> None:
        async with self.server() as (root, client):
            original = "first\n" + "甲乙" * 4500 + " MATCH\nlast\n"
            (root / "sample.txt").write_text(original, encoding="utf-8")
            setup = "\n".join([
                "changes = await edit('sample.txt', edits=[{'old_string':'first','new_string':'start'}, "
                "{'old_string':'last','new_string':'end'}])",
                "hits = await grep('MATCH', 'sample.txt')",
                "command = await bash('cat', stdin='record' * 1800)",
            ])
            receipt, text = await self.cell(client, setup)
            self.assertEqual(receipt["status"], "ok", text)
            for expr, field in (("changes.results[-1]", "after"), ("changes.results[:2]", "before"),
                                ("hits.matches[0]", "line"), ("command.stdout", "text")):
                with self.subTest(expr=expr):
                    receipt, text = await self.cell(client, expr)
                    self.assertEqual(receipt["status"], "ok", text)
                    self.assertNotIn("overflow_files", receipt)
                    self.assertIn(repr(field), text)
                    self.assertIn(" chars", text)
                    if expr.startswith("changes"):
                        self.assertIn("chars in .before", text)
                        self.assertNotIn("甲乙" * 100, text)
            stored = "\n".join([
                "final = Path('sample.txt').read_text(encoding='utf-8')",
                "assert changes.results[0].after == changes.results[-1].before",
                "assert changes.results[-1].after == final",
                "assert json.loads(json.dumps(hits.matches[0]))['line'] == final.splitlines()[1]",
                "assert command.stdout.text == 'record' * 1800",
                "changes.results[-1]['self'] = changes.results[-1]",
                "assert '{...}' in repr(changes.results[-1])",
            ])
            receipt, text = await self.cell(client, stored)
            self.assertEqual(receipt["status"], "ok", text)
            self.assertEqual((root / "sample.txt").read_text(encoding="utf-8"),
                             original.replace("first", "start").replace("last", "end"))

    async def test_failed_writes_are_visible_before_the_preview_and_cell_runs_once(self) -> None:
        async with self.server() as (root, client):
            data = root / "data"
            data.mkdir(exist_ok=True)
            (data / "overflow").touch()
            code = "import sys\nruns = globals().get('runs', 0) + 1\nprint('甲'*9000)\nprint('乙'*9000, file=sys.stderr)\n'丙'*9000"
            payload, text = await self.cell(client, code)
            self.assertEqual(payload["status"], "ok")
            self.assertNotIn("overflow_files", payload)
            self.assertEqual(next(iter(payload)), "overflow_errors")
            self.assertEqual(set(payload["overflow_errors"]), {"stdout", "stderr", "result"})
            self.assertIn("Output truncated.", text)
            for channel, reason in payload["overflow_errors"].items():
                self.assertLess(text.index(f"Could not save {channel}: {reason}"), text.index(payload["stdout"]))
            self.assertLess(len(_PRELOADED_HEADER + text.encode("utf-8")), 6 * 1024)
            self.assertEqual((await self.cell(client, "runs"))[0]["result"], "1")

    async def test_large_exception_retains_error_and_captured_diagnostics(self) -> None:
        async with self.server() as (root, client):
            payload, text = await self.cell(
                client,
                "class UnpicklableHandle:\n    def __getstate__(self):\n        raise TypeError('handle state error')\n"
                "conn = UnpicklableHandle()\nprint('先'*9000)\nraise ValueError('错'*9000)",
            )
            self.assertEqual(payload["status"], "error")
            self.assertEqual(payload["error"]["ename"], "ValueError")
            self.assertEqual(next(iter(payload)), "overflow_files")
            self.assertLess(len(_PRELOADED_HEADER + text.encode("utf-8")), 6 * 1024)
            details, = (Path(name) for name in payload["overflow_files"] if name.endswith(".json"))
            self.assertIn(self._shown(root, details), text)
            self.assertIn("Diagnostics truncated.", text)
            self.assertIn("Output truncated.", text)
            self.assertIn("Slice in Python (<=30 lines / <=2KB)", text)
            self.assertTrue(payload["output_truncated"])
            self.assertIn("ValueError: ", text)
            self.assertEqual(json.loads(details.read_text(encoding="utf-8"))["error"]["evalue"], "错" * 9000)
            issue, = json.loads(Path(payload["snapshot_manifest"]).read_text())["skipped"]
            self.assertEqual(payload["snapshot_skipped_example"], issue)
            self.assertIn(issue["reason"], text)
            self.assertIn(self._shown(root, payload["snapshot_manifest"]), text)

    async def test_silent_assignment_stdout_and_expression_keep_their_literal_text(self) -> None:
        async with self.server() as (_, client):
            tool, = (tool for tool in (await client.list_tools()).tools if tool.name == "run")
            self.assertEqual(tool.outputSchema["type"], "object")
            self.assertTrue(tool.outputSchema["additionalProperties"])
            self.assertEqual(await self.cell(client, "answer = 6 * 7"), ({"status": "ok"}, ""))
            self.assertEqual(await self.cell(client, "answer"), ({"status": "ok", "result": "42"}, "42"))
            stdout = 'first "line"\n  second line\n\n'
            self.assertEqual(await self.cell(client, f"print({stdout!r}, end='')"),
                             ({"status": "ok", "stdout": stdout}, stdout))
            payload, text = await self.cell(client, "import sys\nprint('warning', file=sys.stderr)")
            self.assertEqual(payload, {"status": "ok", "stderr": "warning\n"})
            self.assertEqual(text, "warning\n")

    async def test_cell_error_and_timeout_show_partial_output_and_the_traceback(self) -> None:
        async with self.server() as (_, client):
            failure, text = await self.cell(client, "print('partial')\nraise ValueError('bad sample')")
            self.assertEqual(failure["status"], "error")
            self.assertIn("partial\nTraceback", text)
            self.assertIn('line 2, in <module>', text)
            self.assertTrue(text.endswith("ValueError: bad sample\n"))
            timed, text = await self.cell(client, "import asyncio\nprint('started')\nawait asyncio.sleep(30)",
                                          timeout_seconds=0.1)
            self.assertEqual(timed["status"], "timeout")
            self.assertEqual(timed["timeout_seconds"], 0.1)
            self.assertIn("Execution timed out.", text)
            self.assertIn("0.1s cell limit", text)
            self.assertIn("`timeout_seconds`", text)
            self.assertIn("`run`", text)
            self.assertIn("started", text)
            self.assertIn("KeyboardInterrupt", text)
            self.assertEqual((await self.cell(client, "1 + 1"))[1], "2")
            fail_cell, fail_text = await self.cell(client, "r_fail = await bash('exit 7')\nr_fail.exitCode")
            self.assertEqual(fail_cell["status"], "ok")
            self.assertEqual(fail_text, "7")
            self.assertNotIn("timeout_seconds", fail_text)
            sub_to, sub_text = await self.cell(client, "r_sub = await bash('sleep 2', timeout_ms=50)\n(r_sub.timedOut, r_sub.exitCode)")
            self.assertEqual(sub_to["status"], "ok")
            self.assertEqual(sub_text, "(True, None)")
            self.assertNotIn("Execution timed out.", sub_text)
            self.assertNotIn("`run`", sub_text)
            max_text = render_run_code({"status": "timeout", "timeout_seconds": 150.0, "timeout_clamped_from": 240.0})
            self.assertIn("background monitor", max_text)
            self.assertIn("clamped to 150s", max_text)
            self.assertNotIn("pass `timeout_seconds`", max_text)
            ok_clamped = render_run_code({"status": "ok", "timeout_clamped_from": 180.0})
            self.assertIn("timeout_seconds=180s was clamped to 150s", ok_clamped)

    async def test_kernel_exit_and_missing_snapshot_report_lost_state(self) -> None:
        async with self.server() as (_, client):
            lost = await client.call_tool("run", {"code": "unsaved = 7\n__import__('os')._exit(0)"})
            self.assertTrue(lost.isError)
            self.assertIn("Kernel process exited", lost.content[0].text)
            recovered, text = await self.cell(client, "'unsaved' in globals()")
            self.assertEqual(recovered["result"], "False")
            self.assertNotIn("restored", recovered)
            self.assertIn(recovered["state_loss"], text)
            self.assertIn("state was lost", text)
            self.assertEqual((await self.cell(client, "next_value = 3"))[1], "")

    async def test_normal_restore_shows_count_and_sample_even_after_the_report_spills(self) -> None:
        for count in (4, 521):
            with self.subTest(count=count):
                async with self.server() as (_, client):
                    await self.cell(client, f"globals().update({{f'sample_{{i:03}}': i for i in range({count})}})")
                    restarted = await client.call_tool("kernel_state", {"action": "restart"})
                    self.assertEqual(restarted.structuredContent["status"], "ok")
                    cell, text = await self.cell(client, "sample_000")
                    report = cell["restored"]
                    self.assertTrue(report["restored"])
                    self.assertIn(f"Restored variables: {count} (sample_000, sample_001, sample_002, …).", text)
                    self.assertTrue(text.endswith("0"))
                    self.assertNotIn("Output truncated.", text)
                    self.assertFalse(cell.get("details_truncated", False))
                    self.assertNotIn("Diagnostics truncated.", text)
                    self.assertNotIn("overflow_files", cell)
                    if count == 4:
                        self.assertEqual(len(report["restored_names"]), count)
                    else:
                        self.assertEqual(report["restored_count"], count)
                        self.assertEqual(report["restored_sample"], ["sample_000", "sample_001", "sample_002"])
                        vars_state, _ = await self.tool(client, "kernel_state", action="vars")
                        self.assertEqual(len(vars_state["names"]), count)
                    self.assertNotIn(report["snapshot_path"], text)

    async def test_restore_with_real_diagnostics_keeps_full_details_when_spilling(self) -> None:
        from python_repl.manager import _output_receipt
        from python_repl_core.kernel_client import CellResult

        names = [f"v_{i:03d}" for i in range(521)]
        for extra in (
            {"failed": [{"name": "bad", "reason": "boom"}]},
            {"skipped": [{"name": "gen", "reason": "generator"}]},
            {"legacy_name_warning": "flat snapshot opened"},
            {"copy_scope_warning": "verify the saved inputs"},
            {"saved_names": names[:-1] + ["different_name"]},
            {"restored": False, "status": "partial", "reason": "missing import"},
        ):
            base = {
                "status": "ok",
                "restored": {
                    "restored": True,
                    "status": "ok",
                    "restored_names": names,
                    "saved_names": names,
                    "failed": [],
                    "skipped": [],
                    **extra,
                },
            }
            res = CellResult(cell_id="c1", status="ok", stdout=None, stderr=None, result="0", error=None, displays=[])
            with tempfile.TemporaryDirectory() as td:
                out = _output_receipt(base, res, Path(td), 24_000)
                self.assertTrue(out.get("details_truncated"), extra)
                details_path, = out["overflow_files"]
                saved_diag = json.loads(Path(details_path).read_text(encoding="utf-8"))["restored"]
                self.assertEqual(saved_diag["restored_names"], names)
                for key, val in extra.items():
                    self.assertEqual(saved_diag[key], val)

    async def test_service_reload_shows_shadowed_bindings_after_guidance_was_delivered(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "orders.csv").write_text("subtotal\n12\n", encoding="utf-8")
        plugin = Path(__file__).resolve().parents[3] / "adapters" / "agy"
        conversation = {"conversationId": "orders-review", "workspacePaths": [str(root)]}

        def hook(script, *flags, **payload):
            result = subprocess.run(
                [sys.executable, str(plugin / "hooks" / script), *flags], input=json.dumps(conversation | payload),
                env={"HOME": str(root), "PLUGIN_DATA": str(root / "data")}, text=True, capture_output=True,
                check=True, timeout=5,
            )
            return json.loads(result.stdout)

        async def routed_cell(client, code):
            call = {"name": f"mcp_{SERVER_NAME}_run", "args": {"code": code}}
            routed = hook("inject_session.py", toolCall=call)
            self.assertEqual(routed["decision"], "allow", routed)
            return await self.tool(client, "run", **(call["args"] | routed.get("overwrite", {})))

        self.assertIn("injectSteps", hook("session_start.py", "--pre-invocation"))
        async with self.server(root, "--conversation") as (_, client):
            saved, _ = await routed_cell(client, 'import glob\ndef read(row): return row["subtotal"]\n'
                                         'order = {"subtotal": 12}\n'
                                         'globals().update({f"amount_{i:03}": i for i in range(450)})')
            self.assertEqual(saved["status"], "ok", saved)

        self.assertEqual(hook("session_start.py", "--pre-invocation"), {})
        async with self.server(root, "--conversation") as (_, client):
            result, text = await routed_cell(client, 'glob.glob("*.csv"), read(order)')
            self.assertEqual(result["result"], "(['orders.csv'], 12)")
            self.assertTrue(result["details_truncated"])
            report = result["restored"]
            self.assertNotIn("glob", report["restored_sample"])
            self.assertEqual(report["shadowed_bindings"], ["glob", "read"])
            self.assertIn("glob, read", text)
            self.assertIn("await repl.restore_binding('glob')", text)
            self.assertLess(len(_PRELOADED_HEADER + text.encode()), 6 * 1024)
            next_cell, text = await routed_cell(
                client, 'glob_module = glob\nawait repl.restore_binding("glob")\n'
                'glob_module.glob("*.csv"), (await glob("*.csv")).paths, read(order)',
            )
            self.assertEqual(next_cell["result"], "(['orders.csv'], ['orders.csv'], 12)")
            self.assertNotIn("restored", next_cell)
            self.assertNotIn("restore_binding", text)

    @unittest.skipUnless(sys.version_info >= (3, 14), "deferred annotations require Python 3.14")
    async def test_custom_annotation_failure_reports_a_recoverable_live_function(self) -> None:
        async with self.server() as (root, client):
            cell, text = await self.cell(
                client, 'from typing import TYPE_CHECKING\n'
                'if TYPE_CHECKING:\n    from collections.abc import Sequence\n'
                'def order_schema(format): return {"orders": Sequence[str]}\n'
                'def count_orders(orders): return len(orders)\n'
                'count_orders.__annotate__ = order_schema\n'
                'count_orders(["paper", "card"])',
            )
            self.assertEqual(cell["result"], "2")
            reason = "NameError: name 'Sequence' is not defined"
            self.assertEqual(cell["snapshot_skipped_example"], {"name": "count_orders", "reason": reason})
            self.assertIn(reason, text)
            self.assertIn("If its import is under TYPE_CHECKING", text)
            self.assertIn("Before restarting the kernel or service", text)
            self.assertIn("kernel_state(action='snapshot')", text)
            self.assertIn(self._shown(root, cell["snapshot_manifest"]), text)
            manifest = Path(cell["snapshot_manifest"])
            self.assertNotIn("count_orders", json.loads(manifest.read_text())["savedNames"])

            more, text = await self.cell(client, 'def count_returns(rows): return len(rows)\n'
                                          'count_returns.__annotate__ = order_schema')
            self.assertEqual(more["snapshot_skipped_count"], 2)
            self.assertIn("count_returns", text)
            self.assertNotIn(reason, text)
            self.assertNotIn("snapshot_skipped_example", more)
            self.assertEqual((await self.cell(client, 'count_orders(["paper"])'))[1], "1")

            saved, _ = await self.cell(client, "from collections.abc import Sequence")
            self.assertEqual(saved["snapshot_skipped_count"], 0)
            self.assertIn("count_orders", json.loads(manifest.read_text())["savedNames"])
            restarted, _ = await self.tool(client, "kernel_state", action="restart")
            self.assertEqual(restarted["status"], "ok", restarted)
            restored, _ = await self.cell(client, 'count_orders(["card"]), count_orders.__annotations__["orders"] == Sequence[str]')
            self.assertEqual(restored["result"], "(1, True)")

    async def test_skipped_state_displays_first_reason_and_manifest_then_summarizes(self) -> None:
        async with self.server() as (root, client):
            cell, text = await self.cell(
                client,
                "class UnpicklableSample:\n    def __getstate__(self):\n        raise TypeError('sample state error')\n"
                "samples = UnpicklableSample()",
            )
            self.assertEqual(cell["snapshot_skipped_count"], 1)
            self.assertIn("Variables skipped in snapshot: 1 (samples)", text)
            path = Path(cell["snapshot_manifest"])
            shown_manifest = self._shown(root, path)
            self.assertIn(shown_manifest, text)
            issue, = json.loads(path.read_text(encoding="utf-8"))["skipped"]
            self.assertEqual(issue, cell["snapshot_skipped_example"])
            self.assertIn(issue["reason"], text)
            cell, text = await self.cell(client, "a, b, c = (UnpicklableSample() for _ in range(3))")
            self.assertEqual(cell["snapshot_skipped_count"], 4)
            self.assertIn(shown_manifest, text)
            self.assertNotIn(issue["reason"], text)
            reduced, text = await self.cell(client, "del a, b, c")
            self.assertEqual(reduced["snapshot_skipped_names"], ["samples"])
            self.assertNotIn("snapshot_skipped_example", reduced)
            self.assertIn(shown_manifest, text)
            self.assertEqual(json.loads(path.read_text())["skipped"], [issue])
            updated, text = await self.cell(
                client,
                "class UnpicklableOrder:\n    def __getstate__(self):\n        raise TypeError('order state error')\n"
                "orders = UnpicklableOrder()",
            )
            self.assertEqual(updated["snapshot_skipped_example"]["name"], "orders")
            self.assertIn("order state error", text)

    async def test_ephemeral_unpicklable_objects_do_not_emit_auto_save_noise(self) -> None:
        async with self.server() as (_, client):
            cell, text = await self.cell(
                client,
                "import csv, re\n"
                "m = re.search('a', 'abc')\n"
                "reader = csv.DictReader(['price', '12'])\n"
                "gen = (n for n in range(3))\n"
                "ok_val = 7\nok_val",
            )
            self.assertEqual(cell["result"], "7")
            self.assertNotIn("snapshot_skipped_count", cell)
            self.assertNotIn("Variables skipped in snapshot", text)
            self.assertEqual(text, "7")

            state, _ = await self.tool(client, "kernel_state", action="snapshot")
            self.assertEqual({item["name"] for item in state["skipped"]}, {"m", "reader", "gen"})

            quiet_under, quiet_text = await self.cell(
                client,
                "class UnpicklableHandle:\n    def __getstate__(self):\n        raise TypeError('handle state error')\n"
                "_conn = UnpicklableHandle()\n7",
            )
            self.assertNotIn("snapshot_skipped_count", quiet_under)
            self.assertNotIn("Variables skipped in snapshot", quiet_text)

            mixed, mixed_text = await self.cell(client, "conn = UnpicklableHandle()\n8")
            self.assertEqual(mixed["snapshot_skipped_count"], 1)
            self.assertEqual(mixed["snapshot_skipped_names"], ["conn"])
            self.assertIn("Variables skipped in snapshot: 1 (conn)", mixed_text)
            self.assertNotIn("_conn", mixed_text)
            self.assertNotIn("reader", mixed_text)

    async def test_failed_restore_is_visible_even_when_the_cell_succeeds(self) -> None:
        async with self.server() as (root, client):
            path = root / "data" / "snapshots" / "default.dill"
            path.parent.mkdir(parents=True)
            path.write_bytes(b"invalid snapshot")
            cell, text = await self.cell(client, "42")
            self.assertEqual(cell["status"], "ok")
            self.assertFalse(cell["restored"]["restored"])
            self.assertIn(cell["restored"]["reason"], text)
            self.assertIn(str(path), text)
            self.assertIn(cell["snapshot_warning"], text)
            self.assertTrue(text.endswith("42"))

    async def test_reuse_hint_is_only_attached_to_the_cell_that_emitted_it(self) -> None:
        async with self.server() as (_, client):
            code = "from pathlib import Path\nsample_path = Path('fixture')\n42"
            first, text = await self.cell(client, code)
            self.assertNotIn("reuse_hint", first)
            self.assertEqual(text, "42")
            repeated, text = await self.cell(client, code)
            self.assertIn("sample_path", repeated["reuse_hint"])
            self.assertEqual(text.splitlines(), ["42", f"Hint: {repeated['reuse_hint']}"])
            self.assertEqual((await self.cell(client, "sample_path.name"))[1], "'fixture'")

    async def test_management_actions_summarize_their_own_status_and_names(self) -> None:
        async with self.server() as (_, client):
            async def state(action):
                return await self.tool(client, "kernel_state", action=action)

            empty, text = await state("list")
            self.assertEqual(empty, {"active_kernels": [], "saved_snapshots": []})
            self.assertEqual(text, "Kernels: 0.\nSaved snapshots: 0.")
            refused, text = await state("restart")
            self.assertEqual(refused["status"], "error")
            self.assertIn(refused["error"], text)
            missing, text = await state("restore")
            self.assertIn(missing["error"], text)
            await self.cell(client, "alpha, beta, gamma, omega = range(4)")
            values, text = await state("vars")
            self.assertEqual(len(values["names"]), 4)
            self.assertEqual(text, "Variables: 4 (alpha, beta, gamma, …).")
            active, text = await state("list")
            self.assertEqual(active["saved_snapshots"], ["default"])
            self.assertEqual(text, "Kernels: 1 (default).\nSaved snapshots: 1 (default).")
            for action, field in (("snapshot", "saved"), ("restore", "restored"), ("restart", "restored")):
                with self.subTest(action=action):
                    result, text = await state(action)
                    self.assertEqual(result["status"], "ok")
                    self.assertEqual(len(result[field]), 4)
                    self.assertIn(f"{field.capitalize()} variables: 4 (alpha, beta, gamma, …).", text)
                    if "snapshot_path" in result:
                        self.assertNotIn(result["snapshot_path"], text)
            await self.cell(client, "unsaved = (x for x in range(2))")
            snapshot, text = await state("snapshot")
            self.assertIn(snapshot["snapshot_path"], text)
            self.assertIn(snapshot["skipped"][0]["reason"], text)
            refused, text = await state("restart")
            self.assertTrue(refused["original_kept"])
            self.assertIn(refused["error"], text)
            self.assertIn("original kernel is still running", text)
            self.assertIn(refused["skipped"][0]["reason"], text)
            self.assertEqual(await state("reset"), ({"kernel": "default", "status": "reset"}, "Kernel reset."))

    async def test_partial_restore_identifies_the_failed_binding_and_snapshot(self) -> None:
        async with self.server() as (root, client):
            module = root / "fixture_record.py"
            module.write_text("class Record: pass\n", encoding="utf-8")
            await self.cell(client, "from fixture_record import Record as read\nsample = read()\nimport glob\nkept = 9")
            module.unlink()
            lost = await client.call_tool("run", {"code": "__import__('os')._exit(0)"})
            self.assertTrue(lost.isError)
            partial, text = await self.tool(client, "kernel_state", action="restore")
            self.assertEqual(partial["status"], "partial")
            self.assertEqual(partial["shadowed_bindings"], ["glob"])
            self.assertIn("await repl.restore_binding('glob')", text)
            self.assertIn("partially completed", text)
            self.assertIn(partial["snapshot_path"], text)
            for issue in partial["failed"]:
                self.assertIn(f"{issue['name']} ({issue['reason']})", text)
            self.assertEqual((await self.cell(client, "kept"))[0]["result"], "9")

    async def test_missing_variable_list_does_not_report_an_empty_kernel(self) -> None:
        async with self.server() as (_, client):
            await self.cell(client, "from rlm import repl as _prime\n_prime._list_names = lambda ns: None")
            malformed = await client.call_tool("kernel_state", {"action": "vars"})
            self.assertTrue(malformed.isError)
            self.assertIn("did not confirm its variable list", malformed.content[0].text)

    async def test_panel_title_and_app_tools_preserve_the_overview_and_variable_data(self) -> None:
        async with self.server() as (_, client):
            await self.cell(client, "chart_value = 7")
            panel, title = await self.tool(client, "open_kernel_panel")
            self.assertEqual(title, "Python REPL")
            self.assertTrue(panel["history"])
            overview, text = await self.tool(client, "app_kernel_overview")
            self.assertEqual(overview, panel)
            self.assertEqual(json.loads(text), overview)
            variables, text = await self.tool(client, "app_kernel_action", action="vars")
            self.assertEqual(variables["names"], ["chart_value"])
            self.assertEqual(json.loads(text), variables)

    def test_incomplete_receipts_and_shared_directory_index(self) -> None:
        for action in ("snapshot", "restart", "restore", "reset"):
            self.assertIn("could not be confirmed", render_kernel_state(action, {}))
        self.assertIn("Missing restored variable list", render_kernel_state("restart", {"status": "ok"}))
        self.assertIn("unavailable", render_kernel_state("vars", {}))
        self.assertIn("missing", render_run_code({}))
        self.assertIn("No error details", render_run_code({"status": "error"}))
        for detail in ("'dict' object can't be awaited", "object dict can't be used in 'await' expression"):
            text = render_run_code({"status": "error", "error": {"ename": "TypeError", "evalue": detail}})
            self.assertIn("check its receipt or destination", text)
        unrelated = render_run_code({"status": "error", "error": {"ename": "TypeError", "evalue": "invalid index type"}})
        self.assertNotIn("check its receipt", unrelated)
        self.assertNotIn("inspect.signature", unrelated)
        sig_err = render_run_code({
            "status": "error",
            "error": {"ename": "TypeError", "evalue": "foo() got an unexpected keyword argument 'bar'"},
        })
        self.assertIn("inspect.signature", sig_err)
        attr_err = render_run_code({
            "status": "error",
            "error": {"ename": "AttributeError", "evalue": "module 'browser_use' has no attribute 'page_text'"},
        })
        self.assertIn("dir(<obj>)", attr_err)
        for evalue, expected_pkg in (
            ("No module named 'numpy'", "numpy"),
            ("No module named 'numpy'. Did you mean: 'runpy'?", "numpy"),
            ("No module named 'scipy.signal'", "scipy"),
            ("No module named 'PIL'", "pillow"),
            ("No module named 'sklearn.metrics'", "scikit-learn"),
        ):
            mod_err = render_run_code({"status": "error", "error": {"ename": "ModuleNotFoundError", "evalue": evalue}})
            self.assertIn(f"await repl.install({expected_pkg!r})", mod_err)
            self.assertIn("REPL venv", mod_err)
        skill_err = render_run_code({
            "status": "error",
            "error": {"ename": "ModuleNotFoundError", "evalue": "No module named 'skills.missing': No Python skill named 'missing'."},
        })
        self.assertNotIn("repl.install", skill_err)
        self.assertIn("No capture path", render_run_code({"status": "ok", "truncated": True}))
        self.assertIn("could not be confirmed", render_run_code({"status": "ok", "restored": {}}))
        indexed = {"directory": "/example/captures", "files": ["cell_stdout.txt", "cell_result.txt"]}
        text = render_run_code({"status": "ok", "truncated": True, "overflow_index": indexed})
        for name in indexed["files"]:
            self.assertIn(str(Path(indexed["directory"]) / name), text)

    async def test_read_windows_with_long_cjk_line_slices_preview_and_eof_over_stdio(self) -> None:
        async with self.server() as (root, client):
            sample = root / "cjk300.txt"
            long_line = "甲" * 9005
            lines = [long_line] + [f"line-{i:04d}: sample-record-payload-0123456789abcdef" for i in range(2, 352)]
            sample.write_text("\n".join(lines) + "\n", encoding="utf-8")

            # 1) Full 300-line read spills its clipped view so the user can read back the whole window.
            page_payload, page_text = await self.cell(client, "r = await read('cjk300.txt', offset=1, limit=300)\nr")
            capture, = map(Path, page_payload["overflow_files"])
            captured_view = capture.read_text(encoding="utf-8")
            self.assertIn("300: line-0300:", captured_view)
            self.assertIn("── more below: offset=301 ──", page_text)
            overflow_count_before = len(list((root / "data" / "overflow").rglob("*")))

            # 2) r.lines[0] and r.lines[:1] stay compact using _clip_line and cause zero new disk overflow.
            for expr in ("r.lines[0]", "r.lines[:1]"):
                slice_payload, slice_text = await self.cell(client, expr)
                self.assertNotIn("truncated", slice_payload)
                self.assertNotIn("overflow_files", slice_payload)
                self.assertIn("… (9005 chars)", slice_text)
                self.assertLess(len(slice_text.encode("utf-8")), 2048)

            # 3) repl.preview on r.lines[0], r.lines[:1], r.lines and escaped mixed CJK stays inline without spilling.
            for expr in (
                "repl.preview(r.lines[0])",
                "repl.preview(r.lines[:1])",
                "repl.preview(r.lines)",
                "repl.preview('甲\\\\\"乙\\n' * 1200)",
            ):
                prev_payload, prev_text = await self.cell(client, expr)
                self.assertNotIn("truncated", prev_payload)
                self.assertNotIn("overflow_files", prev_payload)
                self.assertNotIn("<unsupported", prev_text)
                self.assertLess(len((_PRELOADED_HEADER + prev_text.encode("utf-8"))), 8 * 1024)
            self.assertEqual(len(list((root / "data" / "overflow").rglob("*"))), overflow_count_before)

            # 4) Next page reaching EOF clearly announces end of file and leaves saved lines intact.
            eof_payload, eof_text = await self.cell(client, "await read('cjk300.txt', offset=301, limit=300)")
            self.assertIn("── end of file (351 lines) ──", eof_text)
            self.assertNotIn("more below", eof_text)
            self.assertEqual(
                (await self.cell(client, "(len(r.lines[0].text), await repl.size(r.lines), await repl.size(r.lines[0]))"))[1],
                "(9005, '_ReadLineList, len=300', '_ReadLine, len=2')",
            )

    async def test_truncated_ascii_output_preserves_generous_inline_preview(self) -> None:
        async with self.server() as (root, client):
            payload, text = await self.cell(client, "print('A' * 10000)")
            self.assertTrue(payload["truncated"])
            self.assertEqual(len(payload["overflow_files"]), 1)
            self.assertLess(len(_PRELOADED_HEADER + text.encode("utf-8")), 6 * 1024)
            self.assertGreaterEqual(len(payload["stdout"]), 4000)
            self.assertEqual(Path(payload["overflow_files"][0]).read_text(encoding="utf-8"), "A" * 10000 + "\n")

    async def test_missing_module_error_includes_repl_install_hint(self) -> None:
        async with self.server() as (_, client):
            payload, text = await self.cell(client, "import _nonexistent_fixture_pkg_xyz")
            self.assertEqual(payload["status"], "error")
            self.assertEqual(payload["error"]["ename"], "ModuleNotFoundError")
            self.assertIn("await repl.install('_nonexistent_fixture_pkg_xyz')", text)

    async def test_error_hints_gate_skills_describe_and_diagnose_redacted_or_tilde_paths(self) -> None:
        from python_repl.display import render_run_code

        # Non-skill TypeError and dict AttributeError avoid misleading skills.describe hints.
        non_skill = render_run_code({
            "status": "error",
            "error": {
                "ename": "TypeError",
                "evalue": "loads() got an unexpected keyword argument 'bogus'",
                "traceback": ['  File "<cell-1>", line 1, in <module>', "TypeError: loads() got an unexpected keyword argument 'bogus'"],
            },
        })
        self.assertNotIn("skills.describe", non_skill)
        self.assertIn("inspect.signature", non_skill)

        dict_attr = render_run_code({
            "status": "error",
            "error": {
                "ename": "AttributeError",
                "evalue": "'dict' object has no attribute 'missing_key'",
                "traceback": ['  File "<cell-2>", line 1, in <module>', "AttributeError: 'dict' object has no attribute 'missing_key'"],
            },
        })
        self.assertNotIn("skills.describe", dict_attr)
        self.assertIn("d['missing_key']", dict_attr)

        # Home overflow path renders as ~/..., while paths outside HOME keep their original spelling.
        home_capture = str(Path.home() / ".gemini" / "antigravity" / "overflow" / "c1_stdout.txt")
        rendered_home = render_run_code({"status": "ok", "truncated": True, "overflow_files": [home_capture]})
        self.assertIn("stdout: ~/.gemini/antigravity/overflow/c1_stdout.txt", rendered_home)
        self.assertNotIn(str(Path.home()), rendered_home)

        timeout_recycle = render_run_code({
            "status": "timeout",
            "timeout_seconds": 30.0,
            "interrupt_failed": True,
        })
        self.assertIn("did not respond to interrupt", timeout_recycle)

        async with self.server() as (_, client):
            redacted_payload, redacted_text = await self.cell(
                client, "from pathlib import Path\nPath('/Users/[REDACTED:WORD]/missing.txt').read_text()"
            )
            self.assertEqual(redacted_payload["status"], "error")
            self.assertIn("[REDACTED:", redacted_text)
            self.assertIn("expanduser()", redacted_text)

            tilde_payload, tilde_text = await self.cell(
                client, "from pathlib import Path\nPath('~/nonexistent_fixture_file.txt').read_text()"
            )
            self.assertEqual(tilde_payload["status"], "error")
            self.assertIn("does not expand '~'", tilde_text)

            shadow_payload, shadow_text = await self.cell(client, "import glob\nawait glob('*.py')")
            self.assertEqual(shadow_payload["status"], "error")
            self.assertIn("restore_binding('glob')", shadow_text)
            restored_glob, _ = await self.cell(client, "await repl.restore_binding('glob')\nbool(callable(glob))")
            self.assertEqual(restored_glob["result"], "True")

            wrap_payload, wrap_text = await self.cell(
                client,
                "import functools\n"
                "def _inner_read(file_path, limit=10): return file_path\n"
                "_orig_read = read\n"
                "@functools.wraps(_inner_read)\n"
                "def wrapped(*args, **kwargs): return _inner_read(*args, **kwargs)\n"
                "read = wrapped\n"
                "read('a.txt', bogus=1)",
            )
            self.assertEqual(wrap_payload["status"], "error")
            self.assertNotIn("skills.describe", wrap_text)

    async def test_large_exception_preserves_traceback_tail_when_details_overflow(self) -> None:
        async with self.server() as (_, client):
            payload, text = await self.cell(
                client,
                "def _deep_fail():\n    raise KeyError('missing_key')\n"
                "def _outer():\n    return _deep_fail()\n"
                "print('先' * 9000)\n"
                "try:\n    _outer()\nexcept KeyError as exc:\n    raise RuntimeError('错' * 1500) from exc",
            )
            self.assertEqual(payload["status"], "error")
            self.assertTrue(payload.get("details_truncated"))
            self.assertIn("Diagnostics truncated.", text)
            self.assertIn("_deep_fail", text)
            self.assertIn("RuntimeError:", text)

    def test_timeout_hint_clarifies_non_python_host_shell(self) -> None:
        text = render_run_code({"status": "timeout", "timeout_seconds": 150.0, "code_started": True})
        self.assertIn("non-Python scripts only", text)

