"""Explicit copies must survive a protected kernel without changing its original snapshot."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

from python_repl.manager import KernelManager


class RecoveryCopies(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.start_manager()

    def start_manager(self):
        self.manager = KernelManager(data_dir=self.root / "data", skill_roots=[], project_skill_roots=[])
        self.addAsyncCleanup(self.manager.shutdown_all)

    async def cell(self, code, kernel="analysis"):
        result = await self.manager.run_code(code, kernel=kernel, cwd=self.workspace)
        self.assertEqual(result["status"], "ok", result.get("error"))
        return result

    def snapshot_identity(self, path):
        manifest = path.with_suffix(".manifest.json")
        return path.resolve(strict=True), path.read_bytes(), manifest.read_bytes()

    async def test_read_selected_values_after_a_partial_restore(self):
        (self.root / "fixture_ledger.py").write_text("class Ledger: pass")
        await self.cell(f"__import__('sys').path.insert(0, {str(self.root)!r})\n"
                        "from fixture_ledger import Ledger\nlegacy = Ledger()\ndel Ledger\nrows = [7]")
        saved = await self.manager.kernel_state("snapshot", kernel="analysis")
        original = Path(saved["snapshot_path"])
        before = self.snapshot_identity(original)
        await self.manager.shutdown_all()
        self.start_manager()

        optional_dir = self.root / "copy-dependency"
        optional_dir.mkdir()
        (optional_dir / "fixture_receipt.py").write_text("class Receipt: pass")
        partial = await self.cell(f"__import__('sys').path.insert(0, {str(optional_dir)!r})\n"
                                  "from fixture_receipt import Receipt\noptional = Receipt()\ndel Receipt\n"
                                  "assert rows == [7] and 'legacy' not in globals()\n"
                                  "assert not await repl.list_copies()\n"
                                  "empty = await repl.save_copy('legacy', 'repl')\n"
                                  "assert empty['copy_id'] is None and not await repl.list_copies()\n"
                                  "rows = [9]\nbox = {'rows':rows}\nbox['loop'] = box\n"
                                  "receipt = await repl.save_copy('rows', 'box', 'optional', 'legacy', 'repl')\n"
                                  "print(__import__('json').dumps(receipt))")
        self.assertIn("snapshot_warning", partial)
        self.assertEqual([x["name"] for x in partial["restored"]["failed"]], ["legacy"])
        receipt = json.loads(partial["stdout"])
        self.assertEqual(receipt["saved"], ["box", "optional", "rows"])
        self.assertEqual({x["name"] for x in receipt["skipped"]}, {"repl", "legacy"})
        copy_id = receipt["copy_id"]
        self.assertRegex(copy_id, r"^[a-f0-9]{32}$")
        await self.manager.shutdown_all()
        self.start_manager()

        reopened = await self.cell(f"assert await repl.list_copies() == [{copy_id!r}]\n"
                                   f"data = await repl.read_copy({copy_id!r})\n"
                                   "assert [item['name'] for item in data['failed']]==['optional']\n"
                                   "assert 'fixture_receipt' in data['failed'][0]['reason']\n"
                                   "assert data['values']['rows']==[9]\n"
                                   "box_value=data['values']['box']\n"
                                   "assert box_value is box_value['loop'] and box_value['rows'] is data['values']['rows']\n"
                                   "assert rows == [7] and 'box' not in globals()")
        self.assertIn("snapshot_warning", reopened)
        self.assertEqual((await self.manager.kernel_state("snapshot", kernel="analysis"))["status"], "error")
        self.assertEqual(before, self.snapshot_identity(original))
        self.assertEqual(list(self.workspace.iterdir()), [])
        for neighbor in ("Analysis", "analysis:sub/../item"):
            await self.cell(f"assert await repl.list_copies() == []\n"
                            f"try: await repl.read_copy({copy_id!r})\n"
                            "except FileNotFoundError: pass\n"
                            "else: raise AssertionError('read a different kernel copy')", kernel=neighbor)

    async def test_read_copy_display_is_compact_preserves_dict_interface_and_isolates_dependencies(self):
        await self.cell(
            'entries = [f"第{i}条记录：" + "甲乙丙丁" * 40 for i in range(1, 25)]\n'
            'def summary():\n'
            '    return f"{len(entries)}:{entries[0][:8]}"\n'
            'saved = await repl.save_copy("entries", "summary")\n'
            'entries = ["更新项"]'
        )
        viewed = await self.cell('c = await repl.read_copy(saved["copy_id"])\nc')
        result_text = viewed["result"]
        self.assertIn("read_copy · 2 values · 0 failed · 0 skipped", result_text)
        self.assertIn("entries, summary", result_text)
        self.assertNotIn("甲乙丙丁", result_text)
        self.assertNotIn("<function summary at 0x", result_text)

        checked = await self.cell(
            'assert isinstance(c, dict) and callable(c.values)\n'
            'assert list(c.keys()) == ["values", "failed", "skipped"]\n'
            'assert len(c["values"]["entries"]) == 24 and entries == ["更新项"]\n'
            'assert c["values"]["summary"].__globals__ is not globals()\n'
            '(c["values"]["summary"](), summary())'
        )
        self.assertEqual(checked["result"], repr(("24:第1条记录：甲乙", "1:更新项")))

    async def test_save_copy_shows_its_id_and_partial_failure_without_expanding_long_names(self):
        created = await self.cell(
            "key = 'orders_' + '甲' * 4000\n"
            "globals()[key] = [3, 5]\n"
            "record = await repl.save_copy(key, 'missing_order')\nrecord"
        )
        self.assertNotIn("overflow_files", created)
        self.assertLess(len(created["result"].encode()), 512)
        self.assertIn("Saved (1): orders_", created["result"])
        self.assertIn("missing_order", created["result"])
        checked = await self.cell(
            "assert isinstance(record, dict) and callable(record.values)\n"
            "assert record['saved'] == [key] and record['skipped'][0]['name'] == 'missing_order'\n"
            "assert not repl.preview(record)['unsupported'] and 'len=3' in await repl.size(record)\n"
            "restored = await repl.read_copy(record['copy_id'])\n"
            "assert restored['values'][key] == [3, 5]\n"
            "print(record['copy_id'])\nprint(record['skipped'][0]['reason'])"
        )
        for detail in checked["stdout"].splitlines():
            self.assertIn(detail, created["result"])
        self.assertIn("No copy saved.", (await self.cell("await repl.save_copy('missing_order')"))["result"])

    async def test_copied_function_keeps_its_own_mutated_values_across_service_reloads(self):
        await self.cell(
            'copied_count = None\n'
            'basket = ["live-one"]\ndef count_saved(): return len(basket)\n'
            'record = await repl.save_copy("basket", "count_saved")\n'
            'old = await repl.read_copy(record["copy_id"])\n'
            'copied_count = old["values"]["count_saved"]\n'
            'old["values"]["current"] = count_saved\n'
            'old["values"]["basket"].extend(["copy-two", "copy-three"])\nbasket.append("live-two")'
        )
        for reload in range(2):
            await self.manager.shutdown_all()
            self.start_manager()
            result = await self.cell(
                'if "old" in globals(): assert old.source_copy_id == record["copy_id"]\n'
                'assert count_saved.__globals__ is globals()\n'
                'assert copied_count.__globals__["basket"] is (old["values"]["basket"] if "old" in globals() else copied_basket)\n'
                '(copied_count(), count_saved())'
            )
            self.assertEqual(result["result"], repr((3 + reload, 2)))
            if reload == 0:
                await self.cell(
                    'assert old["values"]["current"] is count_saved\n'
                    'assert old["values"]["current"].__globals__ is globals()\n'
                    'assert copied_count is old["values"]["count_saved"]\n'
                    'copied_basket = old["values"]["basket"]\n'
                    'assert (await repl.read_copy(record["copy_id"]))["values"]["count_saved"]() == 1\n'
                    'del old\ncopied_basket.append("copy-four")\nbasket = ["rebuilt", "live"]'
                )

    async def test_legacy_copy_receipt_distinguishes_its_basket_from_live_dependencies(self):
        # Rebuild the old receipt shape without scoping metadata, using ordinary callable/data records.
        await self.cell(
            'basket = ["live"]\nrate = 1\nshared = []\n'
            'def live_price(): return rate\ndef live_total(): return len(shared)\n'
            'record = await repl.save_copy("basket")\n'
            'receipt_type = type(await repl.read_copy(record["copy_id"]))\n'
            'copy_scope = {"__name__": "__main__", "basket": ["one", "two"]}\n'
            'exec("def count_saved(): return len(basket)", copy_scope)\n'
            'old = receipt_type(values={"count_saved": copy_scope["count_saved"], "basket": copy_scope["basket"], '
            '"rate": rate, "shared": shared, "price": live_price, "total": live_total}, failed=[], skipped=[])\n'
            'copied = old["values"]["count_saved"]\n'
            'del copy_scope, receipt_type'
        )
        await self.manager.shutdown_all()
        self.start_manager()
        checked = await self.cell(
            'rate = 7\nshared = [1, 2, 3]\nbasket = []\n'
            'assert old["values"]["count_saved"] is copied\n'
            'assert copied.__globals__["basket"] is old["values"]["basket"]\n'
            'assert old["values"]["price"] is live_price and old["values"]["total"] is live_total\n'
            '(copied(), live_price(), live_total())'
        )
        self.assertEqual(checked["result"], "(2, 7, 3)")

    @unittest.skipUnless(sys.version_info[:2] == (3, 14), "requires deferred annotations")
    async def test_annotated_copy_retains_its_scope_and_later_live_member(self):
        await self.cell(
            "from typing import TYPE_CHECKING\n"
            "if TYPE_CHECKING:\n    from collections.abc import Sequence\n"
            "basket = [10]\n"
            "def count_rows(rows: Sequence[str]) -> int: return len(basket) + len(rows)\n"
            "saved = await repl.save_copy('basket', 'count_rows')\n"
            "view = await repl.read_copy(saved['copy_id'])\n"
            "detached = view['values']['count_rows']\n"
            "view['values']['basket'].append(11)\n"
            "view['values']['live'] = count_rows\n"
            "basket.extend([20, 30])"
        )
        await self.manager.shutdown_all()
        self.start_manager()
        await self.cell(
            "from collections.abc import Sequence\nfrom collections import deque\n"
            "values = view['values']\n"
            "assert detached is values['count_rows'] and detached.__globals__['basket'] is values['basket']\n"
            "assert detached(['a']) == 3 and values['live'] is count_rows and count_rows(['a']) == 4\n"
            "assert 'Sequence' not in detached.__globals__\n"
            "detached.__globals__['Sequence'] = deque\n"
            "assert detached.__annotations__['rows'] == deque[str]\n"
            "assert count_rows.__annotations__['rows'] == Sequence[str]"
        )

    async def test_read_copy_bounds_many_values_and_reports_failed_and_skipped_reasons(self):
        dep_dir = self.root / "ephemeral-dep"
        dep_dir.mkdir()
        (dep_dir / "ephemeral_mod.py").write_text("class Token:\n    pass\n", encoding="utf-8")
        await self.cell(
            f"__import__('sys').path.insert(0, {str(dep_dir)!r})\n"
            "from ephemeral_mod import Token\n"
            "tok = Token()\n"
            "del Token\n"
            "gen_live = (i for i in range(2))\n"
            "for idx in range(15):\n"
            "    globals()[f'item_{idx:02d}'] = '长内容' * 30\n"
            "names = ['tok', 'gen_live'] + [f'item_{idx:02d}' for idx in range(15)]\n"
            "receipt = await repl.save_copy(*names)\n"
            "assert receipt['copy_id'] is not None"
        )
        await self.manager.shutdown_all()
        (dep_dir / "ephemeral_mod.py").unlink()
        self.start_manager()

        await self.cell("copies = await repl.list_copies()\nassert len(copies) == 1")
        viewed = await self.cell("c = await repl.read_copy(copies[0])\nc")
        text = viewed["result"]
        self.assertIn("read_copy · 15 values · 1 failed · 1 skipped", text)
        self.assertIn("(+3 more)", text)
        self.assertIn("failed (1):", text)
        self.assertIn("tok:", text)
        self.assertIn("ephemeral_mod", text)
        self.assertIn("skipped (1):", text)
        self.assertIn("gen_live:", text)
        self.assertNotIn("长内容", text)

        verified = await self.cell(
            "assert [x['name'] for x in c.failed] == ['tok']\n"
            "assert [x['name'] for x in c.skipped] == ['gen_live']\n"
            "len(c['values'])"
        )
        self.assertEqual(verified["result"], "15")

    async def test_read_copy_clips_long_names_and_keeps_mutated_view_fallback_compact(self):
        long_name = "long_" + "变量" * 60
        await self.cell(
            f"{long_name} = ['长内容' * 40]\n"
            f"saved = await repl.save_copy({long_name!r})\n"
            "assert saved['copy_id'] is not None"
        )
        viewed = await self.cell("c = await repl.read_copy(saved['copy_id'])\nc")
        text = viewed["result"]
        self.assertIn("read_copy · 1 values · 0 failed · 0 skipped", text)
        self.assertIn("…", text)
        self.assertNotIn(long_name, text)
        self.assertNotIn("长内容", text)

        mutated = await self.cell(
            f"assert c['values'][{long_name!r}] == ['长内容' * 40]\n"
            "c['failed'] = None\n"
            "del c['skipped']\n"
            "c"
        )
        fallback = mutated["result"]
        self.assertIn("unavailable view", fallback)
        self.assertIn("failed=NoneType(invalid)", fallback)
        self.assertIn("skipped=missing", fallback)
        self.assertNotIn("长内容", fallback)
        self.assertNotIn(long_name, fallback)

    async def test_save_copy_missing_name_hint_and_read_copy_value_entry_and_collision(self):
        sig_and_help = await self.cell(
            "import inspect\n"
            "assert 'save_copy(*variable_names)' in repr(repl)\n"
            "params = list(inspect.signature(repl.save_copy).parameters)\n"
            "assert params == ['variable_names']\n"
            "assert 'variable names' in (inspect.getdoc(repl.save_copy) or '')\n"
            "assert 'cp.value' in (inspect.getdoc(repl.read_copy) or '')\n"
            "miss = await repl.save_copy('trial-checkpoint')\n"
            "assert miss['copy_id'] is None\n"
            "miss"
        )
        self.assertIn("No copy saved.", sig_and_help["result"])
        self.assertIn("not in this kernel", sig_and_help["result"])
        self.assertIn("existing live variable", sig_and_help["result"])
        self.assertIn("copy_id", sig_and_help["result"])

        await self.cell(
            "class ValueTrap:\n"
            "    def __repr__(self): raise AssertionError('repr called')\n"
            "    __str__ = __repr__\n"
            "shared_items = ['alpha', 'beta']\n"
            "values = 'user-values'\n"
            "failed = 'user-failed'\n"
            "skipped = 'user-skipped'\n"
            "trap = ValueTrap()\n"
            "saved = await repl.save_copy('shared_items', 'values', 'failed', 'skipped', 'trap', 'trial-checkpoint')\n"
            "assert saved['copy_id'] is not None\n"
            "assert set(saved['saved']) == {'shared_items', 'values', 'failed', 'skipped', 'trap'}\n"
            "assert 'not in this kernel' in saved['skipped'][0]['reason']\n"
            "cp = await repl.read_copy(saved['copy_id'])\n"
            "shared_items.append('gamma')\n"
            "values = 'changed-live'"
        )
        await self.manager.shutdown_all()
        self.start_manager()

        checked = await self.cell(
            "import json\n"
            "assert isinstance(cp, dict) and list(cp.keys()) == ['values', 'failed', 'skipped']\n"
            "assert 'shared_items' not in cp and cp.get('shared_items') is None\n"
            "assert cp.value('shared_items') == ['alpha', 'beta']\n"
            "assert cp['values']['shared_items'] == ['alpha', 'beta']\n"
            "assert cp.value('values') == 'user-values'\n"
            "assert cp.value('failed') == 'user-failed'\n"
            "assert cp.value('skipped') == 'user-skipped'\n"
            "assert type(cp.value('trap')).__name__ == 'ValueTrap'\n"
            "assert shared_items == ['alpha', 'beta', 'gamma'] and values == 'changed-live'\n"
            "for target in ('shared_items', 'trap'):\n"
            "    try:\n"
            "        _ = cp[target]\n"
            "    except KeyError as err:\n"
            "        assert f'cp.value({target!r})' in str(err)\n"
            "        assert f\"cp['values'][{target!r}]\" in str(err)\n"
            "    else:\n"
            "        raise AssertionError(f'expected KeyError for {target}')\n"
            "try:\n"
            "    cp.value('trial-checkpoint')\n"
            "except KeyError as err:\n"
            "    assert 'skipped' in str(err)\n"
            "else:\n"
            "    raise AssertionError('expected KeyError for skipped variable')\n"
            "try:\n"
            "    await repl.read_copy('2' * 32)\n"
            "except FileNotFoundError:\n"
            "    pass\n"
            "else:\n"
            "    raise AssertionError('expected FileNotFoundError for unknown copy_id')\n"
            "re_read = await repl.read_copy(saved['copy_id'])\n"
            "json_copy = json.dumps({'values': {k: v for k, v in re_read['values'].items() if k != 'trap'}, 'failed': re_read['failed'], 'skipped': re_read['skipped']})\n"
            "assert 'user-values' in json_copy\n"
            "'ok'"
        )
        self.assertEqual(checked["result"], "'ok'")
