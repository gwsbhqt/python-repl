"""Tests for python_repl.health and KernelManager health tracking."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
CORE_SRC = ROOT.parent / "core" / "src"
for p in (str(SRC), str(CORE_SRC)):
    if p not in sys.path:
        sys.path.insert(0, p)

from python_repl.protocol.health import HEALTH_FILENAME, check_server_health, write_server_health
from python_repl.manager import KernelManager
from python_repl_core.kernel_client import KernelProtocolError


class ServerHealthTests(unittest.TestCase):
    def test_check_server_health_states(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            self.assertEqual(check_server_health(data_dir)["status"], "unknown")
            self.assertIsNone(check_server_health(data_dir)["healthy"])

            write_server_health(data_dir, status="ready", pid=os.getpid(), source_mtime=123.0)
            ready = check_server_health(data_dir)
            self.assertTrue(ready["healthy"])
            self.assertTrue(ready["pid_alive"])
            self.assertEqual(ready["status"], "ready")
            self.assertEqual(ready["pid"], os.getpid())

            write_server_health(data_dir, status="error", pid=os.getpid(), error="Kernel process exited")
            err = check_server_health(data_dir)
            self.assertFalse(err["healthy"])
            self.assertTrue(err["pid_alive"])
            self.assertEqual(err["status"], "error")
            self.assertEqual(err["error"], "Kernel process exited")

            write_server_health(data_dir, status="ready", pid=99999999)
            dead = check_server_health(data_dir)
            self.assertFalse(dead["healthy"])
            self.assertFalse(dead["pid_alive"])
            self.assertEqual(dead["status"], "dead")

            (data_dir / HEALTH_FILENAME).write_text("{corrupt", encoding="utf-8")
            self.assertEqual(check_server_health(data_dir)["status"], "unknown")


class KernelManagerHealthTests(unittest.IsolatedAsyncioTestCase):
    async def test_manager_records_error_and_ready_health(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            mgr = KernelManager(data_dir=data_dir)
            with patch("python_repl.manager.KernelClient") as client_cls:
                client = client_cls.return_value
                client.start.side_effect = KernelProtocolError("Kernel process exited")
                async def _noop():
                    return None
                client.shutdown = _noop

                with self.assertRaises(KernelProtocolError):
                    await mgr.run_code("1 + 1")

                health = check_server_health(data_dir)
                self.assertFalse(health["healthy"])
                self.assertEqual(health["status"], "error")
                self.assertIn("Kernel process exited", health["error"])

            mgr2 = KernelManager(data_dir=data_dir)
            res = await mgr2.run_code("1 + 1")
            self.assertEqual(res["status"], "ok")
            health2 = check_server_health(data_dir)
            self.assertTrue(health2["healthy"])
            self.assertEqual(health2["status"], "ready")
            await mgr2.shutdown_all()
