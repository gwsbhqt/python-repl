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


    async def test_style_hint_relapses_after_two_hints(self) -> None:
        r1 = await self.mgr.run_code("# c1\na = 1", kernel="s1", cwd=self.workspace)
        self.assertIn("style_hint", r1)
        for _ in range(3):
            r = await self.mgr.run_code("# c\na = 1", kernel="s1", cwd=self.workspace)
        self.assertIn("style_hint", r)
        for _ in range(4):
            quiet = await self.mgr.run_code("# q\na = 1", kernel="s1", cwd=self.workspace)
            self.assertNotIn("style_hint", quiet)
        relapse = await self.mgr.run_code("# r\na = 1", kernel="s1", cwd=self.workspace)
        self.assertIn("style_hint", relapse)

    async def test_subprocess_hint_and_no_string_false_positive(self) -> None:
        clean = await self.mgr.run_code("x = \"subprocess.run(['ls'])\"\nlen(x)", kernel="sp1", cwd=self.workspace)
        self.assertNotIn("subprocess_hint", clean)
        hit1 = await self.mgr.run_code("import subprocess\nsubprocess.run(['true'], check=True)\nprint('done')", kernel="sp1", cwd=self.workspace)
        self.assertIn("subprocess_hint", hit1)
        rendered = render_run_code(hit1)
        self.assertLess(rendered.index("Prefer await bash"), rendered.index("done"))
        hit2 = await self.mgr.run_code("from subprocess import call\ncall(['true'])", kernel="sp1", cwd=self.workspace)
        self.assertIn("subprocess_hint", hit2)
        for _ in range(4):
            quiet = await self.mgr.run_code("subprocess.run(['true'])", kernel="sp1", cwd=self.workspace)
            self.assertNotIn("subprocess_hint", quiet)
        relapse = await self.mgr.run_code("subprocess.run(['true'])", kernel="sp1", cwd=self.workspace)
        self.assertIn("subprocess_hint", relapse)

    async def test_reread_hint_respects_slices_and_mtime_changes(self) -> None:
        sample = self.workspace / "sample.txt"
        sample.write_text("alpha\nbeta\ngamma\n", encoding="utf-8")
        r1 = await self.mgr.run_code(f"doc = await read({str(sample)!r}, offset=1, limit=2)\nprint('first')", kernel="rr1", cwd=self.workspace)
        self.assertNotIn("reread_hint", r1)
        page2 = await self.mgr.run_code(f"doc2 = await read({str(sample)!r}, offset=3, limit=2)\nprint('p2')", kernel="rr1", cwd=self.workspace)
        self.assertNotIn("reread_hint", page2)
        dup = await self.mgr.run_code(f"doc3 = await read({str(sample)!r}, offset=1, limit=2)\nprint('dup')", kernel="rr1", cwd=self.workspace)
        self.assertIn("reread_hint", dup)
        rendered = render_run_code(dup)
        self.assertLess(rendered.index("Already read unchanged file"), rendered.index("dup"))
        sample.write_text("alpha-v2\nbeta\ngamma\n", encoding="utf-8")
        after_edit = await self.mgr.run_code(f"doc4 = await read({str(sample)!r}, offset=1, limit=2)\nprint('changed')", kernel="rr1", cwd=self.workspace)
        self.assertNotIn("reread_hint", after_edit)

        lit1 = await self.mgr.run_code(f"t = Path({str(sample)!r}).read_text()\nlen(t)", kernel="rr2", cwd=self.workspace)
        self.assertNotIn("reread_hint", lit1)
        lit2 = await self.mgr.run_code(f"t2 = Path({str(sample)!r}).read_text()\nlen(t2)", kernel="rr2", cwd=self.workspace)
        self.assertIn("reread_hint", lit2)

    async def test_reuse_hint_relapses_and_overflow_hint_for_bulk_print(self) -> None:
        setup = "target_dir = Path('fixture')"
        await self.mgr.run_code(setup, kernel="ru1", cwd=self.workspace)
        first = await self.mgr.run_code(setup + "\nprint('one')", kernel="ru1", cwd=self.workspace)
        self.assertIn("reuse_hint", first)
        rendered = render_run_code(first)
        self.assertLess(rendered.index("Hint:"), rendered.index("one"))
        for _ in range(4):
            quiet = await self.mgr.run_code(setup, kernel="ru1", cwd=self.workspace)
            self.assertNotIn("reuse_hint", quiet)
        relapse = await self.mgr.run_code(setup, kernel="ru1", cwd=self.workspace)
        self.assertIn("reuse_hint", relapse)

        big_text = await self.mgr.run_code("from types import SimpleNamespace\nobj = SimpleNamespace(text='a' * 20000)\nprint(obj.text)", kernel="ov1", cwd=self.workspace)
        self.assertIn("overflow_hint", big_text)
        big_json = await self.mgr.run_code("print(json.dumps({'k': 'b' * 20000}))", kernel="ov1", cwd=self.workspace)
        self.assertIn("overflow_hint", big_json)
        plain_big = await self.mgr.run_code("print('c' * 20000)", kernel="ov1", cwd=self.workspace)
        self.assertNotIn("overflow_hint", plain_big)
        from python_repl.manager import _is_bulk_print
        for yes in ("print(doc.text)", "print(json.dumps(x))", "print('k=', doc.text)"):
            self.assertTrue(_is_bulk_print(yes), yes)
        for no in ("print(doc.text[:1500])", "print(len(doc.text))", "print(len(json.dumps(x)))", "print(doc.text.splitlines()[:10])", "print(doc.text.count('a'))"):
            self.assertFalse(_is_bulk_print(no), no)

    def test_hints_render_above_stdout_and_read_many_dict_documented(self) -> None:
        repo_root = Path(__file__).resolve().parents[3]
        disp = (repo_root / "packages/runtime/src/python_repl/display.py").read_text(encoding="utf-8")
        stdout_pos = disp.index('stdout = receipt.get("stdout")')
        for key in ("overflow_hint", "style_hint", "import_hint", "subprocess_hint", "reread_hint", "reuse_hint"):
            self.assertLess(disp.index(f'receipt.get("{key}")'), stdout_pos, key)
        ag_text = (repo_root / "adapters/agy/rules/AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("dict[path, result]", ag_text)
        pi_text = (repo_root / "adapters/pi/rules/REPL.md").read_text(encoding="utf-8")
        self.assertIn("`.files` dict", pi_text)


if __name__ == "__main__":
    unittest.main()
