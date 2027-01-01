from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

from python_repl.display import render_run_code
from python_repl.manager import KernelManager
from python_repl.protocol.mcp_server import _PREBOUND_LIST
from python_repl_core.prelude import NAMES


class ImportHintTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self._tmp.name)
        self.mgr = KernelManager(data_dir=self.workspace / "data")
        self.mgr.auto_snapshot = False

    async def asyncTearDown(self) -> None:
        await self.mgr.shutdown_all()
        self._tmp.cleanup()

    async def test_prebound_and_repeat_imports_emit_top_hint(self) -> None:
        r1 = await self.mgr.run_code("import os\nfrom pathlib import Path\nprint('hi')", kernel="k1", cwd=self.workspace)
        self.assertEqual(r1["status"], "ok")
        self.assertIn("import_hint", r1)
        self.assertIn("os, Path", r1["import_hint"])
        self.assertIn("Skip re-importing", r1["import_hint"])
        rendered = render_run_code(r1)
        self.assertLess(rendered.index("Redundant import"), rendered.index("hi"))

        r2 = await self.mgr.run_code("import json\nfrom collections import Counter\nimport re\nimport sys\nimport time\nfrom collections import defaultdict\nfrom datetime import timedelta, timezone\nimport asyncio", kernel="k1", cwd=self.workspace)
        self.assertIn("import_hint", r2)
        for name in ("json", "Counter", "re", "sys", "time", "defaultdict"):
            self.assertIn(name, r2["import_hint"])
        self.assertIn(", ...", r2["import_hint"])

    async def test_non_prebound_repeat_and_dotted_and_mixed(self) -> None:
        first = await self.mgr.run_code("from datetime import datetime\nimport urllib.request\nimport inspect", kernel="k2", cwd=self.workspace)
        self.assertNotIn("import_hint", first)

        second = await self.mgr.run_code("from datetime import datetime\nimport urllib.request\nimport inspect", kernel="k2", cwd=self.workspace)
        self.assertIn("import_hint", second)
        self.assertIn("datetime", second["import_hint"])
        self.assertIn("urllib.request", second["import_hint"])
        self.assertIn("inspect", second["import_hint"])

        mixed = await self.mgr.run_code("import os, math\nmath.pi", kernel="k2", cwd=self.workspace)
        self.assertIn("import_hint", mixed)
        self.assertIn("os", mixed["import_hint"])
        self.assertNotIn("math", mixed["import_hint"])
        self.assertIn("Import only new names", mixed["import_hint"])

    async def test_zero_false_positives_for_shadow_alias_local_and_restart(self) -> None:
        await self.mgr.run_code("from datetime import datetime", kernel="k3", cwd=self.workspace)
        for code in (
            "import datetime",
            "from pathlib import Path as P",
            "def f():\n    import json\n    return json.dumps({})\nf()",
            "try:\n    import os\nexcept ImportError:\n    pass",
            "from __future__ import annotations",
            "del os\nimport os",
            "import math",
        ):
            r = await self.mgr.run_code(code, kernel="k3", cwd=self.workspace)
            self.assertEqual(r["status"], "ok", (code, r))
            self.assertNotIn("import_hint", r, code)

        await self.mgr.run_code("re = 123", kernel="k3", cwd=self.workspace)
        shadowed = await self.mgr.run_code("import re", kernel="k3", cwd=self.workspace)
        self.assertNotIn("import_hint", shadowed)

        await self.mgr.kernel_state("restart", kernel="k3")
        after_restart = await self.mgr.run_code("import math", kernel="k3", cwd=self.workspace)
        self.assertIn("import_hint", after_restart)
        await self.mgr.kernel_state("reset", kernel="k3")
        after_reset = await self.mgr.run_code("import math", kernel="k3", cwd=self.workspace)
        self.assertNotIn("import_hint", after_reset)

    async def test_rate_limit_and_error_suppression_and_truncation(self) -> None:
        err = await self.mgr.run_code("import os\n1 / 0", kernel="k4", cwd=self.workspace)
        self.assertEqual(err["status"], "error")
        self.assertNotIn("import_hint", err)

        r1 = await self.mgr.run_code("import os", kernel="k4", cwd=self.workspace)
        r2 = await self.mgr.run_code("import os", kernel="k4", cwd=self.workspace)
        self.assertIn("import_hint", r1)
        self.assertIn("import_hint", r2)
        for _ in range(4):
            quiet = await self.mgr.run_code("import os", kernel="k4", cwd=self.workspace)
            self.assertNotIn("import_hint", quiet)
        reminder = await self.mgr.run_code("import os", kernel="k4", cwd=self.workspace)
        self.assertIn("import_hint", reminder)

        big = await self.mgr.run_code("from pathlib import Path\nprint('x' * 20000)", kernel="k5", cwd=self.workspace)
        self.assertIn("import_hint", big)
        self.assertTrue(big.get("truncated"))
        rendered = render_run_code(big)
        self.assertLess(rendered.index("Redundant import"), rendered.index("xxxxxxxx"))

    def test_rules_and_mcp_description_match_prelude_names(self) -> None:
        repo_root = Path(__file__).resolve().parents[3]
        for rel in ("adapters/agy/rules/AGENTS.md", "adapters/pi/rules/REPL.md"):
            text = (repo_root / rel).read_text(encoding="utf-8")
            for name in (*NAMES, "asyncio", "ToolCallError"):
                self.assertIn(f"`{name}`", text, (rel, name))
        for name in (*NAMES, "asyncio", "ToolCallError"):
            self.assertIn(name, _PREBOUND_LIST, name)


if __name__ == "__main__":
    unittest.main()
