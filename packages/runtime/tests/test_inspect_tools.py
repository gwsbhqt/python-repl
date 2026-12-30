"""Tests for high-density inspection primitives: read_many, outline, and profile."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from python_repl.manager import KernelManager


class InspectToolsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.workspace = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.data = self.workspace / "data"

    def new_manager(self) -> KernelManager:
        manager = KernelManager(data_dir=self.data, skill_roots=[], project_skill_roots=[])
        self.addAsyncCleanup(manager.shutdown_all)
        return manager

    async def test_read_many_reads_glob_and_isolates_errors(self) -> None:
        repo = self.workspace / "repo"
        repo.mkdir()
        (repo / "alpha.py").write_text("x = 1\ny = 2\n", encoding="utf-8")
        (repo / "beta.txt").write_text("hello\nworld\n", encoding="utf-8")
        (repo / "binary.bin").write_bytes(b"\x00\x01\x02")

        manager = self.new_manager()
        res = await manager.run_code(
            "files = await glob('**/*', 'repo')\n"
            "batch = await repl.read_many(files, limit=10)\n"
            "missing = await repl.read_many(['repo/alpha.py', 'repo/absent.txt', 'repo/binary.bin'])\n"
            "print(repr(batch))\n"
            "(batch.totalFiles, batch.totalLines, sorted(missing.files), sorted(missing.errors), "
            "repl.preview(batch)['unsupported'], (await repl.size(batch, details=True))['length'])",
            cwd=self.workspace,
        )
        self.assertEqual(res["status"], "ok", res)
        self.assertIn("read_many", res["stdout"])
        self.assertEqual(
            res["result"],
            "(2, 4, ['repo/alpha.py'], ['repo/absent.txt', 'repo/binary.bin'], False, 5)",
        )
        r_files = await manager.run_code("batch.files.lines", cwd=self.workspace)
        self.assertEqual(r_files["status"], "error", r_files)
        self.assertIn("r.files[path].lines", r_files["error"]["evalue"])
        r_idx = await manager.run_code("batch['repo/alpha.py']", cwd=self.workspace)
        self.assertEqual(r_idx["status"], "error", r_idx)
        self.assertIn("r.files['repo/alpha.py']", r_idx["error"]["evalue"])

    async def test_outline_extracts_python_js_markdown_json_toml_and_respects_private(self) -> None:
        repo = self.workspace / "src"
        repo.mkdir()
        (repo / "app.py").write_text(
            "class Service(Base):\n"
            "    \"\"\"Handle requests.\"\"\"\n"
            "    def run(self, item, *, strict=True):\n"
            "        \"\"\"Run one item.\"\"\"\n"
            "        return item\n"
            "    def _secret(self):\n"
            "        pass\n"
            "async def fetch(url):\n"
            "    return url\n"
            "def _helper():\n"
            "    pass\n",
            encoding="utf-8",
        )
        (repo / "ui.ts").write_text(
            "export interface Config { port: number }\n"
            "export async function startServer(port: number) {}\n"
            "export class Client {}\n",
            encoding="utf-8",
        )
        (repo / "README.md").write_text("# Title\n```python\n# not a heading\n```\n## Usage\n### Options\n", encoding="utf-8")
        (repo / "meta.json").write_text('{"name": "demo", "items": [1, 2, 3]}', encoding="utf-8")
        (repo / "cfg.toml").write_text('[project]\nname = "demo"\nversion = "1.0"\n', encoding="utf-8")

        manager = self.new_manager()
        res = await manager.run_code(
            "pub = await repl.outline('src')\n"
            "priv = await repl.outline('src/app.py', include_private=True)\n"
            "print(repr(pub))\n"
            "app_syms = pub.files['app.py']\n"
            "priv_names = [s['name'] for s in priv.files[next(iter(priv.files))]]\n"
            "priv_methods = [m['name'] for m in priv.files[next(iter(priv.files))][0]['children']]\n"
            "(pub.totalFiles, app_syms[0]['name'], [c['name'] for c in app_syms[0]['children']], "
            "app_syms[1]['signature'], priv_names, priv_methods, "
            "[s['name'] for s in pub.files['README.md']], "
            "[s['name'] for s in pub.files['meta.json']], "
            "[s['name'] for s in pub.files['cfg.toml']], "
            "len(pub.files['ui.ts']))",
            cwd=self.workspace,
        )
        self.assertEqual(res["status"], "ok", res)
        self.assertIn("class Service(Base)", res["stdout"])
        self.assertIn("def run(self, item, *, strict=True)", res["stdout"])
        self.assertNotIn("not a heading", res["stdout"])
        self.assertEqual(
            res["result"],
            "(5, 'Service', ['run'], 'async def fetch(url)', "
            "['Service', 'fetch', '_helper'], ['run', '_secret'], "
            "['Title', 'Usage', 'Options'], ['name', 'items'], ['project'], 3)",
        )

    async def test_profile_supports_tables_dicts_sequences_counters_sync_await_and_reload(self) -> None:
        manager = self.new_manager()
        res = await manager.run_code(
            "rows = [\n"
            "    {'id': 1, 'score': 10.0, 'tag': 'a'},\n"
            "    {'id': 2, 'score': 20.0, 'tag': 'a'},\n"
            "    {'id': 3, 'score': None, 'tag': 'b'},\n"
            "]\n"
            "p_tbl = repl.profile(rows)\n"
            "p_tbl_await = await repl.profile(rows)\n"
            "p_dict = repl.profile({'k1': [1, 2], 'k2': 'abc'})\n"
            "p_seq = repl.profile([10, 20, 30, 30])\n"
            "p_cnt = repl.profile(Counter({'x': 5, 'y': 2}))\n"
            "print(repr(p_tbl))\n"
            "(p_tbl == p_tbl_await, p_tbl.rows, p_tbl.totalColumns, "
            "p_tbl.columns[1]['nulls'], p_tbl.columns[1]['min'], p_tbl.columns[1]['median'], p_tbl.columns[1]['max'], "
            "p_dict.count, p_seq.median, p_cnt.count, repl.preview(p_tbl)['unsupported'])",
            cwd=self.workspace,
        )
        self.assertEqual(res["status"], "ok", res)
        self.assertIn("profile · table · 3 rows × 3 cols", res["stdout"])
        self.assertEqual(
            res["result"],
            "(True, 3, 3, 1, 10.0, 15.0, 20.0, 2, 25.0, 7, False)",
        )

        # Verify _ProfileResult survives snapshot reload cleanly.
        await manager.shutdown_all()
        reloaded = await self.new_manager().run_code(
            "(p_tbl.rows, p_tbl.columns[0]['name'], 'profile · table' in repr(p_tbl))",
            cwd=self.workspace,
        )
        self.assertEqual(reloaded["status"], "ok", reloaded)
        self.assertEqual(reloaded["result"], "(3, 'id', True)")

    async def test_prune_supports_scratch_explicit_prefix_keep_dry_run_and_sync_await(self) -> None:
        manager = self.new_manager()
        res = await manager.run_code(
            "_scratch = 1\n"
            "keep_me = 2\n"
            "r_1 = 3\n"
            "r_2 = 4\n"
            "drop_me = 5\n"
            "p_zero = repl.prune()\n"
            "p_dry = repl.prune(prefix='r_', dry_run=True)\n"
            "dry_had_r1 = 'r_1' in globals()\n"
            "p_pref = await repl.prune(prefix='r_')\n"
            "p_named = repl.prune('drop_me', 'nonexistent')\n"
            "help_text = repl.help('inspect')\n"
            "before_keep = (p_zero['removed'], 'keep_me' in globals(), p_dry['removed'], dry_had_r1, "
            "p_pref['removed'], 'r_1' in globals(), p_named['removed'], p_named['missing'], "
            "repr(p_dry), repr(p_named))\n"
            "p_keep = repl.prune(keep=['keep_me', 'help_text', 'before_keep'])\n"
            "(*before_keep, 'keep_me' in globals(), 'drop_me' in globals(), 'p_zero' in globals(), "
            "callable(glob), Path is not None, '.files, .errors' in help_text, 'repl.prune(' in help_text)",
            cwd=self.workspace,
        )
        self.assertEqual(res["status"], "ok", res)
        import ast

        got = ast.literal_eval(res["result"])
        self.assertEqual(got[0], ["_scratch"])
        self.assertTrue(got[1])
        self.assertEqual(got[2], ["r_1", "r_2"])
        self.assertTrue(got[3])
        self.assertEqual(got[4], ["r_1", "r_2"])
        self.assertFalse(got[5])
        self.assertEqual(got[6], ["drop_me"])
        self.assertEqual(got[7], ["nonexistent"])
        self.assertIn("would prune 2 vars: r_1, r_2", got[8])
        self.assertIn("pruned 1 vars", got[9])
        self.assertIn("missing: nonexistent", got[9])
        self.assertTrue(got[10])
        self.assertFalse(got[11])
        self.assertFalse(got[12])
        self.assertTrue(got[13])
        self.assertTrue(got[14])
        self.assertTrue(got[15])
        self.assertTrue(got[16])

    async def test_read_many_supports_per_file_line_slices_merging_and_bounds(self) -> None:
        repo = self.workspace / "slices"
        repo.mkdir()
        (repo / "a.py").write_text("".join(f"a{i}\n" for i in range(1, 21)), encoding="utf-8")
        (repo / "b.py").write_text("".join(f"b{i}\n" for i in range(1, 11)), encoding="utf-8")

        manager = self.new_manager()
        res = await manager.run_code(
            "r = await repl.read_many({\n"
            "    'slices/a.py': [(2, 4), (4, 6), (18, 25)],\n"
            "    'slices/b.py': (3, 5),\n"
            "    'slices/missing.py': (1, 5),\n"
            "    'slices/oob.py': (1, 2),\n"
            "})\n"
            "a_nums = [ln['number'] for ln in r.files['slices/a.py'].lines]\n"
            "b_nums = [ln['number'] for ln in r.files['slices/b.py'].lines]\n"
            "oob_res = await repl.read_many({'slices/b.py': (99, 105)})\n"
            "bad_err = None\n"
            "try:\n"
            "    await repl.read_many({'slices/a.py': (10, 5)})\n"
            "except ToolCallError as exc:\n"
            "    bad_err = str(exc)\n"
            "cap_err = None\n"
            "try:\n"
            "    await repl.read_many({'slices/a.py': (1, 2005)})\n"
            "except ToolCallError as exc:\n"
            "    cap_err = str(exc)\n"
            "(r.totalFiles, a_nums, b_nums, r.files['slices/b.py'].text, "
            "sorted(r.errors), 'slices/b.py' in oob_res.errors, "
            "'1 <= start <= end' in (bad_err or ''), 'max 2000' in (cap_err or ''))",
            cwd=self.workspace,
        )
        self.assertEqual(res["status"], "ok", res)
        self.assertEqual(
            res["result"],
            "(2, [2, 3, 4, 5, 6, 18, 19, 20], [3, 4, 5], 'b3\\nb4\\nb5', "
            "['slices/missing.py', 'slices/oob.py'], True, True, True)",
        )
        tuple_res = await manager.run_code(
            "r = await repl.read_many([\n"
            "    ('slices/a.py', 2, 3),\n"
            "    ('slices/a.py', 18, 20),\n"
            "    ('slices/b.py', (3, 4)),\n"
            "])\n"
            "bad_msg = None\n"
            "try:\n"
            "    await repl.read_many([('slices/a.py',)])\n"
            "except ToolCallError as exc:\n"
            "    bad_msg = str(exc)\n"
            "([ln['number'] for ln in r.files['slices/a.py'].lines], r.files['slices/b.py'].text, 'expected (path, start, end)' in (bad_msg or ''))",
            cwd=self.workspace,
        )
        self.assertEqual(tuple_res["status"], "ok", tuple_res)
        self.assertEqual(tuple_res["result"], "([2, 3, 18, 19, 20], 'b3\\nb4', True)")

    async def test_outline_expanded_languages(self) -> None:
        repo = self.workspace / "langs"
        repo.mkdir()
        (repo / "comp.tsx").write_text(
            "const CONST_VAL = 42;\n"
            "export enum Status { Ready, Done }\n"
            "export const Button = ({ label }: Props) => label;\n"
            "const fetchData = async (url: string): Promise<void> => {};\n"
            "export const legacy = function(x: number) { return x; };\n",
            encoding="utf-8",
        )
        (repo / "App.vue").write_text(
            "<template>\n  <div>hi</div>\n</template>\n"
            "<script setup lang=\"ts\">\n"
            "export const mount = () => {};\n"
            "</script>\n"
            "<style scoped>\n.box {}\n</style>\n",
            encoding="utf-8",
        )
        (repo / "ci.yaml").write_text(
            "name: ci\n"
            "on:\n  push:\n"
            "jobs:\n  test:\n",
            encoding="utf-8",
        )
        (repo / "theme.scss").write_text(
            "@mixin flex-center {\n  display: flex;\n}\n"
            "@media (max-width: 600px) {\n  body { color: red; }\n}\n"
            ".card-title {\n  font-weight: bold;\n}\n",
            encoding="utf-8",
        )
        (repo / "Main.kt").write_text(
            "data class User(val id: Int)\n"
            "suspend fun loadUser(id: Int) {}\n",
            encoding="utf-8",
        )
        (repo / "Helper.swift").write_text(
            "public struct Config {}\n"
            "func runTask(name: String) {}\n",
            encoding="utf-8",
        )
        (repo / "greet.fish").write_text("function greet\n    echo hi\nend\n", encoding="utf-8")

        manager = self.new_manager()
        res = await manager.run_code(
            "out = await repl.outline('langs')\n"
            "names = {k: [s['name'] for s in v] for k, v in out.files.items()}\n"
            "yaml_lines = [(s['name'], s['line']) for s in out.files['ci.yaml']]\n"
            "(names['comp.tsx'], names['App.vue'], yaml_lines, "
            "names['theme.scss'], names['Main.kt'], names['Helper.swift'], names['greet.fish'])",
            cwd=self.workspace,
        )
        self.assertEqual(res["status"], "ok", res)
        import ast

        got = ast.literal_eval(res["result"])
        self.assertEqual(got[0], ["Status", "Button", "fetchData", "legacy"])
        self.assertEqual(got[1], ["template", "script", "mount", "style"])
        self.assertEqual(got[2], [("name", 1), ("on", 2), ("jobs", 4)])
        self.assertEqual(got[3], ["flex-center", "@media", ".card-title"])
        self.assertEqual(got[4], ["User", "loadUser"])
        self.assertEqual(got[5], ["Config", "runTask"])
        self.assertEqual(got[6], ["greet"])

    async def test_edit_many_atomic_preflight_best_effort_and_reload(self) -> None:
        repo = self.workspace / "edits"
        repo.mkdir()
        (repo / "a.py").write_text("x = 1\ny = 2\n", encoding="utf-8")
        (repo / "b.py").write_text("foo = 'old'\r\nbar = 'old'\r\n", encoding="utf-8")
        (repo / "c.py").write_text("keep = True\n", encoding="utf-8")

        manager = self.new_manager()
        # 1. Pre-flight failure must leave ALL files untouched on disk.
        atomic = await manager.run_code(
            "err_msg = None\n"
            "try:\n"
            "    await repl.edit_many([\n"
            "        ('edits/a.py', 'x = 1', 'x = 10'),\n"
            "        ('edits/c.py', 'does_not_exist', 'nope'),\n"
            "    ])\n"
            "except ToolCallError as exc:\n"
            "    err_msg = str(exc)\n"
            "(err_msg is not None and 'no files were modified' in err_msg, Path('edits/a.py').read_text())",
            cwd=self.workspace,
        )
        self.assertEqual(atomic["status"], "ok", atomic)
        self.assertEqual(atomic["result"], "(True, 'x = 1\\ny = 2\\n')")

        # 2. Multi-file + multi-hunk (same file grouped across path aliases) + CRLF + preview/size/diff.
        applied = await manager.run_code(
            "em = await repl.edit_many([\n"
            "    {'path': 'edits/a.py', 'old': 'x = 1', 'new': 'x = 10'},\n"
            "    {'path': './edits/a.py', 'old_string': 'y = 2', 'new_string': 'y = 20'},\n"
            "    ('edits/b.py', 'old', 'new', True),\n"
            "])\n"
            "print(repr(em))\n"
            "b_raw = Path('edits/b.py').read_bytes()\n"
            "(em.totalFiles, em.applied, em.totalReplacements, len(em.errors), "
            "Path('edits/a.py').read_text(), b_raw == b\"foo = 'new'\\r\\nbar = 'new'\\r\\n\", "
            "'-x = 1' in em.diff and '+x = 10' in em.diff, "
            "repl.preview(em)['unsupported'], (await repl.size(em, details=True))['length'], "
            "'edit_many' in repl.help('inspect'))",
            cwd=self.workspace,
        )
        self.assertEqual(applied["status"], "ok", applied)
        self.assertIn("edit_many · 2 files · 3 hunks · 4 replacements", applied["stdout"])
        self.assertEqual(
            applied["result"],
            "(2, 3, 4, 0, 'x = 10\\ny = 20\\n', True, True, False, 5, True)",
        )

        # 3. best_effort=True applies valid files and reports failed files in .errors.
        best = await manager.run_code(
            "be = await repl.edit_many({\n"
            "    'edits/c.py': [('keep = True', 'keep = False')],\n"
            "    'edits/missing.py': ('a', 'b'),\n"
            "}, best_effort=True)\n"
            "(be.totalFiles, sorted(be.files), sorted(be.errors), Path('edits/c.py').read_text())",
            cwd=self.workspace,
        )
        self.assertEqual(best["status"], "ok", best)
        self.assertEqual(best["result"], "(1, ['edits/c.py'], ['edits/missing.py'], 'keep = False\\n')")

        # 4. Read-only second file is caught in pre-flight without touching first file.
        ro_file = repo / "readonly.py"
        ro_file.write_text("ro = 1\n", encoding="utf-8")
        ro_file.chmod(0o444)
        self.addCleanup(lambda: ro_file.chmod(0o644) if ro_file.exists() else None)
        ro_res = await manager.run_code(
            "ro_err = None\n"
            "try:\n"
            "    await repl.edit_many([\n"
            "        ('edits/a.py', 'x = 10', 'x = 99'),\n"
            "        ('edits/readonly.py', 'ro = 1', 'ro = 2'),\n"
            "    ])\n"
            "except ToolCallError as exc:\n"
            "    ro_err = str(exc)\n"
            "(ro_err is not None and 'not writable' in ro_err and 'no files were modified' in ro_err, "
            "Path('edits/a.py').read_text())",
            cwd=self.workspace,
        )
        self.assertEqual(ro_res["status"], "ok", ro_res)
        self.assertEqual(ro_res["result"], "(True, 'x = 10\\ny = 20\\n')")

        # 5. Phase 2 commit race rolls back already-committed files when best_effort=False.
        rb_res = await manager.run_code(
            "from unittest.mock import patch\n"
            "from python_repl.workbench import builtin_tools\n"
            "orig_mutate = builtin_tools._mutate_file\n"
            "calls = [0]\n"
            "async def racing_mutate(target, tool, action, *, create=False):\n"
            "    calls[0] += 1\n"
            "    if calls[0] == 2:\n"
            "        Path('edits/c.py').write_text('mutated_externally = 1\\n')\n"
            "    return await orig_mutate(target, tool, action, create=create)\n"
            "rb_err = None\n"
            "with patch.object(builtin_tools, '_mutate_file', side_effect=racing_mutate):\n"
            "    try:\n"
            "        await repl.edit_many([\n"
            "            ('edits/a.py', 'x = 10', 'x = 999'),\n"
            "            ('edits/c.py', 'keep = False', 'keep = True'),\n"
            "        ])\n"
            "    except ToolCallError as exc:\n"
            "        rb_err = str(exc)\n"
            "(rb_err is not None and 'rolled back 1 file(s)' in rb_err, Path('edits/a.py').read_text())",
            cwd=self.workspace,
        )
        self.assertEqual(rb_res["status"], "ok", rb_res)
        self.assertEqual(rb_res["result"], "(True, 'x = 10\\ny = 20\\n')")

        # 6. _EditManyResult survives snapshot reload.
        await manager.shutdown_all()
        reloaded = await self.new_manager().run_code(
            "(em.totalFiles, em.totalReplacements, 'edit_many' in repr(em))",
            cwd=self.workspace,
        )
        self.assertEqual(reloaded["status"], "ok", reloaded)
        self.assertEqual(reloaded["result"], "(2, 4, True)")



    async def test_read_symbol(self) -> None:
        src_dir = self.workspace / "sym_pkg"
        src_dir.mkdir(parents=True, exist_ok=True)
        (src_dir / "mod.py").write_text(
            "def _helper():\n    return 1\n\n"
            "class Greeter:\n    def hello(self, who):\n        return f'hi {who}'\n\n"
            "def top_fn():\n    return Greeter().hello('world')\n",
            encoding="utf-8",
        )
        (src_dir / "widget.ts").write_text(
            "export const buildWidget = (id: string) => {\n  return { id };\n}\n\n"
            "export function renderWidget() {\n  return 'ok';\n}\n",
            encoding="utf-8",
        )
        (src_dir / "cfg.json").write_text('{\n  "first": "old",\n  "first": 1,\n  "second": {\n    "nested": 2\n  }\n}\n', encoding="utf-8")
        (src_dir / "cfg.toml").write_text('items = [\n  [1, 2]\n]\nfirst = 1\n\n["api.v1"] # comment\nnested = 2\n', encoding="utf-8")
        manager = self.new_manager()
        res = await manager.run_code(
            "r1 = await repl.read_symbol('sym_pkg/mod.py', 'Greeter.hello')\n"
            "r2 = await repl.read_symbol('sym_pkg/mod.py', 'hello')\n"
            "r3 = await repl.read_symbol('sym_pkg/mod.py', '_helper')\n"
            "r4 = await repl.read_symbol('sym_pkg/widget.ts', 'buildWidget')\n"
            "err = None\n"
            "try:\n    await repl.read_symbol('sym_pkg/mod.py', 'missing_sym')\n"
            "except ToolCallError as exc:\n    err = str(exc)\n"
            "rj = await repl.read_symbol('sym_pkg/cfg.json', 'first')\n"
            "rt = await repl.read_symbol('sym_pkg/cfg.toml', 'api.v1')\n"
            "rt_first = await repl.read_symbol('sym_pkg/cfg.toml', 'first')\n"
            "('hi {who}' in r1.text and r2.text == r1.text, '_helper' in r3.text, "
            "'return { id }' in r4.text and 'renderWidget' not in r4.text, "
            "err is not None and 'Greeter.hello' in err, 'read_symbol' in repr(r1), "
            "'\"first\": 1' in rj.text and '\"old\"' not in rj.text, "
            "'[\"api.v1\"]' in rt.text and 'nested = 2' in rt.text, 'first = 1' in rt_first.text)",
            cwd=self.workspace,
        )
        self.assertEqual(res["status"], "ok", res)
        self.assertEqual(res["result"], "(True, True, True, True, True, True, True, True)")

    async def test_read_symbol_clips_long_lines_in_render(self) -> None:
        long_file = self.workspace / "long_sym.py"
        payload = "x" * 2000
        long_file.write_text(f"def wide():\n    data = '{payload}'\n    return len(data)\n", encoding="utf-8")
        manager = self.new_manager()
        res = await manager.run_code(
            "sym = await repl.read_symbol('long_sym.py', 'wide')\n"
            "rendered = repr(sym)\n"
            "(len(rendered) < 800, '…' in rendered, len(sym.text) > 2000)",
            cwd=self.workspace,
        )
        self.assertEqual(res["status"], "ok", res)
        self.assertEqual(res["result"], "(True, True, True)")

    async def test_read_symbol_many_methods_keys_decorators_and_oneliner(self) -> None:
        src = self.workspace / "big_sym.py"
        methods = "\n".join(f"    def m_{i}(self):\n        return {i}" for i in range(40))
        src.write_text(
            "from dataclasses import dataclass\n\n"
            "def one_liner(): return 42\n\n"
            "# trailing comments that must not be read with one_liner\n"
            "UNRELATED = 1\n\n"
            "@dataclass\n"
            "class Big:\n"
            "    @property\n"
            "    def label(self):\n"
            "        return 'big'\n"
            f"{methods}\n",
            encoding="utf-8",
        )
        big_json = self.workspace / "big.json"
        import json as _json
        big_json.write_text(_json.dumps({f"k_{i}": i for i in range(55)}, indent=2) + "\n", encoding="utf-8")

        manager = self.new_manager()
        res = await manager.run_code(
            "s_m35 = await repl.read_symbol('big_sym.py', 'Big.m_35')\n"
            "s_prop = await repl.read_symbol('big_sym.py', 'Big.label')\n"
            "s_cls = await repl.read_symbol('big_sym.py', 'Big')\n"
            "s_one = await repl.read_symbol('big_sym.py', 'one_liner')\n"
            "s_key = await repl.read_symbol('big.json', 'k_49')\n"
            "('return 35' in s_m35.text, '@property' in s_prop.text, '@dataclass' in s_cls.text, "
            "len(s_one.lines) == 1 and 'UNRELATED' not in s_one.text, '\"k_49\": 49' in s_key.text)",
            cwd=self.workspace,
        )
        self.assertEqual(res["status"], "ok", res)
        self.assertEqual(res["result"], "(True, True, True, True, True)")

    async def test_outline_skips_binary_and_read_many_caps_max_files_and_profile_unhashable(self) -> None:
        mixed = self.workspace / "mixed"
        mixed.mkdir()
        (mixed / "pic.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00")
        (mixed / "uv.lock").write_text("version = 1\n", encoding="utf-8")
        for i in range(5):
            (mixed / f"mod_{i}.py").write_text(f"def fn_{i}():\n    return {i}\n", encoding="utf-8")

        manager = self.new_manager()
        res = await manager.run_code(
            "out = await repl.outline('mixed', max_files=5)\n"
            "rm = await repl.read_many([f'mixed/mod_{i}.py' for i in range(5)], max_files=3)\n"
            "(out.totalFiles, len(out.errors), rm.totalFiles, rm.get('truncated'))",
            cwd=self.workspace,
        )
        self.assertEqual(res["status"], "ok", res)
        self.assertEqual(res["result"], "(5, 0, 3, True)")

        # Verify _series_distinct_and_top gracefully handles unhashable cells (like pandas columns of lists/dicts).
        from python_repl.workbench.inspect_profile import _series_distinct_and_top

        class _UnhashableSeries(list):
            def nunique(self, dropna=True):
                raise TypeError("unhashable type: 'list'")

        distinct, top = _series_distinct_and_top(_UnhashableSeries([[1], [1], {"a": 2}]), [[1], [1], {"a": 2}], top_k=2)
        self.assertEqual(distinct, 2)
        self.assertEqual(top[0]["count"], 2)

    async def test_read_many_invalid_range_hints_inclusive_end(self) -> None:
        sample = self.workspace / "sample.py"
        sample.write_text("a\nb\nc\n", encoding="utf-8")
        manager = self.new_manager()
        res = await manager.run_code(
            f"await repl.read_many({{{str(sample)!r}: (225, 30)}})",
            cwd=self.workspace,
        )
        self.assertEqual(res["status"], "error", res)
        self.assertIn("inclusive line numbers, not (start, limit)", str(res))


if __name__ == "__main__":
    unittest.main()
