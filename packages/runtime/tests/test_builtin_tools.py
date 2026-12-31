"""Exercise the six local shortcuts, result displays and kernel helper introspection."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shlex
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from python_repl.workbench import builtin_tools
from python_repl.workbench.builtin_tools import (
    _BASH_MAX_BYTES,
    ToolCallError,
    create_builtin_tools,
    require_complete_stream,
)
from python_repl.manager import KernelManager


class BuiltinToolsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.workspace = root / "work"
        self.workspace.mkdir()
        self.data = root / "data"

    def new_manager(self) -> KernelManager:
        manager = KernelManager(data_dir=self.data, skill_roots=[], project_skill_roots=[])
        self.addAsyncCleanup(manager.shutdown_all)
        return manager

    async def test_shortcuts_keep_structured_values_and_snapshots_clean(self) -> None:
        manager = self.new_manager()
        res = await manager.run_code(
            '''
w = await write("sub/demo.txt", "alpha\\nbeta\\ngamma\\ndelta\\n")
r = await read("sub/demo.txt", offset=2, limit=2)
e1 = await edit("sub/demo.txt", "beta", "BETA")
e_batch = await edit("sub/demo.txt", edits=[
    {"old_string": "alpha", "new_string": "ALPHA"},
    {"old_string": "ALPHA\\nBETA", "new_string": "TOP\\nMID"},
])
g_files = await glob("*.txt")
g_hits = await grep("MID", include="*.txt")
(w.lines, r.lines[0].number, r.text, e_batch.applied, g_files.paths, g_hits.matches[0].lineNumber)
''',
            cwd=self.workspace,
        )
        self.assertEqual(res["status"], "ok", res)
        self.assertEqual(
            res["result"],
            repr((4, 2, "beta\ngamma", 2, ["sub/demo.txt"], 2)),
        )
        # System tools stay invisible to repl.vars() and snapshots.
        self.assertEqual((await manager.run_code("repl.vars()"))["result"], "['e1', 'e_batch', 'g_files', 'g_hits', 'r', 'w']")

    async def test_batch_edit_rehearsal_rejects_atomically_with_tool_call_error(self) -> None:
        manager = self.new_manager()
        target = self.workspace / "atomic.txt"
        target.write_text("one\ntwo\nthree\n", encoding="utf-8")
        res = await manager.run_code(
            '''
try:
    await edit("atomic.txt", edits=[
        {"old_string": "one", "new_string": "ONE"},
        {"old_string": "missing", "new_string": "NOPE"},
    ])
    err = None
except ToolCallError as exc:
    err = (exc.toolName, str(exc))
err
''',
            cwd=self.workspace,
        )
        self.assertEqual(res["status"], "ok", res)
        self.assertIn("'edit'", res["result"])
        self.assertIn("batch rejected", res["result"])
        self.assertEqual(target.read_text(encoding="utf-8"), "one\ntwo\nthree\n")
        bad = await manager.run_code(
            "try:\n    await edit('atomic.txt', edits=[{'from': 'one', 'to': 'ONE'}])\nexcept ToolCallError as exc:\n    msg = str(exc)\nmsg",
            cwd=self.workspace,
        )
        self.assertIn("unsupported fields (from, to)", bad["result"])
        self.assertIn("old_string, new_string", bad["result"])
        short_res = await manager.run_code(
            "await edit('atomic.txt', edits=[{'old': 'one', 'new': 'ONE'}])",
            cwd=self.workspace,
        )
        self.assertEqual(short_res["status"], "ok", short_res)
        self.assertEqual(target.read_text(encoding="utf-8"), "ONE\ntwo\nthree\n")

    async def test_parallel_bash_timeout_and_helpers_introspection(self) -> None:
        manager = self.new_manager()
        res = await manager.run_code(
            '''
def summarize(items):
    """Count non-empty entries."""
    return len([x for x in items if x])

a, b = await asyncio.gather(
    bash("printf 'hi\\\\n'", "greet"),
    bash({"command": "cat", "stdin": "from-stdin"}),
)
try:
    timed = await bash("sleep 5", timeout_ms=80)
except Exception as exc:
    timed = str(exc)

helpers = await repl.helpers()
sz = await repl.size([1, 2, 3])
read = "shadowed"
restored = await repl.restore_binding("read")
(a.exitCode, a.stdout.text.strip(), b.stdout.text, timed.timedOut, [h["name"] for h in helpers], sz, restored["restored"], callable(read))
''',
            cwd=self.workspace,
        )
        self.assertEqual(res["status"], "ok", res)
        self.assertEqual(
            res["result"],
            repr((0, "hi", "from-stdin", True, ["summarize"], "list, len=3", "read", True)),
        )

    async def cell(self, manager: KernelManager, code: str) -> str:
        reply = await manager.run_code(code, cwd=self.workspace)
        self.assertEqual(reply["status"], "ok", reply)
        return reply["result"]

    async def assert_cell_value(self, manager: KernelManager, code: str, expected: object) -> None:
        self.assertEqual(await self.cell(manager, code), repr(expected))

    async def test_bare_file_results_display_and_retain_actual_data(self) -> None:
        manager = self.new_manager()
        preview = await self.cell(manager, r'''p = Path("docs/n.txt")
await write(p, "first\r\n\r\nthird\nlast\n")''')
        self.assertIn("operation=create", preview)
        self.assertNotIn("third", preview)
        self.assertEqual(await self.cell(manager, "(_.before, _.after.count('\\n'), _.lines)"), "(None, 4, 4)")
        preview = await self.cell(manager, "await read(p, 2, 2)")
        self.assertIn("2: \n3: third", preview)
        preview = await self.cell(manager, "await read(p, offset=2, limit=2)")
        self.assertIn("2: \n3: third", preview)
        self.assertIn("offset=4", preview)
        self.assertEqual(await self.cell(manager, "(_.lines[0].number, _['text'], _.truncated)"), repr((2, "\nthird", True)))
        preview = await self.cell(manager, "await edit(p, 'third', 'THIRD')")
        self.assertIn("edit", preview)
        self.assertEqual(await self.cell(manager, "(Path(_.path) == p.resolve(), _.before != _.after)"), "(True, True)")
        preview = await self.cell(manager, "await edit(p, edits=["
                                           "dict(old_string='last', new_string='END'), "
                                           "dict(old_string='END', new_string='DONE')])")
        self.assertIn("applied=2", preview)
        self.assertNotIn("DONE", preview)
        self.assertEqual(await self.cell(manager, "(_.results[0].after == _.results[1].before, _.results[1].replacements)"), "(True, 1)")
        self.assertEqual((self.workspace / "docs/n.txt").read_bytes(), b"first\r\n\r\nTHIRD\nDONE\n")
        self.assertIn("operation=update", await self.cell(manager, "await write(p, '')"))
        self.assertIn("of 0", await self.cell(manager, "await read(p)"))

    async def test_read_counts_file_lines_and_distinguishes_empty_from_failure(self) -> None:
        path = self.workspace / "lines"
        path.write_bytes(("a\rb\r\nc\u2028d\n" + "x\n" * 1999).encode())
        manager = self.new_manager()
        (self.workspace / "alias").symlink_to(path)
        await self.assert_cell_value(
            manager, "p = Path('alias')\nr = await read(p)\n"
                     "(r.path, r.totalLines, len(r.lines), r.lines[0].text, r.lines[1].text)",
            (str(path), 2001, 2000, "a\rb", "c\u2028d"),
        )
        self.assertIn("2001: x", await self.cell(manager, "await read(p, offset=r.lines[-1].number + 1)"))
        for code, error in [
            ("await read(p, offset=2002)", "range"),
            ("await read(p.parent)", "directory"),
            ("await read(Path('absent'))", "exist"),
        ]:
            res = await manager.run_code(code, cwd=self.workspace)
            self.assertEqual(res["error"]["ename"], "ToolCallError")
            self.assertIn(error, res["error"]["evalue"])
        path.write_bytes(b"bin\0ary")
        res = await manager.run_code("await read(p)", cwd=self.workspace)
        self.assertIn("binary", res["error"]["evalue"])

    async def test_search_paths_scopes_and_exact_limit_in_actual_cells(self) -> None:
        manager = self.new_manager()
        docs = self.workspace / "docs"
        for name in ("one.txt", "deep/two.txt", "deep/code.py", ".private/secret.txt", ".venv/dep.txt", "node_modules/pkg.txt"):
            path = docs / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("token\n", encoding="utf-8")
        preview = await self.cell(manager, "d = Path('docs')\nawait glob('./*.txt', d)")
        self.assertIn("\none.txt", preview)
        self.assertNotIn("deep", preview)
        all_text = ["docs/.private/secret.txt", "docs/deep/two.txt", "docs/one.txt"]
        await self.assert_cell_value(manager, "r = await glob('**/*.txt', d)\nsorted(r.paths)", all_text)
        await self.assert_cell_value(
            manager, "r = await glob('**/node_modules/*.txt', d)\n(list(r.paths), (await read(r.paths[0])).text)",
            (["docs/node_modules/pkg.txt"], "token"),
        )
        preview = await self.cell(manager, "await glob('*.txt', d, limit=1)")
        self.assertIn("INCOMPLETE", preview)
        self.assertEqual(await self.cell(manager, "(_.total, _.truncated)"), "(3, True)")
        self.assertEqual(await self.cell(manager, "r = await glob('one.txt', d, limit=1)\nr.truncated"), "False")
        preview = await self.cell(manager, "await grep('token', d, include='*.txt')")
        self.assertIn("\none.txt:1: token", preview)
        await self.assert_cell_value(manager, "sorted(m.path for m in _.matches)", ["docs/deep/two.txt", "docs/one.txt"])
        await self.assert_cell_value(
            manager, "r = await grep('token', d, scope='all', include='*.txt')\nsorted(m.path for m in r.matches)",
            all_text,
        )
        await self.assert_cell_value(
            manager, "r = await grep('TOKEN', d, scope='all', include='**/.venv/*.txt', case_sensitive=False)\n"
                     "(r.matches[0].path, (await read(r.matches[0].path)).text)",
            ("docs/.venv/dep.txt", "token"),
        )
        await self.assert_cell_value(manager, "r = await grep('token', d / 'node_modules', scope='all')\nlen(r.matches)", 1)
        preview = await self.cell(manager, "await grep('token', d, limit=1)")
        self.assertIn("INCOMPLETE", preview)
        preview = await self.cell(manager, "await grep('token', d / 'one.txt', limit=1)")
        self.assertNotIn("INCOMPLETE", preview)
        self.assertIn("0 matches", await self.cell(manager, "await grep('absent', d, scope='all')"))
        self.assertIn("0 paths", await self.cell(manager, "await glob('absent', d)"))

    def make_search_catalog(self) -> Path:
        catalog = self.workspace / "catalog"
        for region in ("north", "south"):
            folder = catalog / region
            folder.mkdir(parents=True)
            (folder / "order.txt").write_text("ready\nready again\n", encoding="utf-8")
        return catalog

    async def test_relative_search_list_previews_keep_readable_paths_for_directory_and_file_inputs(self) -> None:
        quarter = self.workspace / "records/quarter"
        quarter.mkdir(parents=True)
        for name in ("one", "two"):
            (quarter / f"{name}.txt").write_text("due\n", encoding="utf-8")
        (self.workspace / "archive").mkdir()
        result = await self.new_manager().run_code("""
p = Path('records') / 'quarter'
for root in (p, Path('archive') / '..' / p):
    files = await glob('*.txt', root)
    hits = await grep('due', root, include='*.txt')
    single = await grep('due', root / 'one.txt', include='*.txt')
    names = [str(root / name) for name in ('one.txt', 'two.txt')]
    assert sorted(files.paths) == sorted(hits.paths) == names
    assert list(files.iter_paths()) == [Path(path) for path in files.paths]
    assert all(not path.is_absolute() for path in files.iter_paths())
    assert all(m.location == f'{m.path}:1' for m in hits.matches[:])
    match = hits.matches[0]
    assert not repl.preview(match)['unsupported']
    assert (await repl.size(match, details=True))['length'] == len(match)
    assert sorted(m.path for m in hits.matches) == names
    assert json.loads(json.dumps(single.paths)) == [names[0]]
    assert (await read(Path(single.matches[0].path))).text == 'due'
    for values in (files, hits, files.paths[:2], hits.matches[:2], hits.paths[:2], single.matches, single.paths):
        view = repr(values)
        assert view.count(str(root.absolute())) == 1, view
        assert view.count(str(root)) == 1 and 'one.txt' in view, view
    for outside in ('outside.txt', str(root / '..' / 'outside.txt'), str(Path.cwd() / 'outside.txt')):
        sample = files.paths[:1]
        sample.append(outside)
        assert 'paths relative to' not in repr(sample) and repr(outside) in repr(sample)
        mixed = hits.matches[:1]
        mixed.append({'path': outside, 'line': 'later', 'lineNumber': 1})
        assert 'paths relative to' not in repr(mixed) and repr(outside) in repr(mixed)
await edit(single.paths[0], 'due', 'paid')
default = await glob('*.txt')
assert repr(default.paths[:2]) == repr(list(default.paths[:2]))
""", cwd=self.workspace)
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual((quarter / "one.txt").read_bytes(), b"paid\n")

    async def test_restored_relative_search_lists_keep_aliases_and_search_time_root_after_chdir(self) -> None:
        for home, word in [(self.workspace, "original"), (self.workspace / "elsewhere", "different")]:
            folder = home / "records/quarter"
            folder.mkdir(parents=True)
            for name in ("one", "two"):
                (folder / f"{name}.txt").write_text(f"{word} due\n", encoding="utf-8")
        manager = self.new_manager()
        pid = await self.cell(manager, """
home = Path.cwd()
p = Path('records/quarter')
g = await glob('*.txt', p)
s = await grep('due', p)
paths, rows = g.paths, s.matches
slice_paths, slice_rows, unique = paths[:2], rows[:2], s.paths[:2]
# Earlier list snapshots stored the absolute display root but not the original search path.
del paths._search_path, rows._search_path
os.getpid()
""")
        saved = await manager.kernel_state("snapshot")
        self.assertEqual(saved["status"], "ok", saved)
        await manager.shutdown_all()
        restored = await self.new_manager().run_code("""
os.chdir(home / 'elsewhere')
for view in (paths, rows, slice_paths, slice_rows, unique):
    text = repr(view[:2])
    assert text.count(str(home / p)) == 1 and str(Path.cwd() / p) not in text, text
    assert text.count(str(p)) == 1 and 'one.txt' in text and 'two.txt' in text, text
assert paths is g.paths and rows is s.matches
assert (await read(paths[0])).text == 'different due'
os.chdir(home)
assert (await read(paths[0])).text == 'original due'
os.getpid()
""", cwd=self.workspace)
        self.assertEqual(restored["status"], "ok", restored)
        self.assertTrue(restored["restored"]["restored"], restored)
        self.assertFalse(restored["restored"]["failed"])
        self.assertNotEqual(pid, restored["result"])

    async def test_search_list_print_and_slices_retain_absolute_paths_and_full_rows(self) -> None:
        catalog = self.make_search_catalog()
        manager = self.new_manager()
        reply = await manager.run_code(r"""
repo = Path('catalog').resolve()
src_py = await glob('*.txt', repo)
ref_hits = await grep('ready', repo)
ref_hits.matches[0]['source'] = 'sample item'
print('glob_src_sample', src_py.paths[:3])
print('match_sample', ref_hits.matches[:2])
print('file_sample', ref_hits.paths[:2])
print('full_paths', src_py.paths)
print('full_rows', ref_hits.matches)
print('unique_files', ref_hits.paths)
north, south = (str(repo / place / 'order.txt') for place in ('north', 'south'))
assert set(src_py.paths) == {north, south} == set(ref_hits.paths)
assert sorted(src_py.paths) == [north, south]
assert ref_hits.paths == list(dict.fromkeys(row.path for row in ref_hits.matches))
assert ref_hits['paths'][::-1] == list(reversed(ref_hits.paths))
assert json.loads(json.dumps(src_py.paths[::-1])) == list(reversed(src_py.paths))
assert json.loads(json.dumps(ref_hits.matches)) == list(ref_hits.matches)
assert json.loads(json.dumps(ref_hits.paths[:1])) == [ref_hits.matches[0].path]
path = ref_hits.paths[0]
assert type(path) is str and type(ref_hits.matches[0].path) is str and type(src_py.paths[0]) is str
assert str(path) == path and repr(path) == repr(str(Path(path))) and Path(path).is_absolute()
assert (await read(path)).text == 'ready\nready again'
changed = await edit(path, 'again', 'shipped')
assert changed.path == path
""", cwd=self.workspace)
        self.assertEqual(reply["status"], "ok", reply)
        lines = reply["stdout"].splitlines()
        self.assertEqual(len(lines), 6)
        for line in lines:
            self.assertEqual(line.count(str(catalog)), 1, line)
            self.assertNotIn("INCOMPLETE", line)
        for index in (0, 2, 3, 4, 5):
            self.assertIn("north/order.txt", lines[index])
            self.assertIn("south/order.txt", lines[index])
        self.assertIn("'source': 'sample item'", lines[1])
        self.assertIn("ready again", lines[4])
        self.assertCountEqual([p.read_bytes() for p in catalog.glob("*/order.txt")],
                              [b"ready\nready again\n", b"ready\nready shipped\n"])

    async def test_long_grep_slice_clips_only_the_displayed_line(self) -> None:
        line = "FIND " + "秋" * 9000
        repo = self.workspace / "catalog"
        repo.mkdir()
        (repo / "invoice.txt").write_text(line + "\n", encoding="utf-8")
        manager = self.new_manager()
        view = await self.cell(manager, "repo = Path('catalog').resolve()\nfound = await grep('FIND', repo)\n"
                                        "found.matches[0]['source'] = 'invoice'\nfound.matches[:1]")
        marker = line[:300] + "… (9005 chars)"
        self.assertIn(marker, view)
        self.assertEqual(view.count(str(repo)), 1)
        self.assertIn("'path': 'invoice.txt'", view)
        self.assertIn("'source': 'invoice'", view)
        self.assertNotIn("INCOMPLETE", view)
        self.assertFalse(any(p.is_file() for p in (self.data / "overflow").rglob("*")))
        await self.assert_cell_value(manager, "row = found.matches[0]\n"
                                     "(len(row.line), row.line == 'FIND ' + '秋' * 9000, "
                                     "json.loads(json.dumps(found.matches[:1]))[0] == row)", (9005, True, True))
        # An entry outside the display root prevents path shortening, but the row still gets a line preview.
        mixed = await self.cell(manager, "sample = found.matches[:1]\n"
                                         "sample.append({'path': 'outside.txt', 'source': 'sample'})\nsample")
        self.assertIn(marker, mixed)
        self.assertNotIn("paths relative to", mixed)
        self.assertIn(str(repo / "invoice.txt"), mixed)
        self.assertIn("'source': 'sample'", mixed)

    async def test_search_projections_keep_returned_data_after_the_directory_is_gone(self) -> None:
        tools = create_builtin_tools()
        line = "needle " + "字" * 900
        with tempfile.TemporaryDirectory(dir=self.workspace) as directory:
            root = Path(directory)
            target = root / "a:b sample.txt"
            target.write_text(f"header\nneedle due\n{line}\nneedle last", encoding="utf-8")
            (root / "other.txt").touch()
            files = await tools["glob"]("*.txt", root, limit=1)
            hits = await tools["grep"]("needle", root, scope="all", limit=2)
        with patch("python_repl_core.search_results.Path", wraps=Path) as make_path:
            paths = files.iter_paths()
            make_path.assert_not_called()
            self.assertEqual(next(paths), Path(files.paths[0]))
            make_path.assert_called_once_with(files.paths[0])
        self.assertEqual(list(files.iter_paths()), list(map(Path, files.paths)))
        self.assertTrue(all(type(p) is str for p in files.paths))
        self.assertTrue(files.truncated and hits.outputCapped)
        self.assertEqual(hits.scope, "all")
        for match, number, text in zip(hits.matches[::-1], (3, 2), (line, "needle due"), strict=True):
            self.assertEqual(match.location, f"{target}:{number}")
            self.assertEqual((match.path, match.lineNumber, match.line), (str(target), number, text))
            self.assertEqual(json.loads(json.dumps(match)), {"path": str(target), "lineNumber": number, "line": text})
            with self.assertRaises(AttributeError):
                match.location = "changed"
        self.assertTrue(hits.matches[:0]._incomplete)

    async def test_search_list_samples_distinguish_limited_display_from_partial_search(self) -> None:
        catalog = self.make_search_catalog()
        tools = create_builtin_tools()
        files = await tools["glob"]("*.txt", catalog)
        hits = await tools["grep"]("ready", catalog)
        with (patch("python_repl.workbench.builtin_tools._GLOB_SHOW", 1),
              patch("python_repl.workbench.builtin_tools._GREP_SHOW", 1)):
            for values, count in ((files.paths, 2), (hits.paths, 2), (hits.matches, 4)):
                self.assertIn(f"showing 1 of {count} retained items", repr(values))
                self.assertNotIn("INCOMPLETE", repr(values))
                self.assertEqual(len(values), count)
                self.assertNotIn("showing", repr(values[-1:]))
        partial = await tools["grep"]("ready", catalog, limit=1)
        limited = await tools["glob"]("*.txt", catalog, limit=1)
        for values in (partial.paths, partial.matches, limited.paths):
            for selected in (values, values[:1], values[:0]):
                self.assertIn("INCOMPLETE search", repr(selected))
        no_hits = await tools["grep"]("missing", catalog)
        self.assertEqual(repr(no_hits.paths), "[]")
        self.assertEqual(repr(no_hits.matches[:2]), "[]")

    async def test_search_list_snapshots_reload_full_results_slices_and_legacy_fields(self) -> None:
        catalog = self.make_search_catalog()
        manager = self.new_manager()
        pid = await self.cell(manager, """
repo = Path('catalog').resolve()
files = await glob('*.txt', repo)
hits = await grep('ready', repo)
file_list = files.paths
rows = hits.matches
sliced = rows[:2]
unique = hits.paths[:2]
# Earlier snapshots used plain lists of paths and _NestedList match rows without a grep root.
from python_repl.workbench.builtin_tools import _NestedList, _NestedResult
legacy_files = dict.__new__(type(files))
dict.update(legacy_files, dict(files, paths=list(file_list)))
legacy_hits = dict.__new__(type(hits))
dict.update(legacy_hits, {k: v for k, v in hits.items() if k not in ('root', 'searchPath')})
old_row = _NestedResult(rows[0])
old_slice = rows[:1]
list.__setitem__(old_slice, 0, old_row)
detached = _NestedResult(old_row)
dict.__setitem__(legacy_hits, 'matches', _NestedList([old_row, *rows[1:]]))
assert type(dict.__getitem__(legacy_files, 'paths')) is list
assert type(dict.__getitem__(legacy_hits, 'matches')) is _NestedList
os.getpid()
""")
        saved = await manager.kernel_state("snapshot")
        self.assertEqual(saved["status"], "ok", saved)
        await manager.shutdown_all()
        restored = await self.new_manager().run_code("""
assert file_list is files.paths and rows is hits.matches
assert old_row.location == f'{old_row.path}:{old_row.lineNumber}'
assert old_row is old_slice[0] is legacy_hits.matches[0]
assert not hasattr(detached, 'location') and dict(detached) == dict(old_row)
assert list(legacy_files.iter_paths()) == [Path(path) for path in files.paths]
assert legacy_files.paths == files.paths and legacy_hits.paths == hits.paths
assert sliced == hits.matches[:2] and unique == hits.paths[:2]
assert all(type(p) is str and Path(p).is_absolute() for p in unique)
assert (await read(legacy_hits.paths[0])).text.startswith('ready')
for values in (legacy_files.paths[:2], legacy_hits.matches[:2], legacy_hits.paths, legacy_hits,
               file_list, rows, sliced, unique):
    print(values if isinstance(values, list) else repr(values).splitlines()[0])
os.getpid()
""", cwd=self.workspace)
        self.assertEqual(restored["status"], "ok", restored)
        self.assertTrue(restored["restored"]["restored"], restored)
        self.assertFalse(restored["restored"]["failed"])
        self.assertNotEqual(pid, restored["result"])
        lines = restored["stdout"].splitlines()
        self.assertEqual(len(lines), 8)
        for line in lines:
            self.assertEqual(line.count(str(catalog)), 1, line)

    async def test_explicit_newlines_are_literal_and_plain_edits_keep_local_endings(self) -> None:
        manager = self.new_manager()
        target = self.workspace / "orders.txt"
        target.write_bytes(b"draft\r\npaid\r\nsent\n")
        await self.assert_cell_value(manager, r"(await edit('orders.txt', '\r\n', '\n', replace_all=True)).replacements", 2)
        self.assertEqual(target.read_bytes(), b"draft\npaid\nsent\n")
        target.write_bytes(b"draft\r\npaid\nsent\r\n")
        await self.assert_cell_value(manager, r"(await edit('orders.txt', '\n', '\r\n', replace_all=True, force=True)).replacements", 1)
        self.assertEqual(target.read_bytes(), b"draft\r\npaid\r\nsent\r\n")
        await self.cell(manager, r"await edit('orders.txt', 'draft\npaid', 'ready\nbilled')")
        self.assertEqual(target.read_bytes(), b"ready\r\nbilled\r\nsent\r\n")
        await self.cell(manager, r"await edit('orders.txt', 'billed\r\nsent', 'billed\ndone')")
        self.assertEqual(target.read_bytes(), b"ready\r\nbilled\ndone\r\n")

    async def test_explicit_glob_root_is_the_only_root_and_paths_round_trip(self) -> None:
        manager = self.new_manager()
        repo = self.workspace / "catalog"
        for path in (self.workspace / "src/cwd.py", repo / "src/top.py", repo / "src/new/item.py",
                     repo / "catalog/src/nested.py", repo / "other/src/extra.py"):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(path.stem, encoding="utf-8")
        preview = await self.cell(manager, "repo = Path('catalog').resolve()\nawait glob('src/**/*.py', repo)")
        self.assertEqual(preview.count(str(repo)), 1)
        self.assertIn("\nsrc/new/item.py", preview)
        await self.assert_cell_value(manager, "rows = [(p, (await read(p)).text) for p in _.paths]\nsorted(rows)",
                                     [(str(repo / "src/new/item.py"), "item"), (str(repo / "src/top.py"), "top")])
        await self.assert_cell_value(manager, "list((await glob('catalog/src/*.py', 'catalog')).paths)",
                                     ["catalog/catalog/src/nested.py"])
        await self.assert_cell_value(manager, "(await glob('catalog/src/*.py')).paths", ["catalog/src/top.py"])
        await self.assert_cell_value(manager, "(await glob('src/**/*.py')).paths", ["src/cwd.py"])

    async def test_grep_include_uses_one_root_with_and_without_ripgrep(self) -> None:
        t = create_builtin_tools()
        names = ("src/order.txt", "src/detail/paid.txt", "src/order.py", "other/src/else.txt",
                 ".hidden/private.txt", "src/.hidden/notes.txt", "src/node_modules/cache.txt")
        for name in names:
            path = self.workspace / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("ready\n", encoding="utf-8")
        (self.workspace / "src/receipt.txt").write_bytes(b"ready\n\0binary preview\n")
        (self.workspace / "src/latest.txt").symlink_to("order.txt")
        for rg in dict.fromkeys([None, shutil.which("rg")]):
            with self.subTest(rg=bool(rg)), patch("python_repl.workbench.builtin_tools.shutil.which", return_value=rg):
                for scope, expected in [("normal", names[:2]), ("all", (*names[:2], names[5]))]:
                    hits = await t["grep"]("ready", self.workspace, include="src/**/*.txt", scope=scope, limit=len(expected))
                    self.assertFalse(hits.outputCapped)
                    self.assertEqual({m.path for m in hits.matches}, {str(self.workspace / n) for n in expected})
                    self.assertEqual({(await t["read"](m.path)).text for m in hits.matches}, {"ready"})
                    self.assertEqual(repr(hits).count(str(self.workspace)), 1)
                    self.assertIn("matching files", repr(hits))
                capped = await t["grep"]("ready", self.workspace, include="src/**/*.txt", limit=1)
                self.assertTrue(capped.outputCapped)
                empty = await t["grep"]("pending", self.workspace, include="src/**/*.txt")
                self.assertIn("0 matches", repr(empty))
                self.assertNotIn("files", repr(empty).splitlines()[0].split(" under ")[0])
                self.assertIn("readable part", repr(empty))
                with self.assertRaises(ToolCallError):
                    await t["grep"]("[", self.workspace, include="*.missing")

    async def test_grep_byte_limit_applies_to_the_selected_files(self) -> None:
        search = create_builtin_tools()["grep"]
        for department, content in (("orders", "ready"), ("archive", "ready " + "a" * 8192)):
            directory = self.workspace / department
            directory.mkdir()
            (directory / "report.txt").write_text(content, encoding="utf-8")
        for rg in dict.fromkeys([None, shutil.which("rg")]):
            with (self.subTest(rg=bool(rg)),
                  patch("python_repl.workbench.builtin_tools.shutil.which", return_value=rg),
                  patch("python_repl.workbench.builtin_tools._GREP_MAX_BYTES", 4096)):
                small = await search("ready", self.workspace, include="orders/*.txt")
                self.assertFalse(small.outputCapped)
                self.assertEqual([m.line for m in small.matches], ["ready"])
                large = await search("ready", self.workspace, include="archive/*.txt")
                self.assertTrue(large.outputCapped)
                self.assertIn("INCOMPLETE", repr(large))

    async def test_bash_named_arguments_timeout_and_failures_at_call_site(self) -> None:
        manager = self.new_manager()
        (self.workspace / "job").mkdir()
        preview = await self.cell(manager, r'''d = Path('job')
await bash("[[ -n $BASH_VERSION ]] || exit 3; pwd; cat; printf err >&2; exit 7", workdir=d, stdin="raw $word\nlast", run_in_background=False)''')
        self.assertIn("exitCode=7", preview)
        self.assertIn("[stderr]\nerr", preview)
        await self.assert_cell_value(
            manager, "(_.kind, Path(_.cwd) == d.resolve(), _.stdout.text.splitlines(), _.stderr.text)",
            ("foreground", True, [str(self.workspace / "job"), "raw $word", "last"], "err"),
        )
        await self.assert_cell_value(
            manager, "os.environ['WORDS'] = 'parent'\n"
                     "r = await bash('printf %s \"$WORDS\"', cwd=d, env={'WORDS': 'mixed words'})\n"
                     "empty = await bash('printf %s \"$WORDS\"', env={'WORDS': None})\n"
                     "(r.stdout.text, empty.stdout.text, os.environ['WORDS'])",
            ("mixed words", "", "parent"),
        )
        preview = await self.cell(manager, "await bash('printf early; printf note >&2; sleep 5', timeoutMs=150)")
        self.assertIn("TIMED OUT", preview)
        self.assertIn("early", preview)
        self.assertIn("note", preview)
        self.assertEqual(await self.cell(manager, "(_.timedOut, _.exitCode, _.signal)"), "(True, None, 'SIGKILL')")
        self.assertIn("no output", await self.cell(manager, "await bash('true')"))
        for options in ("run_in_background=True", "typo=True", "cwd=d, workdir=d", "timeout_ms=10, timeoutMs=20", "env=[]"):
            res = await manager.run_code(f"await bash('touch started', {options})", cwd=self.workspace)
            self.assertEqual(res["status"], "error", (options, res))
        bad_cmd = await manager.run_code("await bash(['echo', 'hi'])", cwd=self.workspace)
        self.assertEqual(bad_cmd["status"], "error", bad_cmd)
        self.assertEqual(bad_cmd["error"]["ename"], "ToolCallError")
        self.assertIn("(got list)", bad_cmd["error"]["evalue"])
        self.assertFalse((self.workspace / 'started').exists())

    @unittest.skipUnless(shutil.which("rg"), "requires ripgrep")
    async def test_normal_scope_ignores_user_ripgrep_configuration(self) -> None:
        manager = self.new_manager()
        for name in ("visible.txt", "ignored.txt", ".hidden.txt"):
            (self.workspace / name).write_text("needle\n", encoding="utf-8")
        (self.workspace / ".ignore").write_text("ignored.txt\n", encoding="utf-8")
        (self.workspace / "rg-options").write_text("--hidden\n--no-ignore\n", encoding="utf-8")
        setup = await manager.run_code("os.environ['RIPGREP_CONFIG_PATH'] = str(Path('rg-options').resolve())",
                                       cwd=self.workspace)
        self.assertEqual(setup["status"], "ok", setup)
        for code in ("await grep('needle')", "await grep('needle', include='*.txt')"):
            preview = await self.cell(manager, code)
            self.assertIn("visible.txt:1: needle", preview)
            self.assertNotIn(".hidden.txt", preview)
            self.assertNotIn("ignored.txt", preview)
        miss = await self.cell(manager, "await grep('only_in_hidden')")
        self.assertIn("0 matches", miss)
        self.assertIn("scope='all'", miss)

    async def test_search_errors_show_partial_coverage_and_keep_the_matches(self) -> None:
        manager = self.new_manager()
        (self.workspace / "ok.txt").write_text("visible\n", encoding="utf-8")
        for name in ("denied", ".venv/denied", "node_modules/denied"):
            directory = self.workspace / name
            directory.mkdir(parents=True)
            (directory / "inside.txt").write_text("visible\n", encoding="utf-8")
            directory.chmod(0)
            self.addCleanup(directory.chmod, 0o700)
        if os.access(self.workspace / "denied", os.R_OK):
            self.skipTest("This account can read mode-000 directories")
        for code in ("await glob('*.txt')", "await grep('visible', scope='all')",
                     "await grep('visible', scope='all', include='*.txt')"):
            preview = await self.cell(manager, code)
            self.assertIn("INCOMPLETE", preview)
            self.assertIn("ok.txt", preview)
            self.assertIn("denied", preview)
            self.assertEqual(await self.cell(manager, "r = _\n[Path(e.path).name for e in r.unreadable]"), repr(["denied"]))
            self.assertIn("INCOMPLETE search", await self.cell(manager, "r.paths[:1]"))
        preview = await self.cell(manager, "await grep('absent', scope='all')")
        self.assertIn("0 matches", preview)
        self.assertNotIn("0 files", preview)
        self.assertIn("INCOMPLETE", preview)
        self.assertIn("INCOMPLETE search", await self.cell(manager, "_.matches[:2]"))
        response = await manager.run_code("await grep('[')", cwd=self.workspace)
        self.assertEqual(response["error"]["ename"], "ToolCallError")

    async def test_grep_without_ripgrep_handles_files_but_reports_unsupported_ignore_rules(self) -> None:
        grep = create_builtin_tools()["grep"]
        (self.workspace / "source.txt").write_text("a.b\na?b\n", encoding="utf-8")
        (self.workspace / ".ignore").write_text("source.txt\n", encoding="utf-8")
        with patch("python_repl.workbench.builtin_tools.shutil.which", return_value=None):
            for include in (None, "*.txt"):
                with self.assertRaisesRegex(ToolCallError, "ignore files require"):
                    await grep("a.b", self.workspace, include=include)
            result = await grep("A.B", self.workspace, include="*.txt", scope="all", fixed_strings=True,
                                case_sensitive=False, limit=1)
            self.assertFalse(result.outputCapped)
            self.assertEqual([(m.lineNumber, m.line) for m in result.matches], [(1, "a.b")])
            result = await grep("a.b", self.workspace / "source.txt", limit=1)
            self.assertTrue(result.outputCapped)

    async def test_bash_large_output_separates_display_from_retained_bytes(self) -> None:
        manager = self.new_manager()
        preview = await self.cell(manager, "await bash(\"printf '%04200000d' 0; printf one >&2\")")
        self.assertIn("stdout truncated", preview)
        self.assertIn("[stderr]\none", preview)
        self.assertLess(len(preview), 5000)
        data = await self.cell(manager, "r = _\n(r.exitCode, len(r.stdout.text), r.stdout.truncated, r.stderr.truncated)")
        self.assertEqual(data, repr((0, 4 * 1024 * 1024, True, False)))
        await self.assert_cell_value(manager, "p = Path(r.stdout.spillPath)\n"
                                              "(p.read_bytes() == b'0' * 4_200_000, 'spillPath' in r.stderr)", (True, False))
        (saved,) = self.data.rglob("bash-stdout-*.bin")
        self.assertIn(str(saved), preview)

    async def test_bash_capture_boundary_full_binary_files_and_unique_paths(self) -> None:
        limit = 4 * 1024 * 1024
        capture_dir = self.data / "overflow"
        bash = create_builtin_tools(capture_dir=capture_dir)["bash"]
        out = bytes(range(256)) * (limit // 256)
        err = bytes(reversed(range(256))) * (limit // 256)
        out_file, err_file = self.workspace / "out", self.workspace / "err"
        out_file.write_bytes(out)
        err_file.write_bytes(err[:-1])
        command = "cat out; cat err >&2; exit 7"
        result = await bash(command, workdir=self.workspace)
        self.assertEqual(result.exitCode, 7)
        self.assertFalse(result.stdout.truncated or result.stderr.truncated)
        self.assertNotIn("spillPath", result.stdout)
        self.assertFalse(capture_dir.exists())

        out += b"\xff"
        err += bytes(range(256)) * 3072 + b"\x00end\r\n\x80"
        out_file.write_bytes(out)
        err_file.write_bytes(err)
        results = await asyncio.gather(*(bash(command, workdir=self.workspace) for _ in range(2)))
        paths = set()
        for result in results:
            self.assertEqual(result.exitCode, 7)
            view = repr(result)
            for name, expected in (("stdout", out), ("stderr", err)):
                stream = result[name]
                self.assertTrue(stream.truncated)
                self.assertEqual(stream.text, expected[:limit].decode("utf-8", errors="replace"))
                path = Path(stream.spillPath)
                self.assertTrue(path.is_absolute())
                self.assertEqual(path.parent, capture_dir)
                self.assertEqual(path.read_bytes(), expected)
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                self.assertNotIn(path, paths)
                self.assertIn(str(path), view[:1500])
                paths.add(path)
        self.assertEqual(set(capture_dir.iterdir()), paths)

    async def test_bash_capture_errors_keep_partial_preview_and_other_channel(self) -> None:
        directory = self.data / "captures"
        (self.workspace / "payload").write_bytes(b"x" * (4 * 1024 * 1024 + 1))
        bash = create_builtin_tools(capture_dir=directory)["bash"]
        open_capture = tempfile.NamedTemporaryFile

        def fail_write(**options):
            destination = open_capture(**options)
            if "stdout" in options["prefix"]:
                write = destination.write

                def write_partial(chunk):
                    write(chunk[:7])
                    raise OSError("fixture write failure")

                destination.write = write_partial
            return destination

        with patch("python_repl.workbench.builtin_tools.tempfile.NamedTemporaryFile", side_effect=fail_write):
            result = await bash("cat payload; cat payload >&2; exit 3", workdir=self.workspace)
        self.assertEqual(result.exitCode, 3)
        self.assertTrue(result.stdout.truncated)
        self.assertIn("fixture write failure", result.stdout.spillError)
        self.assertIn("fixture write failure", repr(result))
        self.assertNotIn("spillPath", result.stdout)
        self.assertEqual(len(result.stdout.text), 4 * 1024 * 1024)
        self.assertEqual(Path(result.stderr.spillPath).read_bytes(), (self.workspace / "payload").read_bytes())
        self.assertEqual(list(directory.iterdir()), [Path(result.stderr.spillPath)])

        for location in (None, self.workspace / "payload"):
            local_bash = create_builtin_tools(capture_dir=location)["bash"]
            result = await local_bash("cat payload", workdir=self.workspace)
            self.assertTrue(result.stdout.truncated)
            self.assertNotIn("spillPath", result.stdout)
            self.assertTrue(result.stdout.spillError)
            self.assertIn(result.stdout.spillError, repr(result))
            self.assertFalse(result.stderr.truncated)

    async def test_cancel_during_second_stream_removes_unreturned_captures(self) -> None:
        directory = self.data / "captures"
        bash = create_builtin_tools(capture_dir=directory)["bash"]
        (self.workspace / "payload").write_bytes(b"x" * (4 * 1024 * 1024 + 1))
        open_capture = tempfile.NamedTemporaryFile

        def cancel_on_stderr(**options):
            destination = open_capture(**options)
            if "stderr" in options["prefix"]:
                asyncio.get_running_loop().call_soon(running.cancel)
            return destination

        with patch("python_repl.workbench.builtin_tools.tempfile.NamedTemporaryFile", side_effect=cancel_on_stderr):
            running = asyncio.create_task(bash("cat payload; cat payload >&2", workdir=self.workspace))
            with self.assertRaises(asyncio.CancelledError):
                await running
        self.assertEqual(list(directory.iterdir()), [])

    async def test_bash_timeout_saves_all_bytes_emitted_before_termination(self) -> None:
        directory = self.data / "captures"
        bash = create_builtin_tools(capture_dir=directory)["bash"]
        payload = b"prefix\x00" * 600000
        (self.workspace / "payload").write_bytes(payload)
        result = await bash("cat payload; printf ready >&2; sleep 5", workdir=self.workspace, timeoutMs=400)
        self.assertTrue(result.timedOut)
        self.assertEqual(result.signal, "SIGKILL")
        self.assertEqual(result.stderr.text, "ready")
        self.assertNotIn("spillPath", result.stderr)
        self.assertEqual(Path(result.stdout.spillPath).read_bytes(), payload)

    async def test_read_line_with_a_mutated_field_and_a_cycle_renders_once(self) -> None:
        target = self.workspace / "orders.txt"
        target.write_text("subtotal", encoding="utf-8")
        page = await create_builtin_tools()["read"](target)
        row = page.lines[0]
        row["text"] = None
        row["extra"] = row
        render = type(row)._render
        with patch.object(type(row), "_render", autospec=True, side_effect=render) as calls:
            self.assertEqual(repr(row), "{'number': 1, 'text': None, 'extra': {...}}")
        self.assertLessEqual(calls.call_count, 2)

    async def test_read_line_list_clips_long_lines_in_slices_and_marks_eof(self) -> None:
        long_line = "甲" * 9005
        sample = self.workspace / "long_lines.txt"
        sample.write_text("\n".join([long_line] + [f"line-{i:04d}" for i in range(2, 352)]) + "\n", encoding="utf-8")
        manager = self.new_manager()

        first_slice = await self.cell(
            manager,
            "r = await read('long_lines.txt', offset=1, limit=300)\n"
            "r.lines[:1]",
        )
        single_row = await self.cell(manager, "r.lines[0]")
        plain_wrapped = await self.cell(manager, "[r.lines[0]]")
        marker = long_line[:300] + "… (9005 chars)"
        self.assertIn(marker, first_slice)
        self.assertIn(marker, single_row)
        self.assertIn(marker, plain_wrapped)
        self.assertFalse(any(p.is_file() for p in (self.data / "overflow").rglob("*")))
        await self.assert_cell_value(
            manager,
            "(len(r.lines), len(r.lines[0].text), r.lines[0].text == '甲' * 9005, "
            "r.lines[0] == {'number': 1, 'text': '甲' * 9005}, "
            "json.loads(json.dumps(r.lines[0])) == {'number': 1, 'text': '甲' * 9005}, "
            "json.loads(json.dumps(r.lines[:1])) == [{'number': 1, 'text': '甲' * 9005}])",
            (300, 9005, True, True, True, True),
        )

        # Displaying r.lines directly caps items while keeping all retained lines accessible.
        full_lines_view = await self.cell(manager, "r.lines")
        self.assertIn("(showing 250 of 300 retained lines)", full_lines_view)

        # Legacy _NestedList + _NestedResult snapshot upgrades in-place without breaking aliases or mutations.
        await manager.run_code(
            "from python_repl.workbench.builtin_tools import _NestedList, _NestedResult\n"
            "legacy = dict.__new__(type(r))\n"
            "dict.update(legacy, dict(r))\n"
            "legacy_list = _NestedList(_NestedResult(row) for row in r.lines)\n"
            "dict.__setitem__(legacy, 'lines', legacy_list)\n"
            "alias = legacy.lines\n"
            "row = alias[0]\n",
            cwd=self.workspace,
        )
        saved = await manager.kernel_state("snapshot")
        self.assertEqual(saved["status"], "ok", saved)
        await manager.shutdown_all()

        reopened = self.new_manager()
        check = await reopened.run_code(
            "assert alias is legacy.lines and row is legacy.lines[0]\n"
            "alias[0]['via_alias'] = 123\n"
            "row['via_row'] = 456\n"
            "assert legacy.lines[0]['via_alias'] == 123 and legacy.lines[0]['via_row'] == 456\n"
            "alias.append({'number': 999, 'text': 'added'})\n"
            "assert len(legacy.lines) == 301 and legacy.lines[-1]['text'] == 'added'\n"
            "(type(alias).__name__, type(row).__name__, len(legacy.lines[0].text), str(row), str(alias[:1]))",
            cwd=self.workspace,
        )
        self.assertEqual(check["status"], "ok", check)
        self.assertIn("'_ReadLineList'", check["result"])
        self.assertIn("'_ReadLine'", check["result"])
        self.assertIn("9005", check["result"])
        self.assertIn("… (9005 chars)", check["result"])

        # Next page marks end of file explicitly, as does reading an empty file.
        eof_page = await self.cell(reopened, "await read('long_lines.txt', offset=301, limit=300)")
        self.assertIn("── end of file (351 lines) ──", eof_page)
        self.assertNotIn("more below", eof_page)

        empty = self.workspace / "empty.txt"
        empty.write_text("", encoding="utf-8")
        empty_page = await self.cell(reopened, "await read('empty.txt')")
        self.assertIn("── end of file (0 lines) ──", empty_page)

    async def test_require_complete_reads_large_json_spill_and_verifies_view_in_kernel(self) -> None:
        manager = self.new_manager()
        script = (
            "import json\n"
            "items = [{'id': i, 'status': 'ok', 'pad': 'x' * 200} for i in range(19826)]\n"
            "items.append({'id': 19826, 'status': 'failed', 'error': 'boom'})\n"
            "print(json.dumps(items))\n"
        )
        (self.workspace / "gen_json.py").write_text(script, encoding="utf-8")

        res = await manager.run_code(
            """
import ast, json
r = await bash("python3 gen_json.py")
full_text = await repl.require_complete(r)
rows = json.loads(full_text)
short_ok = await repl.require_complete(await bash("printf ok"))
(
    r.stdout.truncated,
    r.stdout.keptBytes,
    r.stdout.totalBytes,
    len(r.stdout.spillSha256),
    r.stdout.spillPath,
    str(r),
    len(rows),
    rows[-1],
    short_ok,
)
""",
            cwd=self.workspace,
        )
        self.assertEqual(res["status"], "ok", res)
        import ast

        truncated, kept_bytes, total_bytes, sha_len, spill_path, view, count, last_row, short_ok = ast.literal_eval(
            res["result"]
        )
        self.assertTrue(truncated)
        self.assertEqual(kept_bytes, _BASH_MAX_BYTES)
        self.assertGreater(total_bytes, _BASH_MAX_BYTES)
        self.assertEqual(sha_len, 64)
        self.assertIn(f"in-memory text holds prefix {kept_bytes} of {total_bytes} bytes", view)
        self.assertEqual(view.count(spill_path), 1)
        self.assertIn("await repl.require_complete(_)", view)
        self.assertIn("…\n[…", view)
        self.assertLess(len(view.encode("utf-8")), 1500)
        self.assertIn("prefix characters in .stdout.text", view)
        self.assertEqual(count, 19827)
        self.assertEqual(last_row, {"id": 19826, "status": "failed", "error": "boom"})
        self.assertEqual(short_ok, "ok")

        await manager.run_code("r", cwd=self.workspace)
        followup = await manager.run_code("json.loads(await repl.require_complete(_))[-1]['id']", cwd=self.workspace)
        self.assertEqual(followup["result"], str(last_row["id"]))

    async def test_require_complete_recovers_split_multibyte_utf8_across_cut_boundary(self) -> None:
        bash = create_builtin_tools(capture_dir=self.data / "captures")["bash"]
        expected = ("a" * (_BASH_MAX_BYTES - 1)) + "中文测试边界\n"
        payload = expected.encode("utf-8")
        (self.workspace / "utf8_split.bin").write_bytes(payload)

        result = await bash("cat utf8_split.bin", workdir=self.workspace)
        self.assertTrue(result.stdout.truncated)
        self.assertIn("\ufffd", result.stdout.text)

        complete = await require_complete_stream(result)
        self.assertEqual(complete, expected)
        self.assertNotIn("\ufffd", complete)

    async def test_require_complete_supports_large_stderr(self) -> None:
        bash = create_builtin_tools(capture_dir=self.data / "captures")["bash"]
        expected_err = ("ERR:" * 1_100_000) + "tail-err\n"
        (self.workspace / "err.txt").write_text(expected_err, encoding="utf-8")

        result = await bash("cat err.txt >&2", workdir=self.workspace)
        self.assertTrue(result.stderr.truncated)
        self.assertFalse(result.stdout.truncated)
        self.assertEqual(await require_complete_stream(result, "stdout"), "")
        self.assertEqual(await require_complete_stream(result, "stderr"), expected_err)

    async def test_require_complete_exit_timeout_and_signal_checks(self) -> None:
        bash = create_builtin_tools(capture_dir=self.data / "captures")["bash"]
        large_err = ("x" * (_BASH_MAX_BYTES + 200)) + "end\n"
        (self.workspace / "fail.txt").write_text(large_err, encoding="utf-8")

        failed = await bash("cat fail.txt; printf oops >&2; exit 7", workdir=self.workspace)
        with self.assertRaisesRegex(ValueError, "exitCode=7"):
            await require_complete_stream(failed)
        self.assertEqual(await require_complete_stream(failed, check_exit=False), large_err)
        self.assertEqual(await require_complete_stream(failed, "stderr", check_exit=False), "oops")

        timed_out = await bash("printf partial; sleep 5", workdir=self.workspace, timeoutMs=300)
        with self.assertRaisesRegex(ValueError, "timed out"):
            await require_complete_stream(timed_out, check_exit=False)

        signaled = await bash("kill -9 $$", workdir=self.workspace)
        with self.assertRaisesRegex(ValueError, "signal"):
            await require_complete_stream(signaled, check_exit=False)

        with self.assertRaisesRegex(ValueError, "stream must be"):
            await require_complete_stream(failed, "stdin")  # type: ignore[arg-type]
        with self.assertRaisesRegex(ValueError, "foreground"):
            await require_complete_stream({"kind": "background"})

    async def test_require_complete_rejects_corrupted_truncated_or_missing_spill(self) -> None:
        bash = create_builtin_tools(capture_dir=self.data / "captures")["bash"]
        payload = b"y" * (_BASH_MAX_BYTES + 128)
        (self.workspace / "big.bin").write_bytes(payload)

        no_capture_bash = create_builtin_tools(capture_dir=None)["bash"]
        no_cap = await no_capture_bash("cat big.bin", workdir=self.workspace)
        self.assertEqual(no_cap.stdout.totalBytes, len(payload))
        self.assertEqual(no_cap.stdout.keptBytes, _BASH_MAX_BYTES)
        with self.assertRaisesRegex(ValueError, "no capture directory"):
            await require_complete_stream(no_cap)

        result = await bash("cat big.bin", workdir=self.workspace)
        spill = Path(result.stdout.spillPath)
        self.assertEqual(result.stdout.spillSha256, hashlib.sha256(payload).hexdigest())

        # Same-size byte flip fails checksum check.
        tampered = bytearray(payload)
        tampered[-1] = ord("Z")
        spill.write_bytes(bytes(tampered))
        with self.assertRaisesRegex(ValueError, f"checksum mismatch.*{spill.name}"):
            await require_complete_stream(result)

        # Truncated spill fails size check.
        spill.write_bytes(payload[:-10])
        with self.assertRaisesRegex(ValueError, f"size mismatch.*{spill.name}"):
            await require_complete_stream(result)

        # Missing spill raises clear read error.
        spill.unlink()
        with self.assertRaisesRegex(ValueError, f"could not read.*{spill.name}"):
            await require_complete_stream(result)

    async def test_require_complete_legacy_snapshot_compatibility(self) -> None:
        legacy_ok = {
            "kind": "foreground",
            "exitCode": 0,
            "signal": None,
            "timedOut": False,
            "stdout": {"text": "legacy-ok\n", "truncated": False},
            "stderr": {"text": "", "truncated": False},
        }
        self.assertEqual(await require_complete_stream(legacy_ok), "legacy-ok\n")

        legacy_spill = self.data / "legacy.bin"
        legacy_spill.parent.mkdir(parents=True, exist_ok=True)
        legacy_spill.write_bytes(b"legacy-data")
        legacy_truncated = {
            "kind": "foreground",
            "exitCode": 0,
            "signal": None,
            "timedOut": False,
            "stdout": {
                "text": "legacy-head",
                "truncated": True,
                "spillPath": str(legacy_spill),
            },
            "stderr": {"text": "", "truncated": False},
        }
        with self.assertRaisesRegex(ValueError, rf"without integrity metadata.*existing unverified capture is at .*{legacy_spill.name}"):
            await require_complete_stream(legacy_truncated)

        legacy_spill.unlink()
        with self.assertRaisesRegex(ValueError, rf"without integrity metadata.*referenced capture .*{legacy_spill.name} is missing"):
            await require_complete_stream(legacy_truncated)

    async def test_grep_tail_match_previews_context_for_utf8_regex_literal_fallback_and_snapshots(self) -> None:
        prefix = "甲" * 4000 + "abc" * 1500  # 8,500 chars; 16,500+ UTF-8 bytes before tail match
        long_a = json.dumps({"head": prefix, "tail": "命中_中文异常_BOOM_1", "after": "z" * 400}, ensure_ascii=False)
        long_b = json.dumps({"head": prefix, "tail": "命中_中文异常_BOOM_[2]"}, ensure_ascii=False)
        catalog = self.workspace / "logs"
        catalog.mkdir()
        (catalog / "a.json").write_text(long_a + "\n", encoding="utf-8")
        (catalog / "b.json").write_text(long_b + "\nshort ok 中文异常_BOOM_1\n", encoding="utf-8")

        from python_repl.workbench.builtin_tools import _GrepMatch, _LINE_SHOW, _SearchMatch

        edges = self.workspace / "edges"
        edges.mkdir()
        (edges / "short.txt").write_text("普通短行 合法中文_BOOM_1\n", encoding="utf-8")
        (edges / "head.txt").write_text("中文异常_BOOM_1 " + "x" * 350 + "\n", encoding="utf-8")
        (edges / "crlf.txt").write_bytes(("x" * 350 + "CRLF_中文异常_BOOM_1\r\n").encode("utf-8"))
        cross_70 = "p" * 270 + "CROSS_HEAD_" + "m" * 48 + "_CROSS_TAIL" + "q" * 200
        cross_350 = "h" * 200 + "WIDE_START_" + "w" * 339 + "t" * 200
        (edges / "cross.txt").write_text(f"{cross_70}\n{cross_350}\n", encoding="utf-8")
        nonutf8_file = edges / "nonutf8.bin"
        nonutf8_file.write_bytes(b"hdr:" + b"\x80\x81" * 175 + "合法中文_BOOM_1\n".encode("utf-8"))

        grep = create_builtin_tools()["grep"]
        for rg_bin in dict.fromkeys([None, shutil.which("rg")]):
            with patch("python_repl.workbench.builtin_tools.shutil.which", return_value=rg_bin):
                rx_res = await grep(r"中文异常_BOOM_(?:1|\[2\])", catalog)
                lit_res = await grep("中文异常_BOOM_[2]", catalog, fixed_strings=True)

                short_rows = [r for r in rx_res.matches if Path(r.path).name == "b.json" and r.lineNumber == 2]
                long_a_rows = [r for r in rx_res.matches if Path(r.path).name == "a.json"]
                self.assertEqual(len(short_rows), 1)
                self.assertIs(type(short_rows[0]), _GrepMatch)
                self.assertFalse(hasattr(short_rows[0], "_match_span"))
                self.assertEqual(len(long_a_rows), 1)
                self.assertIs(type(long_a_rows[0]), _SearchMatch)
                self.assertIsNotNone(long_a_rows[0]._match_span)

                for view in (str(rx_res), str(rx_res.matches[0]), str(rx_res.matches[:2])):
                    self.assertIn("中文异常_BOOM", view)
                    self.assertLess(len(view.encode("utf-8")), 1500)
                self.assertIn("short ok 中文异常_BOOM_1", str(rx_res))  # short lines stay untouched

                head_res = await grep("中文异常_BOOM_1", edges / "head.txt")
                self.assertIs(type(head_res.matches[0]), _SearchMatch)
                self.assertIsNone(head_res.matches[0]._match_span)  # head matches within _LINE_SHOW need no span

                short_edge = await grep("合法中文_BOOM_1", edges / "short.txt")
                self.assertIs(type(short_edge.matches[0]), _GrepMatch)
                self.assertEqual(set(dict(short_edge.matches[0])), {"path", "lineNumber", "line"})

                crlf_res = await grep("CRLF_中文异常_BOOM_1", edges / "crlf.txt")
                self.assertIn("CRLF_中文异常_BOOM_1", str(crlf_res.matches[0]))
                self.assertNotIn("\r", str(crlf_res.matches[0]))
                self.assertEqual(set(dict(crlf_res.matches[0])), {"path", "lineNumber", "line"})

                cross_70_res = await grep(r"CROSS_HEAD_m+_CROSS_TAIL", edges / "cross.txt")
                cross_350_res = await grep(r"WIDE_START_w+", edges / "cross.txt")
                literal_eval = __import__("ast").literal_eval
                cross_70_view = literal_eval(str(cross_70_res.matches[0]))["line"]
                cross_350_view = literal_eval(str(cross_350_res.matches[0]))["line"]
                cross_70_body = cross_70_view.rsplit(" (", 1)[0].strip("…")
                cross_350_body = cross_350_view.rsplit(" (", 1)[0].strip("…")
                self.assertIn("CROSS_HEAD_", cross_70_body)
                self.assertIn("_CROSS_TAIL", cross_70_body)
                self.assertLessEqual(len(cross_70_body), _LINE_SHOW)
                self.assertIn("WIDE_START_", cross_350_body)
                self.assertLessEqual(len(cross_350_body), _LINE_SHOW)

                self.assertEqual(len(lit_res.matches), 1)
                for view in (str(lit_res), str(lit_res.matches[0]), str(lit_res.matches[:1])):
                    self.assertIn("中文异常_BOOM_[2]", view)

                # Full original .line, dict structure, JSON serialization, and paths stay intact.
                row_b = lit_res.matches[0]
                self.assertEqual(row_b.line, long_b)
                self.assertEqual(set(dict(row_b)), {"path", "lineNumber", "line"})
                self.assertEqual(dict(row_b), {"path": row_b.path, "lineNumber": 1, "line": long_b})
                self.assertEqual(json.loads(json.dumps(lit_res.matches[:1]))[0], row_b)
                self.assertEqual(str(lit_res).count(str(catalog)), 1)

                if rg_bin:  # rg emits {"bytes": ...} for raw non-UTF-8 lines
                    bin_res = await grep("合法中文_BOOM_1", nonutf8_file)
                    self.assertEqual(len(bin_res.matches), 1)
                    self.assertIs(type(bin_res.matches[0]), _SearchMatch)
                    self.assertEqual(set(dict(bin_res.matches[0])), {"path", "lineNumber", "line"})
                    self.assertIn("合法中文_BOOM_1", str(bin_res.matches[0]))

        # Saved new grep snapshots preserve _match_span and row identity; old _NestedResult rows fall back cleanly.
        manager = self.new_manager()
        await manager.run_code(
            f"g = await grep('中文异常_BOOM_1\"', {str(catalog)!r})\n"
            "row = g.matches[0]\n"
            "from python_repl.workbench.builtin_tools import _NestedResult\n"
            "old_row = _NestedResult({'path': row.path, 'lineNumber': 1, 'line': row.line})\n"
            "old_grep = dict.__new__(type(g))\n"
            "dict.update(old_grep, {**dict(g), 'matches': [dict(row)]})\n",
            cwd=self.workspace,
        )
        saved = await manager.kernel_state("snapshot")
        self.assertEqual(saved["status"], "ok", saved)
        await manager.shutdown_all()

        reopened = self.new_manager()
        check = await reopened.run_code(
            "(row is g.matches[0], '中文异常_BOOM_1' in str(row), '中文异常_BOOM_1' in str(g), "
            "'中文异常_BOOM_1' in str(g.matches[:1]), len(row.line) == len((await read(row.path)).lines[0].text), "
            "await repl.size(row), repl.preview(row)['unsupported'], "
            "'…' in str(old_grep), '…' in str(old_grep.matches[:1]), len(old_row.line))",
            cwd=self.workspace,
        )
        self.assertEqual(check["status"], "ok", check)
        self.assertEqual(
            check["result"],
            f"(True, True, True, True, True, '_SearchMatch, len=3', False, True, True, {len(long_a)})",
        )

    async def test_glob_respects_gitignore_and_skips_build_egg_info(self) -> None:
        tools = create_builtin_tools()
        proj = self.workspace / "proj"
        for rel in (
            ".gitignore",
            "src/app.py",
            ".private/secret.py",
            "ignored.py",
            "keep.py",
            "gen/out.py",
            "build/out.py",
            "demo.egg-info/PKG-INFO",
        ):
            p = proj / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(
                "*.py\n!src/app.py\n!secret.py\n!keep.py\ngen/\n" if rel == ".gitignore" else "x = 1\n",
                encoding="utf-8",
            )

        for rg_bin in dict.fromkeys([None, shutil.which("rg")]):
            with self.subTest(rg=bool(rg_bin)), patch("python_repl.workbench.builtin_tools.shutil.which", return_value=rg_bin):
                normal = await tools["glob"]("**/*.py", proj)
                self.assertEqual(
                    sorted(Path(p).relative_to(proj).as_posix() for p in normal.paths),
                    [".private/secret.py", "keep.py", "src/app.py"],
                )
                all_files = await tools["glob"]("**/*.py", proj, scope="all")
                all_rel = [Path(p).relative_to(proj).as_posix() for p in all_files.paths]
                self.assertIn("ignored.py", all_rel)
                self.assertIn("gen/out.py", all_rel)

                egg = await tools["glob"]("**/*", proj)
                self.assertFalse(any("egg-info" in p for p in egg.paths))

    async def test_read_large_file_fast_path_and_edit_diff(self) -> None:
        tools = create_builtin_tools()
        big = self.workspace / "large.log"
        # > 1 MiB file with CRLF and trailing line without newline
        line = "log-entry-0123456789abcdef0123456789abcdef\r\n"
        count = 30_000
        big.write_bytes((line * count).encode("utf-8") + b"tail-no-nl")

        page = await tools["read"](str(big), offset=2, limit=3)
        self.assertEqual(page.totalLines, count + 1)
        self.assertEqual([r.number for r in page.lines], [2, 3, 4])
        self.assertEqual(page.lines[0].text, "log-entry-0123456789abcdef0123456789abcdef")

        with self.assertRaises(ToolCallError) as ctx:
            await tools["read"](str(big), offset=count + 5)
        self.assertIn("out of range", str(ctx.exception))

        target = self.workspace / "sample.py"
        target.write_text("a = 1\nb = 2\nc = 3\n", encoding="utf-8")
        edited = await tools["edit"](
            str(target),
            edits=[{"old_string": "a = 1", "new_string": "a = 10"}, {"old_string": "c = 3", "new_string": "c = 30"}],
        )
        self.assertIn("-a = 1", edited.diff)
        self.assertIn("+a = 10", edited.diff)
        self.assertIn("-c = 3", edited.diff)
        self.assertIn("+c = 30", edited.diff)
        self.assertEqual(edited["diff"], edited.diff)

    async def test_bash_render_is_signal_first_and_provides_summary_and_errors(self) -> None:
        tools = create_builtin_tools(capture_dir=self.data / "captures")
        ok_script = (
            "import sys\n"
            "print('HEAD_START_MARKER')\n"
            "for i in range(110):\n"
            "    print(f'PASS test_case_{i:04d} ' + 'x' * 60)\n"
            "print('TAIL_SUMMARY_OK 110 passed')\n"
        )
        ok_res = await tools["bash"](
            f"{shlex.quote(sys.executable)} -c {shlex.quote(ok_script)}",
            workdir=self.workspace,
        )
        ok_view = str(ok_res)
        self.assertTrue(ok_res.ok)
        self.assertEqual(ok_res.summary(), "ok")
        self.assertEqual(ok_res.errors(), "")
        self.assertNotIn("test_case_0050", ok_view)
        self.assertIn("TAIL_SUMMARY_OK 110 passed", ok_view)
        self.assertIn("in .stdout.text", ok_view)
        self.assertLess(len(ok_view), 800)
        self.assertEqual(ok_res.tail(2), "PASS test_case_0109 " + ("x" * 60) + "\nTAIL_SUMMARY_OK 110 passed")

        fail_script = (
            "import sys\n"
            "print('HEAD_FAIL_RUN')\n"
            "for i in range(110):\n"
            "    print(f'PASS test_case_{i:04d} ' + 'x' * 60)\n"
            "print('FAILED test_final_case')\n"
            "print('AssertionError: expected 42')\n"
            "print('err tail line', file=sys.stderr)\n"
            "sys.exit(1)\n"
        )
        fail_res = await tools["bash"](
            f"{shlex.quote(sys.executable)} -c {shlex.quote(fail_script)}",
            workdir=self.workspace,
        )
        fail_view = str(fail_res)
        self.assertFalse(fail_res.ok)
        self.assertTrue(fail_res.summary().startswith("exit=1\n"))
        self.assertIn("FAILED test_final_case", fail_res.summary())
        self.assertIn("AssertionError: expected 42", fail_res.summary())
        self.assertNotIn("test_case_0050", fail_res.summary())
        self.assertNotIn("test_case_0050", fail_view)
        self.assertIn("[errors]", fail_view)
        self.assertIn("FAILED test_final_case", fail_view)
        self.assertIn("AssertionError: expected 42", fail_view)
        self.assertEqual(fail_res.tail(2, stream="stdout"), "FAILED test_final_case\nAssertionError: expected 42")
        self.assertEqual(fail_res.tail(1, stream="stderr"), "err tail line")
        self.assertEqual(
            fail_res.tail(1, stream="both"),
            "[stdout]\nAssertionError: expected 42\n[stderr]\nerr tail line",
        )
        with self.assertRaises(ValueError):
            fail_res.tail(5, stream="invalid")

        # unittest FAIL block extractor excludes passing lines above the separator
        unit_fail = await tools["bash"](
            f"{shlex.quote(sys.executable)} -c "
            "\"import sys; print('test_ok ... ok\\n'*40); "
            "print('======================================================================\\n"
            "FAIL: test_target (pkg.Mod)\\n----------------------------------------------------------------------\\n"
            "AssertionError: boom', file=sys.stderr); sys.exit(1)\"",
            workdir=self.workspace,
        )
        self.assertNotIn("test_ok ... ok", unit_fail.errors())
        self.assertIn("FAIL: test_target", unit_fail.errors())
        self.assertIn("AssertionError: boom", unit_fail.errors())

        # pytest short test summary extractor prioritizes exact summary when failures exceed max_chars
        pytest_script = (
            "import sys\n"
            "print('=== FAILURES ===')\n"
            "print(('verbose failure context line\\n' * 60))\n"
            "print('=== short test summary info ===')\n"
            "print('FAILED tests/test_mod.py::test_alpha - AssertionError: wrong value')\n"
            "sys.exit(1)\n"
        )
        pytest_fail = await tools["bash"](
            f"{shlex.quote(sys.executable)} -c {shlex.quote(pytest_script)}",
            workdir=self.workspace,
        )
        err_short = pytest_fail.errors(max_chars=300)
        self.assertIn("short test summary info", err_short)
        self.assertIn("FAILED tests/test_mod.py::test_alpha", err_short)
        self.assertNotIn("verbose failure context line", err_short)

        manager = self.new_manager()
        r = await manager.run_code(
            "res = await bash(\"python3 -c 'print(123)'\")\n(res.ok, res.summary(), res.tail(1))",
            cwd=self.workspace,
        )
        self.assertEqual(r["status"], "ok", r)
        self.assertEqual(r["result"], "(True, 'ok', '123')")
        restarted = await manager.kernel_state("restart", cwd=self.workspace)
        self.assertEqual(restarted["status"], "ok", restarted)
        after = await manager.run_code("(res.ok, res.summary(), res.tail(1))", cwd=self.workspace)
        self.assertEqual(after["status"], "ok", after)
        self.assertEqual(after["result"], "(True, 'ok', '123')")

    async def test_readline_and_grep_match_error_hints(self) -> None:
        (self.workspace / "sample.py").write_text("AlphaLine\n", encoding="utf-8")
        manager = self.new_manager()
        r_line = await manager.run_code("p = await read('sample.py'); p.lines[0].lower()", cwd=self.workspace)
        self.assertEqual(r_line["status"], "error", r_line)
        self.assertIn("item.text.lower(...)", r_line["error"]["evalue"])
        r_grep_text = await manager.run_code("g = await grep('AlphaLine', '.'); g.matches[0].text", cwd=self.workspace)
        self.assertEqual(r_grep_text["status"], "error", r_grep_text)
        self.assertIn("use .line for line text and .lineNumber", r_grep_text["error"]["evalue"])
        r_grep_num = await manager.run_code("g.matches[0].line_number", cwd=self.workspace)
        self.assertEqual(r_grep_num["status"], "error", r_grep_num)
        self.assertIn("use .lineNumber", r_grep_num["error"]["evalue"])

    async def test_bash_blocks_raw_ssh_and_scp_with_opt_outs(self) -> None:
        tools = create_builtin_tools(capture_dir=self.data / "captures")
        policy = self.data / "redirect-policy.json"
        policy.parent.mkdir(parents=True, exist_ok=True)
        policy.write_text(
            json.dumps({
                "cli_to_skill_redirects": [{
                    "commands": ["ssh", "scp"],
                    "skill_name": "remote-tool",
                    "mode": "ssh_remote",
                    "default_replacement": "await skills.remote_tool.run(..., host=...)",
                    "bypass_comment": "raw-ssh",
                    "bypass_env": "PYTHON_REPL_ALLOW_RAW_SSH",
                }]
            }),
            encoding="utf-8",
        )
        env = {"PYTHON_REPL_GUARD_POLICY": str(policy)}
        for cmd in (
            'ssh alpha "echo hi"',
            'scp a.txt alpha:/tmp/a.txt',
            'FOO=1 timeout 5 ssh alpha "ls"',
            'ssh -T alpha "ls"',
        ):
            with self.subTest(cmd=cmd):
                with self.assertRaises(ToolCallError) as ctx:
                    await tools["bash"](cmd, workdir=self.workspace, env=env)
                self.assertIn("skills.remote_tool", str(ctx.exception))

        for cmd, kwargs in (
            ("ssh -V", {"env": env}),
            ("ssh -G alpha", {"env": env}),
            ("echo 'ssh alpha'", {"env": env}),
            ("echo ok # raw-ssh", {"env": env}),
            ("echo ok", {"env": {**env, "PYTHON_REPL_ALLOW_RAW_SSH": "1"}}),
        ):
            with self.subTest(cmd=cmd, kwargs=kwargs):
                res = await tools["bash"](cmd, workdir=self.workspace, **kwargs)
                self.assertTrue(res.ok or cmd.startswith("ssh"), res.errors())

    async def test_bash_blocks_destructive_and_unsafe_git(self) -> None:
        tools = create_builtin_tools(capture_dir=self.data / "captures")
        core_dir = self.workspace / "packages" / "core-pkg"
        core_dir.mkdir(parents=True)
        policy = self.data / "guard-policy.json"
        policy.parent.mkdir(parents=True, exist_ok=True)
        policy.write_text(
            json.dumps(
                {
                    "protected_paths": [str(core_dir)],
                    "protected_packages": ["alpha-pkg"],
                    "scoped_commit_repos": [str(self.workspace)],
                }
            ),
            encoding="utf-8",
        )
        env = {"PYTHON_REPL_GUARD_POLICY": str(policy)}
        for cmd in (
            f"rm -rf {core_dir}",
            "brew uninstall alpha-pkg",
            "git commit -m 'bare'",
            "git add -A",
        ):
            with self.subTest(cmd=cmd):
                with self.assertRaises(ToolCallError) as ctx:
                    await tools["bash"](cmd, workdir=self.workspace, env=env)
                self.assertIn("python-repl guard", str(ctx.exception))

        res = await tools["bash"]("echo safe # allow-destructive", workdir=self.workspace, env=env)
        self.assertTrue(res.ok, res.errors())

    async def test_grep_skips_noise_files_by_default(self) -> None:
        tools = create_builtin_tools(capture_dir=self.data / "captures")
        (self.workspace / "app.py").write_text("needle_token = 1\n", encoding="utf-8")
        (self.workspace / "package-lock.json").write_text('{"needle_token": true}\n', encoding="utf-8")
        (self.workspace / "bundle.min.js").write_text("var needle_token=1;\n", encoding="utf-8")
        (self.workspace / "app.js.map").write_text('{"sources":["needle_token"]}\n', encoding="utf-8")

        res = await tools["grep"]("needle_token", path=self.workspace)
        self.assertEqual([Path(m["path"]).name for m in res["matches"]], ["app.py"])

        inc = await tools["grep"]("needle_token", path=self.workspace, include="package-lock.json")
        self.assertEqual([Path(m["path"]).name for m in inc["matches"]], ["package-lock.json"])

        single = await tools["grep"]("needle_token", path=self.workspace / "bundle.min.js")
        self.assertEqual([Path(m["path"]).name for m in single["matches"]], ["bundle.min.js"])

        all_scope = await tools["grep"]("needle_token", path=self.workspace, scope="all")
        self.assertEqual(
            sorted(Path(m["path"]).name for m in all_scope["matches"]),
            ["app.js.map", "app.py", "bundle.min.js", "package-lock.json"],
        )

        with patch("python_repl.workbench.builtin_tools.shutil.which", return_value=None):
            py_res = await tools["grep"]("needle_token", path=self.workspace)
            self.assertEqual([Path(m["path"]).name for m in py_res["matches"]], ["app.py"])

    async def test_unsupported_argument_lists_supported_parameters_and_accepts_aliases(self) -> None:
        tools = create_builtin_tools(capture_dir=self.data / "captures")
        with self.assertRaises(ToolCallError) as bash_ctx:
            await tools["bash"]("echo ok", bogus="hi", workdir=self.workspace)
        self.assertIn("Supported: command, description,", str(bash_ctx.exception))
        self.assertIn("stdin", str(bash_ctx.exception))
        with self.assertRaises(ToolCallError) as edit_ctx:
            await tools["edit"]("a.txt", before="a", after="b")
        self.assertIn("Supported: file_path, old_string, new_string, edits, force, replace_all", str(edit_ctx.exception))
        with self.assertRaises(ToolCallError) as read_ctx:
            await tools["read"]("a.txt", start=1)
        self.assertNotIn("allow_cli_doc", str(read_ctx.exception))

        bash_alias = await tools["bash"]("cat", input="via-input-alias", workdir=self.workspace)
        self.assertEqual(bash_alias["stdout"]["text"], "via-input-alias")
        alias_target = self.workspace / "alias.txt"
        alias_target.write_text("alpha beta\n", encoding="utf-8")
        edit_alias = await tools["edit"](str(alias_target), old="alpha", new="ALPHA")
        self.assertEqual(edit_alias["applied"], 1)
        self.assertEqual(alias_target.read_text(encoding="utf-8"), "ALPHA beta\n")

    async def test_edit_mismatch_diagnostics_and_search_render_budget(self) -> None:
        tools = create_builtin_tools(capture_dir=self.data / "captures")
        target = self.workspace / "diag.py"
        target.write_text(
            "def alpha():\n"
            "    x = 1\n"
            "    y = 2\n"
            "    return x + y\n\n"
            "def beta():\n"
            "    return 'dup'\n\n"
            "def gamma():\n"
            "    return 'dup'\n",
            encoding="utf-8",
        )

        # 1) Whitespace/indentation mismatch points to exact line window & read() hint.
        with self.assertRaises(ToolCallError) as ws_ctx:
            await tools["edit"](str(target), "def alpha():\n  x = 1\n  y = 2", "def alpha():\n    x = 10\n    y = 20")
        ws_msg = str(ws_ctx.exception)
        self.assertIn("whitespace/indentation mismatch at lines 1-3", ws_msg)
        self.assertIn("first diff at L2", ws_msg)
        self.assertIn("await read(", ws_msg)

        # 2) Near-miss suggests closest line window and similarity.
        with self.assertRaises(ToolCallError) as near_ctx:
            await tools["edit"](str(target), "def alpha():\n    x = 1\n    y = 999\n    return x + y", "def alpha():\n    return 0")
        near_msg = str(near_ctx.exception)
        self.assertIn("closest match at lines 1-4", near_msg)
        self.assertIn("first diff at L3", near_msg)
        self.assertIn("await read(", near_msg)

        # 3) Already-applied new_string is detected.
        with self.assertRaises(ToolCallError) as applied_ctx:
            await tools["edit"](str(target), "def alpha():\n    return 0", "def alpha():\n    x = 1")
        self.assertIn("new_string already appears at lines 1-2", str(applied_ctx.exception))

        # 4) Ambiguous multi-match reports line numbers.
        with self.assertRaises(ToolCallError) as dup_ctx:
            await tools["edit"](str(target), "return 'dup'", "return 'unique'")
        dup_msg = str(dup_ctx.exception)
        self.assertIn("matches 2 places", dup_msg)
        self.assertIn("lines 7, 10", dup_msg)
        self.assertIn("replace_all=True", dup_msg)

        # 5) _GrepResult._render() respects _SEARCH_RENDER_CHAR_BUDGET.
        big_grep = self.workspace / "big_grep.txt"
        long_suffix = "Z" * 200
        big_grep.write_text("\n".join(f"hit_{i:03d} {long_suffix}" for i in range(120)) + "\n", encoding="utf-8")
        res = await tools["grep"]("hit_", big_grep)
        rendered = repr(res)
        self.assertIn("display budget reached", rendered)
        self.assertLessEqual(len(rendered), 12500)
        pos_edit_target = self.workspace / "pos_edit.txt"
        pos_edit_target.write_text("alpha\nbeta\n", encoding="utf-8")
        pos_res = await tools["edit"](str(pos_edit_target), [{"old_string": "alpha", "new_string": "ALPHA"}])
        self.assertEqual(pos_res["applied"], 1)
        self.assertEqual(pos_edit_target.read_text(encoding="utf-8"), "ALPHA\nbeta\n")

    async def test_edit_batch_mismatch_multi_diff_virtual_vs_disk_and_seq_dep(self) -> None:
        from python_repl.workbench.builtin_edit import edit_many_impl

        tools = create_builtin_tools(capture_dir=self.data / "captures")
        ok_file = self.workspace / "untouched.txt"
        ok_orig = "alpha = 1\nbeta = 2\n"
        ok_file.write_text(ok_orig, encoding="utf-8")

        multi_file = self.workspace / "layout.css"
        multi_orig = (
            ".hdr {\n\tdisplay: flex;\n}\n"
            ".card {\n\tpadding: 8px;\n\tcolor: var(--fg);\n\tgap: 4px;\n}\n"
            ".panel {\n\tfont-size: 14px;\n\tfont-weight: 600;\n\tline-height: 1.4;\n"
            "\tborder: 1px solid #ccc;\n\tbackground: #fff;\n\topacity: 1;\n\tmargin: 0;\n}\n"
        )
        multi_file.write_text(multi_orig, encoding="utf-8")

        # 1) Multi-file edit_many preflight surfaces multiple failing hunks, multi-line diffs,
        # and virtual-vs-disk line distinction with zero partial writes.
        with self.assertRaises(ToolCallError) as em_ctx:
            await edit_many_impl({
                str(ok_file): [{"old_string": "alpha = 1", "new_string": "alpha = 10"}],
                str(multi_file): [
                    {
                        "old_string": ".hdr {\n\tdisplay: flex;\n}",
                        "new_string": ".hdr {\n\tdisplay: grid;\n\tgap: 8px;\n\tpadding: 4px;\n}",
                    },
                    {
                        "old_string": ".card {\n\tpadding: 8px;\n\twhite-space: nowrap;\n\tgap: 4px;\n}",
                        "new_string": ".card {\n\tpadding: 12px;\n}",
                    },
                    {
                        "old_string": (
                            ".panel {\n\tfont-size: 14px;\n\tfont-weight: 650;\n\tline-height: 1.5;\n"
                            "\tborder: 2px solid #ccc;\n\tbackground: #000;\n\topacity: 1;\n\tmargin: 0;\n}"
                        ),
                        "new_string": ".panel {\n\tmargin: 4px;\n}",
                    },
                ],
            })
        em_msg = str(em_ctx.exception)
        self.assertIn("batch rejected (no files were modified)", em_msg)
        self.assertIn("2 of 3 changes failed", em_msg)
        self.assertIn("change 2 of 3", em_msg)
        self.assertIn("change 3 of 3", em_msg)
        self.assertIn("after virtual change(s) 1; disk is unchanged; disk lines 4-8", em_msg)
        self.assertIn("first diff at virtual L8", em_msg)
        self.assertIn("Re-read disk with: await read(", em_msg)
        self.assertIn("offset=1,", em_msg)
        self.assertIn("+1 more diffs (4 total)", em_msg)
        self.assertIn("earlier change(s) 2 failed and were not applied", em_msg)
        self.assertIn("re-read failed slice(s), rebuild failed hunk(s), and retry", em_msg)
        self.assertEqual(ok_file.read_text(encoding="utf-8"), ok_orig)
        self.assertEqual(multi_file.read_text(encoding="utf-8"), multi_orig)

        # 2) Same-file sequential dependency: hunk 2 depends on failed hunk 1's new_string.
        seq_file = self.workspace / "seq.py"
        seq_orig = "a = 1\nb = 2\n"
        seq_file.write_text(seq_orig, encoding="utf-8")
        with self.assertRaises(ToolCallError) as seq_ctx:
            await tools["edit"](
                str(seq_file),
                [
                    {"old_string": "a = 99", "new_string": "a = 10\nmarker = True"},
                    {"old_string": "marker = True", "new_string": "marker = False"},
                ],
            )
        seq_msg = str(seq_ctx.exception)
        self.assertIn("change 1 of 2", seq_msg)
        self.assertIn("depends on failed change(s) 1, whose new_string introduces it", seq_msg)
        self.assertEqual(seq_file.read_text(encoding="utf-8"), seq_orig)

        # 3) Virtual overlap: hunk 2 still matches disk after virtual hunk 1 altered it.
        ov_file = self.workspace / "overlap.py"
        ov_orig = "x = 1\ny = 2\n"
        ov_file.write_text(ov_orig, encoding="utf-8")
        with self.assertRaises(ToolCallError) as ov_ctx:
            await tools["edit"](
                str(ov_file),
                [
                    {"old_string": "x = 1\n", "new_string": "x = 10\n"},
                    {"old_string": "x = 1\n", "new_string": "x = 20\n"},
                ],
            )
        ov_msg = str(ov_ctx.exception)
        self.assertIn("after virtual change(s) 1; disk is unchanged", ov_msg)
        self.assertIn("matches disk at lines 1-2", ov_msg)
        self.assertEqual(ov_file.read_text(encoding="utf-8"), ov_orig)

        # 4) Normal path succeeds cleanly after rebuilding the failed hunks.
        applied = await edit_many_impl({
            str(ok_file): [{"old_string": "alpha = 1", "new_string": "alpha = 10"}],
            str(multi_file): [
                {
                    "old_string": ".hdr {\n\tdisplay: flex;\n}",
                    "new_string": ".hdr {\n\tdisplay: grid;\n\tgap: 8px;\n\tpadding: 4px;\n}",
                },
                {
                    "old_string": ".card {\n\tpadding: 8px;\n\tcolor: var(--fg);\n\tgap: 4px;\n}",
                    "new_string": ".card {\n\tpadding: 12px;\n}",
                },
                {
                    "old_string": "\tfont-weight: 600;\n\tline-height: 1.4;\n\tborder: 1px solid #ccc;",
                    "new_string": "\tfont-weight: 700;\n\tline-height: 1.4;\n\tborder: 2px solid #ccc;",
                },
            ],
        })
        self.assertEqual(applied["totalFiles"], 2)
        self.assertEqual(applied["applied"], 4)
        self.assertIn("alpha = 10", ok_file.read_text(encoding="utf-8"))
        self.assertIn("font-weight: 700;", multi_file.read_text(encoding="utf-8"))

        # 5) Virtual-only near match (disk_match is None) must point to earlier change(s)
        # instead of fabricating a disk read offset beyond EOF.
        seed_file = self.workspace / "seed.py"
        seed_orig = "seed\n"
        seed_file.write_text(seed_orig, encoding="utf-8")
        expanded = "".join(f"x_{idx} = {idx}\n" for idx in range(30)) + "unique_marker_123 = 4\n"
        with self.assertRaises(ToolCallError) as v_only_ctx:
            await tools["edit"](
                str(seed_file),
                [
                    {"old_string": "seed\n", "new_string": expanded},
                    {"old_string": "unique_marker_123 = 5", "new_string": "unique_marker_123 = 6"},
                ],
            )
        v_only_msg = str(v_only_ctx.exception)
        self.assertIn("virtual lines 31-31", v_only_msg)
        self.assertIn("no matching lines on disk, 1 line(s) on disk", v_only_msg)
        self.assertIn("Check earlier change(s) 1 new_string", v_only_msg)
        self.assertNotIn("await read(", v_only_msg)
        self.assertNotIn("offset=28", v_only_msg)
        self.assertEqual(seed_file.read_text(encoding="utf-8"), seed_orig)

        # 6) Failures beyond _MAX_HUNK_FAILURES skip extra fuzzy diagnostics while keeping
        # exact failure count, ordering, and zero partial writes.
        from python_repl.workbench import builtin_edit as builtin_edit_mod

        cap_file = self.workspace / "many_fails.py"
        cap_orig = "\n".join(f"line_{idx} = {idx}" for idx in range(1, 10)) + "\n"
        cap_file.write_text(cap_orig, encoding="utf-8")
        many_edits = [
            {"old_string": "line_1 = 1", "new_string": "line_1 = 100"},
            {"old_string": "line_2 = 999", "new_string": "line_2 = 200"},
            {"old_string": "line_3 = 999", "new_string": "line_3 = 300"},
            {"old_string": "line_4 = 999", "new_string": "line_4 = 400"},
            {"old_string": "line_5 = 999", "new_string": "line_5 = 500"},
            {"old_string": "line_6 = 999", "new_string": "line_6 = 600"},
            {"old_string": "line_7 = 999", "new_string": "line_7 = 700"},
            {"old_string": "line_8 = 999", "new_string": "line_8 = 800"},
        ]
        with patch.object(
            builtin_edit_mod,
            "_diagnose_edit_mismatch",
            wraps=builtin_edit_mod._diagnose_edit_mismatch,
        ) as diag_spy:
            with self.assertRaises(ToolCallError) as cap_ctx:
                await tools["edit"](str(cap_file), many_edits)
        cap_msg = str(cap_ctx.exception)
        self.assertEqual(diag_spy.call_count, builtin_edit_mod._MAX_HUNK_FAILURES)
        self.assertIn("7 of 8 changes failed", cap_msg)
        self.assertIn("change 2 of 8", cap_msg)
        self.assertIn("change 5 of 8", cap_msg)
        self.assertNotIn("change 6 of 8", cap_msg)
        self.assertIn("... (+3 more failed change(s))", cap_msg)
        self.assertEqual(cap_file.read_text(encoding="utf-8"), cap_orig)

    async def test_write_overwrites_non_utf8_and_caps_large_before_snapshot(self) -> None:
        tools = create_builtin_tools()
        bad_bytes = self.workspace / "corrupt.bin"
        bad_bytes.write_bytes(b"\xff\xfe\x00not-utf8")
        res_bad = await tools["write"](str(bad_bytes), "clean utf8\n")
        self.assertEqual(res_bad["operation"], "update")
        self.assertIsNone(res_bad["before"])
        self.assertTrue(res_bad.get("beforeOmitted"))
        self.assertEqual(bad_bytes.read_text(encoding="utf-8"), "clean utf8\n")

        big_file = self.workspace / "big.txt"
        big_file.write_text("x" * 2048, encoding="utf-8")
        with patch.object(builtin_tools, "_EDIT_MAX_BYTES", 256):
            res_big = await tools["write"](str(big_file), "tiny\n")
        self.assertEqual(res_big["operation"], "update")
        self.assertIsNone(res_big["before"])
        self.assertTrue(res_big.get("beforeOmitted"))
        self.assertEqual(big_file.read_text(encoding="utf-8"), "tiny\n")

    async def test_bash_render_avoids_sibling_token_bomb_and_keeps_errors_on_truncated_failure(self) -> None:
        huge_stderr = "\n".join(f"warn line {i:04d} " + ("w" * 40) for i in range(60)) + "\n"
        ok_res = builtin_tools._BashResult(
            kind="foreground",
            exitCode=0,
            signal=None,
            timedOut=False,
            timeoutMs=None,
            stdout=builtin_tools._NestedResult(text="out " * 100, truncated=True, keptBytes=400, totalBytes=5000),
            stderr=builtin_tools._NestedResult(text=huge_stderr, truncated=False, keptBytes=len(huge_stderr), totalBytes=len(huge_stderr)),
        )
        ok_rendered = repr(ok_res)
        self.assertLess(len(ok_rendered), 2000)
        self.assertIn("inspect in Python only if needed", ok_rendered)

        fail_res = builtin_tools._BashResult(
            kind="foreground",
            exitCode=1,
            signal=None,
            timedOut=False,
            timeoutMs=None,
            stdout=builtin_tools._NestedResult(
                text=("banner\n" * 40) + "Traceback (most recent call last):\n  File 'a.py', line 1\nValueError: boom\n",
                truncated=True,
                keptBytes=400,
                totalBytes=5000,
            ),
            stderr=builtin_tools._NestedResult(text="", truncated=False, keptBytes=0, totalBytes=0),
        )
        fail_rendered = repr(fail_res)
        self.assertIn("[errors]", fail_rendered)
        self.assertIn("ValueError: boom", fail_rendered)

    async def test_mutate_file_lock_timeout_and_grep_include_non_normalized_root(self) -> None:
        import fcntl

        locked = self.workspace / "locked.txt"
        locked.write_text("hello\n", encoding="utf-8")
        tools = create_builtin_tools()
        with locked.open("r+b") as holder:
            fcntl.flock(holder.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                with patch.object(builtin_tools, "_LOCK_TIMEOUT_SECONDS", 0.08):
                    with self.assertRaises(ToolCallError) as ctx:
                        await tools["edit"](str(locked), "hello", "world")
                self.assertIn("Timed out waiting for file lock", str(ctx.exception))
            finally:
                fcntl.flock(holder.fileno(), fcntl.LOCK_UN)

        sub = self.workspace / "sub"
        sub.mkdir()
        (sub / "hit.py").write_text("target_symbol = 42\n", encoding="utf-8")
        non_norm = f"{sub}/../sub"
        res = await tools["grep"]("target_symbol", non_norm, include="*.py")
        self.assertEqual(res["total"], 1)
        self.assertEqual(repr(tools["read"]), "<repl tool 'read'>")

    async def test_bash_appends_missing_user_tool_dirs_without_clobbering_explicit_path(self) -> None:
        fake_home = self.workspace / "fake_home"
        local_bin = fake_home / ".local" / "bin"
        mise_shims = fake_home / ".local" / "share" / "mise" / "shims"
        local_bin.mkdir(parents=True)
        mise_shims.mkdir(parents=True)
        (mise_shims / "fake-mise-cli").write_text("#!/bin/sh\necho mise-ok\n", encoding="utf-8")
        (mise_shims / "fake-mise-cli").chmod(0o755)
        (local_bin / "fake-local-cli").write_text("#!/bin/sh\necho local-ok\n", encoding="utf-8")
        (local_bin / "fake-local-cli").chmod(0o755)

        tools = create_builtin_tools()
        with patch.dict(os.environ, {"HOME": str(fake_home), "PATH": "/usr/bin:/bin"}, clear=False):
            os.environ.pop("MISE_DATA_DIR", None)
            os.environ.pop("XDG_DATA_HOME", None)
            os.environ.pop("XDG_BIN_HOME", None)
            ok = await tools["bash"]({"command": "fake-mise-cli && fake-local-cli"})
            self.assertEqual(ok["exitCode"], 0)
            self.assertEqual(ok["stdout"]["text"].strip().splitlines(), ["mise-ok", "local-ok"])
            explicit = await tools["bash"]({
                "command": "command -v fake-mise-cli || echo missing",
                "env": {"PATH": "/usr/bin:/bin"},
            })
            self.assertEqual(explicit["stdout"]["text"].strip(), "missing")



