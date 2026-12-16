"""Exercise the shared standard-library prelude through the real AGY kernel and snapshots."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

from python_repl.manager import KernelManager
from python_repl_core.kernel_client import KernelClient


class KernelPreludeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.workspace = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.data = self.workspace / "data"

    def new_manager(self) -> KernelManager:
        manager = KernelManager(data_dir=self.data, skill_roots=[], project_skill_roots=[])
        self.addAsyncCleanup(manager.shutdown_all)
        return manager

    def saved_names(self) -> set[str]:
        manifest = self.data / "snapshots" / "default.manifest.json"
        return set(json.loads(manifest.read_text(encoding="utf-8"))["savedNames"])

    async def test_preview_displays_text_and_preserves_metadata_across_reload(self) -> None:
        manager = self.new_manager()
        whole = await manager.run_code("summary = repl.preview(['春', '夏', '秋'])\nsummary", cwd=self.workspace)
        self.assertEqual(whole["status"], "ok", whole)
        self.assertIn("whole in-memory value", whole["result"])
        self.assertIn("春", whole["result"])
        self.assertNotIn("upstream_completeness", whole["result"])

        limited = await manager.run_code("repl.preview([1, 2, 3], items=1)")
        self.assertIn("items_limit", limited["result"])
        generated = await manager.run_code("g = iter(['first', 'second'])\nrepl.preview(g)")
        self.assertIn("unsupported_type", generated["result"])
        self.assertEqual((await manager.run_code("next(g)"))["result"], "'first'")
        await manager.run_code("del g")

        await manager.shutdown_all()
        restored = await self.new_manager().run_code(
            "[summary['truncated'], summary['budget']['items'], summary['upstream_completeness'], summary['text']]",
            cwd=self.workspace,
        )
        self.assertEqual(restored["status"], "ok", restored)
        self.assertIn("[False, 20, 'not_checked',", restored["result"])
        self.assertIn("秋", restored["result"])

    async def test_search_lists_and_match_rows_use_retained_sizes_and_preview_budgets(self) -> None:
        (self.workspace / "订单.csv").write_text(
            "".join(f"已付款订单{i:05}\n" for i in range(12_001)), encoding="utf-8",
        )
        (self.workspace / "退货.csv").touch()
        manager = self.new_manager()
        manager.auto_snapshot = False
        result = await manager.run_code(
            'hits = (await grep("已付款", "订单.csv", scope="all", limit=12000)).matches\n'
            'paths = (await glob("*.csv")).paths\n'
            'limited = repl.preview(hits, items=3)\n'
            'print(await repl.size(hits), await repl.size(hits[0]), await repl.size(paths))\n'
            'print(limited["upstream_completeness"], repl.preview(paths)["upstream_completeness"])\n'
            'limited', cwd=self.workspace,
        )
        self.assertEqual(result["status"], "ok", result)
        self.assertIn("len=12000", result["stdout"])
        self.assertIn("len=3", result["stdout"])
        self.assertIn("len=2", result["stdout"])
        self.assertIn("incomplete not_checked", result["stdout"])
        self.assertIn("items_limit", result["result"])
        self.assertIn("incomplete search", result["result"].lower())
        self.assertIn("订单.csv", result["result"])
        self.assertIn("已付款订单00002", result["result"])
        self.assertNotIn("已付款订单00003", result["result"])
        self.assertNotIn("unsupported", result["result"])

        sample = await manager.run_code(
            'names = repl.preview(paths, items=1)\nrow = repl.preview(hits[0])\n'
            'first = repl.preview({"保留行": hits[:1]})\n'
            'print(names["truncated"], names["unsupported"], row["truncated"], first["truncated"])\n'
            'print(names["text"], row["text"])\nfirst'
        )
        self.assertEqual(sample["status"], "ok", sample)
        self.assertIn("True False False False", sample["stdout"])
        self.assertIn("已付款订单00000", sample["stdout"])
        self.assertIn("incomplete search", sample["result"].lower())
        self.assertNotIn("whole in-memory value", sample["result"])
        self.assertIn("保留行", sample["result"])

    async def test_search_previews_never_invoke_user_subclass_hooks(self) -> None:
        manager = self.new_manager()
        manager.auto_snapshot = False
        (self.workspace / "订单.csv").write_text("纸箱\n", encoding="utf-8")
        result = await manager.run_code(
            'hits = (await grep("纸箱", "订单.csv", scope="all")).matches\n'
            'def trap(*args): raise AssertionError("user hook ran")\n'
            'class UserList(type(hits)):\n    __repr__ = __len__ = __iter__ = __getitem__ = trap\n'
            'class UserRow(type(hits[0])):\n    __repr__ = __len__ = __iter__ = items = trap\n'
            'for value in (UserList([], "", False), UserRow()):\n'
            '    hits.append(value)\n'
            '    print(await repl.size(value), repl.preview(value)["unsupported"])\n'
            'repl.preview(hits)', cwd=self.workspace,
        )
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(result["stdout"], "UserList True\nUserRow True\n")
        self.assertIn("<unsupported UserList>", result["result"])
        self.assertIn("<unsupported UserRow>", result["result"])

    async def test_first_cell_uses_stdlib_without_adding_user_variables(self) -> None:
        manager = self.new_manager()
        cell = await manager.run_code(
            '''json.dumps([Path("data.csv").suffix, Counter("aba")["a"], defaultdict(int)["x"],
                        os.path.basename("a/b"), re.search("ok", "okay")[0], bool(sys.version),
                        callable(time.time), timezone.utc.utcoffset(None) == timedelta(0)])''',
            cwd=self.workspace,
        )
        self.assertEqual(cell["status"], "ok", cell)
        expected = json.dumps([".csv", 2, 0, "b", "ok", True, True, True])
        self.assertEqual(cell["result"], repr(expected))
        self.assertEqual((await manager.kernel_state("vars"))["names"], [])
        self.assertEqual((await manager.run_code("repl.vars()"))["result"], "[]")
        self.assertEqual(self.saved_names(), set())

    async def test_reuses_live_paths_and_looks_up_names_without_reading_values(self) -> None:
        manager = self.new_manager()
        for setup in ('repo = Path("first")', 'repo = Path("project")'):
            self.assertNotIn("reuse_hint", await manager.run_code(setup, cwd=self.workspace))
        await manager.run_code('def case_path(name):\n    return (repo / "tests" / name).as_posix()')
        self.assertEqual((await manager.run_code('case_path("sample")'))["result"], "'project/tests/sample'")
        self.assertEqual((await manager.run_code('repl.vars("rep")'))["result"], "['repo']")
        self.assertEqual((await manager.run_code('repl.vars("missing")'))["result"], "[]")

        same_path = 'from pathlib import Path\nrepo = Path("project")'
        duplicate = await manager.run_code(same_path)
        self.assertIn("`repo`", duplicate["reuse_hint"])
        self.assertNotIn("stdout", duplicate)
        self.assertNotIn("reuse_hint", await manager.run_code(same_path))
        separate = await manager.run_code(same_path, kernel="separate", cwd=self.workspace)
        self.assertNotIn("reuse_hint", separate)

    async def test_helper_lookup_displays_call_shape_without_expanding_defaults(self) -> None:
        manager = self.new_manager()
        await manager.run_code('def select_case(case, /, rows=list(range(2000)), *, strict=False):\n    return case')
        await manager.run_code('def other():\n    return None')
        found = await manager.run_code('await repl.helpers("select")')
        self.assertIn("list", found["result"].lower())
        self.assertIn("select_case(case, /, rows=..., *, strict=False)", found["result"])
        names = await manager.run_code('[item["name"] for item in await repl.helpers()]')
        self.assertEqual(names["result"], "['other', 'select_case']")

    async def test_helper_lookup_preserves_call_shapes_with_type_checking_only_imports(self) -> None:
        manager = self.new_manager()
        future = "from __future__ import annotations\n" if sys.version_info < (3, 14) else ""
        setup = await manager.run_code(
            future + 'from typing import TYPE_CHECKING\n'
            'if TYPE_CHECKING:\n    from collections.abc import Sequence\n'
            'def count_rows(rows: Sequence[str]) -> int:\n    return len(rows)\n'
            'def _probe_repo(path):\n    return path.name', cwd=self.workspace,
        )
        self.assertEqual(setup["status"], "ok", setup)
        for query, name, signature in (("", "count_rows", "count_rows(rows)"),
                                       ("count", "count_rows", "count_rows(rows)"),
                                       ("_probe_repo", "_probe_repo", "_probe_repo(path)")):
            with self.subTest(query=query):
                result = await manager.run_code(
                    f'matches = await repl.helpers({query!r})\n'
                    'isinstance(matches, list), len(matches), matches[0]["name"], matches[0]["signature"]'
                )
                self.assertEqual(result["status"], "ok", result)
                self.assertEqual(result["result"], repr((True, 1, name, signature)))

    async def test_prime_defaults_and_reserved_names_stay_out_but_user_bindings_survive(self) -> None:
        first = self.new_manager()
        await first.run_code('import asyncio', cwd=self.workspace)
        self.assertEqual(self.saved_names(), set())
        setup = await first.run_code(
            'def bash(amount): return amount * 2\nasyncio = {"orders": 3}\n'
            'order_count = asyncio["orders"]'
        )
        self.assertEqual(setup["status"], "ok", setup)
        self.assertEqual(self.saved_names(), {"bash", "asyncio", "order_count"})
        self.assertEqual(set((await first.kernel_state("vars"))["names"]), self.saved_names())
        await first.shutdown_all()

        second = self.new_manager()
        restored = await second.run_code('bash(order_count), asyncio["orders"]', cwd=self.workspace)
        self.assertEqual(restored["result"], "(6, 3)")
        self.assertEqual(restored["restored"]["shadowed_bindings"], ["asyncio", "bash"])
        default = await second.run_code(
            'price_for = bash\norders = asyncio\n'
            'await repl.restore_binding("bash")\nawait repl.restore_binding("asyncio")\n'
            'await asyncio.sleep(0)\n'
            '(await bash("printf ready")).stdout.text, price_for(4), orders["orders"]'
        )
        self.assertEqual(default["result"], "('ready', 8, 3)")
        self.assertEqual(self.saved_names(), {"price_for", "orders", "order_count"})

    async def test_user_helper_matching_a_new_builtin_survives_restoration(self) -> None:
        first = self.new_manager()
        await first.run_code('def read(): return "custom reader"', cwd=self.workspace)
        self.assertIn("read", self.saved_names())
        await first.shutdown_all()

        second = self.new_manager()
        restored = await second.run_code('read(), [entry["name"] for entry in await repl.helpers("read")]')
        self.assertEqual(restored["result"], "('custom reader', ['read'])")
        self.assertIn("read", restored["restored"]["restored_names"])
        self.assertEqual((await second.run_code('await repl.restore_binding("read")'))["status"], "ok")
        self.assertNotIn("read", self.saved_names())

    async def test_legacy_snapshot_only_reports_bindings_that_changed_the_installed_object(self) -> None:
        manager = self.new_manager()
        legacy = KernelClient(python_exe=sys.executable, vendor_dir=manager.vendor_dir,
                              compat_dir=manager.compat_dir, cwd=self.workspace)
        await legacy.start()
        try:
            seeded = await legacy.execute("import glob\nfrom python_repl.workbench.builtin_tools import ToolCallError")
            self.assertEqual(seeded.status, "ok", seeded.error)
            snapshots = self.data / "snapshots"
            saved = await legacy.snapshot(snapshots / "default.dill", snapshots / "default.manifest.json")
            self.assertEqual(set(saved["saved"]), {"glob", "ToolCallError"})
        finally:
            await legacy.shutdown()

        result = await manager.run_code('glob.glob("*.csv"), ToolCallError.__name__', cwd=self.workspace)
        self.assertEqual(result["result"], "([], 'ToolCallError')")
        self.assertEqual(set(result["restored"]["restored_names"]), {"glob", "ToolCallError"})
        self.assertEqual(result["restored"]["shadowed_bindings"], ["glob"])

    async def test_last_result_belongs_to_a_user_expression(self) -> None:
        manager = self.new_manager()
        empty = await manager.run_code("'_' in globals()", cwd=self.workspace)
        self.assertEqual(empty["result"], "False")

        first = await manager.run_code("entries = [3, 4, 7]\nentries")
        self.assertEqual(first["result"], "[3, 4, 7]")
        self.assertNotIn("result", await manager.run_code("total = sum(entries)"))
        printed = await manager.run_code("print(total)\nNone")
        self.assertEqual(printed["stdout"], "14\n")
        self.assertNotIn("result", printed)
        other = self.workspace / "another directory"
        other.mkdir()
        self.assertEqual((await manager.run_code("_ is entries", cwd=other))["result"], "True")

        await manager.shutdown_all()
        reopened = await self.new_manager().run_code("('_' in globals(), entries)", cwd=other)
        self.assertEqual(reopened["result"], "(False, [3, 4, 7])")

    async def test_user_rebindings_survive_a_restart_and_reimported_defaults_are_hidden(self) -> None:
        first = self.new_manager()
        initial = await first.run_code(
            'json = {"count": 7}\nPath = "report"\nrows = [4, 5]', cwd=self.workspace,
        )
        self.assertEqual(initial["status"], "ok", initial)
        self.assertEqual(set((await first.kernel_state("vars"))["names"]), {"json", "Path", "rows"})
        self.assertEqual((await first.run_code("repl.vars()"))["result"], "['Path', 'json', 'rows']")
        self.assertEqual(self.saved_names(), {"json", "Path", "rows"})
        await first.shutdown_all()

        second = self.new_manager()
        restored = await second.run_code('(json["count"], Path, Counter(rows)[5])', cwd=self.workspace)
        self.assertEqual(restored["result"], "(7, 'report', 1)")
        self.assertTrue(restored["restored"]["restored"])
        self.assertEqual(set(restored["restored"]["restored_names"]), {"json", "Path", "rows"})
        self.assertEqual((await second.run_code('import json\njson.loads("42")'))["result"], "42")
        self.assertEqual(set((await second.kernel_state("vars"))["names"]), {"Path", "rows"})
        self.assertEqual(self.saved_names(), {"Path", "rows"})

    async def test_preview_respects_default_utf8_byte_budget_and_read_lines_without_running_hooks(self) -> None:
        (self.workspace / "长中文.txt").write_text("甲" * 9005 + "\n短行\n", encoding="utf-8")
        manager = self.new_manager()
        result = await manager.run_code(
            'page = await read("长中文.txt")\n'
            'p_row = repl.preview(page.lines[0])\n'
            'p_slice = repl.preview(page.lines[:1])\n'
            'p_all = repl.preview(page.lines)\n'
            'p_mix = repl.preview("甲\\\\\\"乙\\n" * 1200)\n'
            'p_cjk_short = repl.preview("甲" * 3000)\n'
            'p_custom = repl.preview("a" * 5000, chars=4500)\n'
            'class EvilLines(type(page.lines)):\n'
            '    __repr__ = __len__ = __iter__ = __getitem__ = lambda *a: (_ for _ in ()).throw(AssertionError("hook ran"))\n'
            'class EvilLine(type(page.lines[0])):\n'
            '    __repr__ = __len__ = __iter__ = items = lambda *a: (_ for _ in ()).throw(AssertionError("hook ran"))\n'
            'p_evil = (repl.preview(EvilLines([]))["unsupported"], repl.preview(EvilLine())["unsupported"])\n'
            'from python_repl.bootstrap import _bound_preview_bytes, _preview_wire_bytes, _DEFAULT_PREVIEW_MAX_BYTES\n'
            'base = {"text": "abcdefghij" * 20, "truncated": False, "unsupported": False, "reasons": [], "type": "str", '
            '"budget": {"chars": 4000, "items": 20, "depth": 8}, "scope": "in_memory_value", '
            '"upstream_completeness": "not_checked", "note": "n"}\n'
            'hdr_bytes = _preview_wire_bytes(_bound_preview_bytes({**base, "truncated": True, "reasons": ["bytes_limit"], "text": ""}, max_bytes=10_000)._render())\n'
            'b1 = _bound_preview_bytes(dict(base), max_bytes=hdr_bytes + 1)\n'
            'b2 = _bound_preview_bytes(dict(base), max_bytes=hdr_bytes + 2)\n'
            'b3 = _bound_preview_bytes(dict(base), max_bytes=hdr_bytes + 3)\n'
            'b4 = _bound_preview_bytes(dict(base), max_bytes=hdr_bytes + 4)\n'
            '(p_row["truncated"], p_slice["truncated"], "bytes_limit" in p_mix["reasons"], '
            '_preview_wire_bytes(str(p_mix)) <= _DEFAULT_PREVIEW_MAX_BYTES, '
            'p_cjk_short["truncated"], p_cjk_short["reasons"], '
            'p_all["unsupported"], len(p_custom["text"]), p_custom["budget"], p_evil, '
            'await repl.size(page.lines), await repl.size(page.lines[0]), '
            '(b1["text"], _preview_wire_bytes(str(b1)) <= hdr_bytes + 1, '
            'b2["text"], _preview_wire_bytes(str(b2)) <= hdr_bytes + 2, '
            'b3["text"], _preview_wire_bytes(str(b3)) <= hdr_bytes + 3, '
            'b4["text"], _preview_wire_bytes(str(b4)) <= hdr_bytes + 4))',
            cwd=self.workspace,
        )
        self.assertEqual(result["status"], "ok", result)
        expected = (
            "(True, True, True, True, True, ['bytes_limit'], False, 4500, "
            "{'chars': 4500, 'items': 20, 'depth': 8}, (True, True), "
            "'_ReadLineList, len=2', '_ReadLine, len=2', "
            "('', True, '', True, '…', True, 'a…', True))"
        )
        self.assertEqual(result["result"], expected)
        # Saved metadata (including budget) survives snapshot reload cleanly.
        await manager.shutdown_all()
        reloaded = await self.new_manager().run_code(
            "(p_cjk_short['budget'], p_cjk_short['truncated'], p_cjk_short['reasons'])",
            cwd=self.workspace,
        )
        self.assertEqual(reloaded["status"], "ok", reloaded)
        self.assertEqual(reloaded["result"], "({'chars': 4000, 'items': 20, 'depth': 8}, True, ['bytes_limit'])")

    async def test_repl_discovery_repr_docstrings_bounded_vars_and_helper_sizes(self) -> None:
        manager = self.new_manager()
        setup = await manager.run_code(
            "import pydoc\n"
            "for i in range(35):\n"
            "    globals()[f'item_{i:02d}'] = 'X' * 500\n"
            "def _priv_fn(x):\n"
            "    return x\n"
            "all_vars = repl.vars()\n"
            "filtered = repl.vars('item_1')\n"
            "empty_h = await repl.helpers()\n"
            "priv_h = await repl.helpers('_priv')\n"
            "doc_txt = pydoc.render_doc(repl, renderer=pydoc.plaintext)\n"
            "(repr(repl), repr(all_vars), len(all_vars), isinstance(all_vars, list), "
            "repr(filtered), repr(empty_h), repr(priv_h), "
            "await repl.size(all_vars), repl.preview(all_vars)['unsupported'], "
            "await repl.size(priv_h), repl.preview(priv_h)['unsupported'], "
            "'Synchronous (no await)' in doc_txt, "
            "'return a bounded preview dict' in doc_txt)",
            cwd=self.workspace,
        )
        self.assertEqual(setup["status"], "ok", setup)
        self.assertIn("sync/await vars(query='') preview(value) helpers(query='') size(value, details=False)", setup["result"])
        self.assertIn("+18 more; filter with repl.vars('name')", setup["result"])
        self.assertNotIn("item_34", setup["result"])
        self.assertNotIn("XXXX", setup["result"])
        self.assertIn("repl.helpers('_')", setup["result"])
        self.assertIn("_priv_fn(x)", setup["result"])
        self.assertIn("_VarList, len=38", setup["result"])
        self.assertIn("_HelperList, len=1", setup["result"])
        self.assertTrue(setup["result"].endswith("False, '_HelperList, len=1', False, True, True)"))

        await manager.shutdown_all()
        reopened = await self.new_manager().run_code(
            "(len(all_vars), isinstance(all_vars, list), len(item_34), await repl.helpers('_priv'))",
            cwd=self.workspace,
        )
        self.assertEqual(reopened["status"], "ok", reopened)
        self.assertIn("(38, True, 500,", reopened["result"])
        self.assertIn("_priv_fn(x)", reopened["result"])

    async def test_vars_bounds_single_and_many_long_cjk_names_while_keeping_full_list_behavior(self) -> None:
        long_single = "极长中文_" + "甲" * 4000
        manager_one = self.new_manager()
        await manager_one.run_code(f"globals()[{long_single!r}] = 'only_val'", cwd=self.workspace)
        one_res = await manager_one.run_code("v1 = repl.vars()\nv1")
        self.assertEqual(one_res["status"], "ok", one_res)
        self.assertFalse(one_res.get("truncated", False), one_res)
        self.assertEqual(one_res.get("overflow_files", []), [])
        self.assertIn("long name(s) clipped; full names kept", one_res["result"])
        self.assertLess(len(one_res["result"].encode("utf-8")), 1024)
        check_one = await manager_one.run_code(
            f"saved_one = await repl.save_copy(v1[0])\n"
            "copy_one = await repl.read_copy(saved_one['copy_id'])\n"
            f"(isinstance(v1, list), len(v1), v1[0] == {long_single!r}, v1[:1] == [{long_single!r}], "
            f"repl.vars('极长中文') == [{long_single!r}], await repl.size(v1), repl.preview(v1)['unsupported'], "
            f"saved_one['saved'] == [{long_single!r}], saved_one['skipped'], "
            f"list(copy_one['values']) == [{long_single!r}], copy_one['values'][v1[0]])"
        )
        self.assertEqual(check_one["status"], "ok", check_one)
        self.assertEqual(
            check_one["result"],
            "(True, 1, True, True, True, '_VarList, len=1', False, True, [], True, 'only_val')",
        )
        await manager_one.shutdown_all()

        many_data = self.workspace / "data_many"
        manager_many = KernelManager(data_dir=many_data, skill_roots=[], project_skill_roots=[])
        self.addAsyncCleanup(manager_many.shutdown_all)
        long_names = [f"长变量_{i:02d}_" + "乙" * 200 for i in range(25)]
        await manager_many.run_code("\n".join(f"globals()[{name!r}] = {i}" for i, name in enumerate(long_names)), cwd=self.workspace)
        many_res = await manager_many.run_code("vm = repl.vars()\nvm")
        self.assertEqual(many_res["status"], "ok", many_res)
        self.assertFalse(many_res.get("truncated", False), many_res)
        self.assertEqual(many_res.get("overflow_files", []), [])
        self.assertIn("more; long name(s) clipped; full names kept; filter with repl.vars('name')", many_res["result"])
        self.assertLess(len(many_res["result"].encode("utf-8")), 2048)
        check_many = await manager_many.run_code(
            "saved_many = await repl.save_copy(*vm[:2])\n"
            "copy_many = await repl.read_copy(saved_many['copy_id'])\n"
            f"(isinstance(vm, list), len(vm), len(vm[0]), vm[:2] == {long_names[:2]!r}, "
            "len(repl.vars('长变量_24')), saved_many['saved'] == vm[:2], "
            "list(copy_many['values']) == vm[:2], "
            "[copy_many['values'][n] for n in vm[:2]], "
            "await repl.size(vm), repl.preview(vm)['unsupported'])"
        )
        self.assertEqual(check_many["status"], "ok", check_many)
        self.assertEqual(
            check_many["result"],
            "(True, 25, 207, True, 1, True, True, [0, 1], '_VarList, len=25', False)",
        )

    async def test_cross_end_await_preview_and_safe_size_contracts(self) -> None:
        manager = self.new_manager()
        res = await manager.run_code(
            "gen = (x for x in ['首项', '次项'])\n"
            "def long_txt_fn(s='字' * 10000): return s\n"
            "p_sync = repl.preview(['春', '夏'])\n"
            "p_async = await repl.preview(['春', '夏'])\n"
            "p_gen = await repl.preview(gen)\n"
            "p_cjk = await repl.preview('汉' * 3000)\n"
            "huge_int = 10 ** 5000\n"
            "calls = []\n"
            "class HostileMeta(type):\n"
            "    def __hash__(cls): calls.append('mhash'); raise AssertionError()\n"
            "    def __eq__(cls, o): calls.append('meq'); raise AssertionError()\n"
            "class Hostile(metaclass=HostileMeta):\n"
            "    def __repr__(self): calls.append('repr'); return 'H'\n"
            "    def __len__(self): calls.append('len'); return 99\n"
            "h = Hostile()\n"
            "s_list = await repl.size([1, 2, 3])\n"
            "s_list_info = await repl.size([1, 2, 3], details=True)\n"
            "s_huge = await repl.size(huge_int)\n"
            "s_huge_info = await repl.size(huge_int, details=True)\n"
            "s_over = await repl.size([0] * 200_000)\n"
            "s_over_info = await repl.size([0] * 200_000, details=True)\n"
            "s_gen = await repl.size(gen)\n"
            "s_hostile = await repl.size(h)\n"
            "s_wrapped = await repl.size([h])\n"
            "s_wrapped_info = await repl.size([h], details=True)\n"
            "h_long = (await repl.helpers('long_txt_fn'))[0]['signature']\n"
            "(p_sync == p_async, set(p_async.keys()) == {'text', 'truncated', 'unsupported', 'reasons', 'type', 'budget', 'scope', 'upstream_completeness', 'note'}, "
            "p_gen['unsupported'], p_cjk['truncated'], 'bytes_limit' in p_cjk['reasons'], next(gen), "
            "calls, isinstance(s_list, str), s_list, "
            "s_list_info == {'type': 'list', 'length': 3, 'chars': 9, 'over_budget': False, 'budget': 7500, 'status': 'exact', 'advice': s_list_info['advice']}, "
            "s_huge, s_huge_info['status'], s_huge_info['length'], s_huge_info['chars'], "
            "s_over, s_over_info['length'], s_over_info['over_budget'], s_over_info['status'], "
            "s_gen, s_hostile, s_wrapped, s_wrapped_info['length'], s_wrapped_info['status'], h_long, next(gen))",
            cwd=self.workspace,
        )
        self.assertEqual(res["status"], "ok", res)
        expected = (
            "(True, True, True, True, True, '首项', [], "
            "True, 'list, len=3', True, "
            "'int (size unknown)', 'unknown', None, None, "
            "'list, len=200000', 200000, True, 'over_budget', "
            "'generator', 'Hostile', 'list, len=1', 1, 'unknown', 'long_txt_fn(s=...)', '次项')"
        )
        self.assertEqual(res["result"], expected)

    async def test_builtin_tool_receipts_and_nested_copies_preview_and_size(self) -> None:
        (self.workspace / "a.txt").write_text("alpha\nbeta\ngamma\n", encoding="utf-8")
        (self.workspace / "b.txt").write_text("alpha one\nalpha two\nalpha three\n", encoding="utf-8")
        manager = self.new_manager()
        setup = await manager.run_code(
            "w_res = await write('created.txt', 'first line\\nsecond line\\n')\n"
            "e_res = await edit('created.txt', 'second', 'updated')\n"
            "r_res = await read('created.txt')\n"
            "Path('created.txt').unlink()\n"
            "from unittest.mock import patch\n"
            "from python_repl.workbench import builtin_tools\n"
            "with patch.object(builtin_tools, '_BASH_MAX_BYTES', 8192):\n"
            "    b_res = await bash('python3 -c \"print(\\'X\\' * 80000)\"')\n"
            "assert b_res.stdout.truncated and b_res.stdout.keptBytes == 8192\n"
            "spill = Path(b_res.stdout.spillPath)\n"
            "assert spill.stat().st_size == b_res.stdout.totalBytes\n"
            "spill.unlink()\n"
            "b_short = await bash('echo short-ok')\n"
            "g_full = await glob('*.txt')\n"
            "g_inc = await glob('*.txt', limit=1)\n"
            "gr_full = await grep('alpha', scope='all')\n"
            "gr_inc = await grep('alpha', 'b.txt', scope='all', limit=1)\n"
            "pv_res = repl.preview({'k': 1})\n"
            "save_rec = await repl.save_copy('w_res', 'e_res', 'r_res', 'b_short', 'g_full', 'gr_full', 'pv_res')\n"
            "cp_res = await repl.read_copy(save_rec['copy_id'])\n"
            "save_big = await repl.save_copy('b_res')\n"
            "cp_big = await repl.read_copy(save_big['copy_id'])\n"
            "receipts = [w_res, e_res, r_res, b_res, g_full, g_inc, gr_full, gr_inc, pv_res]\n"
            "pv_all = [repl.preview(x) for x in receipts]\n"
            "sz_short = [await repl.size(x) for x in receipts]\n"
            "sz_det = [await repl.size(x, details=True) for x in receipts]\n"
            "cp_pv = repl.preview(cp_res, chars=12000, depth=8)\n"
            "cp_big_pv = repl.preview(cp_big)\n"
            "cp_sz = await repl.size(cp_res)\n"
            "cp_det = await repl.size(cp_res, details=True)\n"
            "sv_sz = await repl.size(save_rec)\n"
            "sv_det = await repl.size(save_rec, details=True)\n"
            "assert all(not p['unsupported'] for p in pv_all), [p for p in pv_all if p['unsupported']]\n"
            "assert [p['type'] for p in pv_all] == [type(x).__name__ for x in receipts]\n"
            "assert pv_all[0]['text'].startswith('{') and 'operation' in pv_all[0]['text']\n"
            "assert 'results' in pv_all[1]['text']\n"
            "assert 'lines' in pv_all[2]['text'] and 'updated line' in pv_all[2]['text']\n"
            "assert 'stdout' in pv_all[3]['text'] and pv_all[3]['truncated']\n"
            "assert pv_all[4]['upstream_completeness'] == 'not_checked' and pv_all[5]['upstream_completeness'] == 'incomplete'\n"
            "assert pv_all[6]['upstream_completeness'] == 'not_checked' and pv_all[7]['upstream_completeness'] == 'incomplete'\n"
            "gr_unreadable = type(gr_full)(root=gr_full['root'], searchPath=gr_full['searchPath'], matches=[], total=0, outputCapped=False, scope='all', unreadable=[{'path': 'secret.txt', 'error': 'denied'}], skippedDirectories=[])\n"
            "assert repl.preview(gr_unreadable)['upstream_completeness'] == 'incomplete'\n"
            "assert 'matches' in pv_all[6]['text'] and 'lineNumber' in pv_all[6]['text']\n"
            "assert 'upstream_completeness' in pv_all[8]['text']\n"
            "assert sz_short == [f'{type(x).__name__}, len={dict.__len__(x)}' for x in receipts]\n"
            "for x, d in zip(receipts, sz_det):\n"
            "    assert d['type'] == type(x).__name__\n"
            "    assert d['length'] == dict.__len__(x)\n"
            "    assert d['chars'] is None and d['over_budget'] is None and d['status'] == 'unknown'\n"
            "assert not cp_pv['unsupported'] and 'matches' in cp_pv['text'] and 'paths' in cp_pv['text']\n"
            "assert 'stdout' in cp_pv['text'] and 'lines' in cp_pv['text']\n"
            "assert not cp_big_pv['unsupported'] and cp_big_pv['truncated'] and 'stdout' in cp_big_pv['text']\n"
            "assert cp_sz == 'ReadCopyResult, len=3' and cp_det['status'] == 'exact' and type(cp_det['chars']) is int\n"
            "assert sv_sz == 'SaveCopyResult, len=3' and sv_det['status'] == 'exact' and type(sv_det['chars']) is int\n"
            "'ok'",
            cwd=self.workspace,
        )
        self.assertEqual(setup["status"], "ok", setup)
        self.assertEqual(setup["result"], "'ok'")

        await manager.shutdown_all()
        reloaded = await self.new_manager().run_code(
            "assert not repl.preview(gr_full)['unsupported'] and 'matches' in repl.preview(gr_full)['text']\n"
            "assert not repl.preview(gr_full['matches'][0])['unsupported']\n"
            "assert (await repl.size(gr_full)) == f'_GrepResult, len={dict.__len__(gr_full)}'\n"
            "assert (await repl.size(gr_full, details=True))['chars'] is None\n"
            "assert (await repl.size(gr_full['matches'][0], details=True))['length'] == dict.__len__(gr_full['matches'][0])\n"
            "assert not repl.preview(cp_res)['unsupported'] and 'matches' in repl.preview(cp_res)['text']\n"
            "assert (await repl.size(cp_res, details=True))['status'] == 'exact'\n"
            "calls = []\n"
            "def trap(*args, **kwargs): calls.append('hook'); raise AssertionError('hook ran')\n"
            "class UnknownObj:\n"
            "    __repr__ = __str__ = trap\n"
            "cp_res['values']['unknown'] = UnknownObj()\n"
            "unk_pv = repl.preview(cp_res, chars=12000)\n"
            "assert unk_pv['unsupported'] and '<unsupported UnknownObj>' in unk_pv['text']\n"
            "for base in (type(w_res), type(e_res), type(r_res), type(b_res), type(g_full), type(gr_full), type(pv_res), type(gr_full['matches'][0])):\n"
            "    sub_cls = type(f'User{base.__name__}', (base,), {\n"
            "        '__repr__': trap, '__str__': trap, '__len__': trap, '__iter__': trap, 'items': trap, '__getitem__': trap,\n"
            "    })\n"
            "    sub = sub_cls()\n"
            "    p_sub = repl.preview(sub)\n"
            "    s_sub = await repl.size(sub)\n"
            "    d_sub = await repl.size(sub, details=True)\n"
            "    assert p_sub['unsupported'] and f'<unsupported User{base.__name__}>' in p_sub['text']\n"
            "    assert s_sub == f'User{base.__name__}'\n"
            "    assert d_sub['length'] is None and d_sub['chars'] is None and d_sub['status'] == 'unknown'\n"
            "assert calls == []\n"
            "'reloaded-ok'",
            cwd=self.workspace,
        )
        self.assertEqual(reloaded["status"], "ok", reloaded)
        self.assertEqual(reloaded["result"], "'reloaded-ok'")

    async def test_sync_await_unification_and_stdlib_preview_size_safety(self) -> None:
        manager = self.new_manager()
        res = await manager.run_code(
            "from collections import OrderedDict, deque\n"
            "from datetime import datetime, timezone\n"
            "from decimal import Decimal\n"
            "from uuid import UUID\n"
            "def fn_demo(x): return x\n"
            "assert repl.vars('fn') == await repl.vars('fn')\n"
            "assert repl.helpers('fn') == await repl.helpers('fn')\n"
            "assert repl.size([1, 2]) == await repl.size([1, 2])\n"
            "assert repl.size([1, 2], details=True) == await repl.size([1, 2], details=True)\n"
            "assert repl.help('tools') == await repl.help('tools')\n"
            "samples = [\n"
            "    Path('sub/file.txt'),\n"
            "    Counter({'a': 2, 'b': 1}),\n"
            "    defaultdict(int, {'k': 3}),\n"
            "    OrderedDict([('x', 1)]),\n"
            "    deque([10, 20]),\n"
            "    timedelta(seconds=5),\n"
            "    datetime(2026, 1, 2, tzinfo=timezone.utc),\n"
            "    Decimal('12.34'),\n"
            "    UUID('12345678-1234-5678-1234-567812345678'),\n"
            "    re.compile('abc+'),\n"
            "]\n"
            "for item in samples:\n"
            "    pv = repl.preview(item)\n"
            "    sz = repl.size(item)\n"
            "    det = repl.size(item, details=True)\n"
            "    assert not pv['unsupported'], (type(item), pv)\n"
            "    assert det['status'] == 'exact', (type(item), det)\n"
            "    assert isinstance(sz, str) and sz\n"
            "calls = []\n"
            "def trap(*args, **kwargs): calls.append('hook'); raise AssertionError('hook ran')\n"
            "for base in (Path, Counter, defaultdict, OrderedDict, deque, timedelta, Decimal):\n"
            "    sub = type(f'Evil{base.__name__}', (base,), {\n"
            "        '__repr__': trap, '__str__': trap, '__len__': trap, '__iter__': trap, 'items': trap,\n"
            "    })\n"
            "    inst = sub('a') if base is Path else sub()\n"
            "    assert repl.preview(inst)['unsupported']\n"
            "    assert repl.size(inst, details=True)['status'] == 'unknown'\n"
            "assert calls == []\n"
            "'unified-ok'",
            cwd=self.workspace,
        )
        self.assertEqual(res["status"], "ok", res)
        self.assertEqual(res["result"], "'unified-ok'")
