"""Verify python-repl CLI, standalone MCP mode, and host adapter manifests."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

REPO_ROOT = Path(__file__).resolve().parents[3]


class CliAndAdaptersTests(unittest.IsolatedAsyncioTestCase):
    def test_doctor_and_adapter_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ, "PYTHON_REPL_DATA_DIR": tmp, "PYTHON_REPL_GUARD_POLICY": str(Path(tmp) / "guards.json")}
            proc = subprocess.run([sys.executable, "-m", "python_repl.cli", "doctor"], capture_output=True, text=True, env=env, check=True)
            info = json.loads(proc.stdout)
            self.assertIn("vendor_dir", info)
            self.assertIn("uv", info)
            self.assertFalse(info["guard_policy_exists"])
        self.assertTrue((REPO_ROOT / "adapters/pi/package.json").is_file())
        self.assertTrue((REPO_ROOT / "adapters/pi/index.ts").is_file())
        self.assertTrue((REPO_ROOT / "adapters/agy/plugin.json").is_file())
        self.assertTrue((REPO_ROOT / "adapters/agy/mcp_config.json").is_file())
        self.assertTrue((REPO_ROOT / "adapters/agy/hooks.json").is_file())
        self.assertTrue((REPO_ROOT / "adapters/agy/scripts/start_mcp.sh").is_file())
        self.assertEqual(sorted(p.name for p in (REPO_ROOT / "adapters").iterdir() if p.is_dir()), ["agy", "pi"])

    def test_proxy_subcommand_forwards_flags_like_conversation(self) -> None:
        from unittest.mock import patch
        from python_repl import cli

        captured: list[list[str]] = []
        with patch.object(cli, "_cmd_proxy", side_effect=lambda extra: (captured.append(extra), 0)[1]):
            self.assertEqual(cli.main(["proxy", "--conversation"]), 0)
            self.assertEqual(cli.main(["proxy", "--", "--conversation", "--extra"]), 0)
        self.assertEqual(captured, [["--conversation"], ["--conversation", "--extra"]])

    async def test_standalone_mcp_cli_persists_state_with_explicit_kernel(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = {
                **os.environ,
                "PYTHON_REPL_DATA_DIR": tmp,
                "PYTHONPATH": f"{REPO_ROOT / 'packages/runtime/src'}{os.pathsep}{REPO_ROOT / 'packages/core/src'}",
            }
            params = StdioServerParameters(command=sys.executable, args=["-m", "python_repl.cli", "mcp"], cwd=tmp, env=env)
            async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as session:
                await session.initialize()
                r1 = await session.call_tool("run", {"code": "val = 21 * 2", "kernel": "pi-sess-1"})
                self.assertFalse(r1.isError, r1.content)
                r2 = await session.call_tool("run", {"code": "val", "kernel": "pi-sess-1"})
                self.assertEqual(r2.structuredContent["result"], "42")
                st = await session.call_tool("kernel_state", {"action": "vars", "kernel": "pi-sess-1"})
                self.assertIn("val", st.structuredContent["names"])
