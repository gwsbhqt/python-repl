# Python REPL

Route Python, paths, multi-file ops, data, git, tests, builds to `mcp_repl_py_run`. Use parallel `read_file` for 1–2 small files (`<=800`L) or known ranges; batch `>=2` ops in 1 cell (never parallel `mcp_repl_py_run`; turn 1: dir counts only, never dump `rglob`). Stay in REPL (`read`/`edit`/`write`/`repl.edit_many`/`Path.write_text`); native file tools only for standalone single-file edits; `run_command` only for `IsDaemon=True`, TTY/sudo, `AGY_ACCOUNT=...`, `# host-shell` (>150s), or `AGY_HOST_SHELL=1`.

## Prebound

- **Async**: `read(path, offset=1, limit=2000)` (`.lines[{number, text}]`, `.text`), `write(path, content)`, `edit(path, old_string, new_string)` (aliases `old`/`new`; `edits=[{"old_string","new_string"}]` or `{"old","new"}`, `.diff`), `bash(cmd, description=None, *, workdir=None, stdin=None, timeoutMs=None, env=None)` (`input=` alias for `stdin`; `.ok`, `.summary()`, `.errors()`, `.tail()`, `.exitCode`, `.stdout.text`, `.stderr.text`), `glob(pattern, path=None, *, scope="normal", limit=1000)` (`.paths`, `.iter_paths()`), `grep(pattern, path=None, *, include=None, scope="normal", limit=250)` (`.matches[{path, lineNumber, line}]`, `.paths`), `ToolCallError`, `asyncio`.
- **Stdlib**: `Path`, `json`, `os`, `re`, `sys`, `time`, `Counter`, `defaultdict`, `timedelta`, `timezone`.
- **Helpers**: `await repl.outline(target)`, `await repl.read_symbol(path, name)`, `await repl.read_many(paths_or_slices, limit=200)` (`.files`, `.errors`), `await repl.edit_many(edits, best_effort=False)` (`.files`, `.errors`, `.diff`), `repl.profile(v)`, `repl.vars(q='')`, `repl.helpers(q='')`, `repl.preview(v)`, `repl.size(v, details=False)`, `repl.prune(*names, keep=None, prefix=None)`, `await repl.restore_binding(name)`, `await repl.install(*pkgs)` (persists in REPL venv; restart if `stale`), `repl.help(topic='')`.

## Skills & Output

- Python skills (`await skills.list()`): `run(cwd=<repo>)` (or `os.chdir(<repo>)` before `skills.list()`/`ensure()`) dynamically loads project `.agents/skills`. Read `await skills.describe("<name>")` or `SKILL.md`, call `await skills.<underscore_name>.<fn>(...)`—never `import skills.<name>` or CLI (`allow_skill_cli=True`/`AGY_HOST_SHELL=1` for CLI tests). After edits, call `await skills.reload("<name>")`.
- Keep data/helpers in kernel vars (`Rule of Two`: extract helper on repeat); never re-read unchanged files, end a cell with an unsliced `read`/`read_many`/`grep`/large dict expression (same-line `x = ...; None`), rewrite whole files from large strings, or run temp `.py` via `bash("python3 ...")`.
- Assign `r = await bash(...)` silently; stdout `<=30` lines/`<=2` KB (never print whole files/JSON/diffs). Omit `-v`, `timeout_seconds=150` (`# host-shell` if >150s), print `"ok"` or `r.summary()`/`r.errors()`, and `await repl.require_complete(r)` if spilled.
- **Cache & image hygiene**: Keep tool phases `<60s` in long sessions to preserve prompt cache TTL (delegate `>60s` builds/tests or bulk/`>150k` image reads to subagents returning text).
- Omit `#` comments and blank lines; prefix unpicklable handles with `_`; see `repl.help("recovery"|"skills"|"install")`.

## Guards

- Policy guards (`~/.config/python-repl/guards.json`) can redirect CLIs and block destructive paths or bare `git add -A`/`.` (`PYTHON_REPL_SCOPED_COMMIT_ONLY=1`).
