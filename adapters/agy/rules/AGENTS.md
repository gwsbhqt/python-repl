# Python REPL

Route Python, paths, multi-file ops, data, git, tests, builds to `mcp_repl_py_run` (**one call/turn**; batch `>=2` ops in 1 cell—`asyncio.gather` only for independent ops, sequential for dependent/same-file read-edit-write, never parallel `mcp_repl_py_run`). Parallel `read_file` for 1–2 small files (`<=800`L) or known ranges; turn 1: dir counts only, never dump `rglob`. Stay in REPL (`read`/`edit`/`write`/`repl.edit_many`/`Path.write_text`); native file tools only for single-file edits; `run_command` only for `IsDaemon=True`, TTY/sudo, `AGY_ACCOUNT=...`, `# host-shell` (>150s), or `AGY_HOST_SHELL=1`.

## Prebound

- **Async**: `read(path, offset=1, limit=2000)` (`.lines[{number, text}]`, `.text`), `write(path, content)`, `edit(path, old_string, new_string)` (aliases `old`/`new`; `edits=[{"old_string","new_string"}]` or `{"old","new"}`, `.diff`), `bash(cmd, description=None, *, workdir=None, stdin=None, timeoutMs=None, env=None)` (`input=` alias; `.ok`, `.summary()`, `.errors()`, `.tail()`, `.exitCode`, `.stdout.text`, `.stderr.text`), `glob(pattern, path=None, *, scope="normal", limit=1000)` (`.paths`, `.iter_paths()`), `grep(pattern, path=None, *, include=None, scope="normal", limit=250)` (`.matches[{path, lineNumber, line}]`, `.paths`), `ToolCallError`, `asyncio`.
- **Stdlib**: `Path`, `json`, `os`, `re`, `sys`, `time`, `Counter`, `defaultdict`, `timedelta`, `timezone`.
- **Helpers**: `await repl.outline(target)`, `await repl.read_symbol(path, name)`, `await repl.read_many(paths_or_slices, limit=200)` (`.files`, `.errors`), `await repl.edit_many(edits, best_effort=False)` (`.files`, `.errors`, `.diff`), `repl.profile(v)`, `repl.vars(q='')`, `repl.helpers(q='')`, `repl.preview(v)`, `repl.size(v, details=False)`, `repl.prune(*names, keep=None, prefix=None)`, `await repl.restore_binding(name)`, `await repl.install(*pkgs)` (persists in REPL venv; restart if `stale`), `repl.help(topic='')`.

## Skills & Output

- Python skills (`await skills.list()`): `run(cwd=<repo>)` or `os.chdir(<repo>)` loads project `.agents/skills`. Read `await skills.describe("<name>")` or `SKILL.md`, call `await skills.<underscore_name>.<fn>(...)`—never `import skills.<name>` or CLI (`allow_skill_cli=True`/`AGY_HOST_SHELL=1` for CLI tests). After edits, `await skills.reload("<name>")`.
- Keep data/helpers in kernel vars (`Rule of Two`); never re-read unchanged files, end a cell with unsliced `read`/`read_many`/`grep`/large dicts (same-line `x = ...; None`), rewrite whole files, repeat large `old_string` blocks, or run temp `.py` via `bash("python3 ...")`. Use small unique anchors; on mismatch, re-read reported disk slice, rebuild failed hunks, and retry.
- Assign `r = await bash(...)` silently; stdout `<=30` lines/`<=2` KB (no whole files/JSON/diffs). Default timeout `60s`; pass `timeout_seconds` up to `150` (omit `-v`); `>150s` or streams use `# host-shell` or event-driven monitors (never force-delegate tests for cache TTL). Never swallow failures or bypass snapshot/file-stamp guards: print `"ok"` or `r.summary()`/`r.errors()` (`await repl.require_complete(r)` if spilled).
- Delegate bulk/`>150k` image reads to subagents returning text. Omit `#` comments and blank lines; prefix unpicklable handles with `_`; see `repl.help("recovery"|"skills"|"install")`.

## Guards

- Policy guards (`~/.config/python-repl/guards.json`) redirect CLIs and block destructive paths or bare `git add -A`/`.` (`PYTHON_REPL_SCOPED_COMMIT_ONLY=1`).
