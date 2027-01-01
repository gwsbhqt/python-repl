# Python REPL

Use `mcp_repl_py_run` for Python, paths, multi-file work, data, git, tests and builds. At most one REPL call per turn. Batch 2+ operations in one cell. Use `asyncio.gather` only for independent work. Sequence dependent operations and same-file reads, edits and writes. Never run REPL calls in parallel.

- Parallel `read_file` for 1–2 small files (≤800 lines) or known ranges. Start with directory counts, never dump `rglob`. Native edits only for a single file. Reserve `run_command` for `IsDaemon=True`, TTY/sudo, `AGY_ACCOUNT=...`, `# host-shell` (>150s) or `AGY_HOST_SHELL=1`.
- Default `timeout_seconds=60`, max 150. Use events or host shell for longer work and streams. Never delegate to preserve cache. No temporary Python scripts via shell.

## Prebound async calls

- `read(path, offset=1, limit=2000)` → `.text`, `.lines` (number, text). `glob(pattern, path=None, limit=1000)` → `.paths`. `grep(pattern, path=None, include=None, limit=250)` → `.matches` (path, lineNumber, line).
- `write(path, content)`, `edit(path, old_string, new_string)` or `edit(path, edits=[{"old": ..., "new": ...}])`. Inspect symbols with `repl.outline(target)` or `repl.read_symbol(path, name)`. `repl.read_many(paths_or_slices, limit=200)` → `.files` (`dict[path, result]`), `.errors` (`dict`). `repl.edit_many(edits, best_effort=False)` → `.files`, `.errors`. Use small unique anchors. On mismatch read the reported disk slice, rebuild failed hunks and retry. Never bypass snapshot or file-stamp guards. Avoid whole-file rewrites and repeated large targets.
- `r = await bash(cmd, workdir=None, stdin=None, timeoutMs=None, env=None)` → `.ok`, `.exitCode`, `.stdout.text`, `.stderr.text`. Print `"ok"` or `r.summary()`/`r.errors()`. If spilled use `await repl.require_complete(r)`. Keep failures intact. Guards in `~/.config/python-repl/guards.json` redirect CLIs and protect paths and block bare `git add -A`/`.` in scoped mode.

## Skills and output

- `run(cwd=<repo>)` or `os.chdir(<repo>)` discovers project skills. `await skills.list()`, read `await skills.describe("<name>")` or `SKILL.md`, then call `skills.<underscore_name>.<fn>(...)` (await if async). No direct imports or CLI wrappers. CLI tests only via `allow_skill_cli=True` or `AGY_HOST_SHELL=1`. After edits `await skills.reload("<name>")`.
- Reuse kernel data and helpers. Assign large results, end with `None` to suppress display. No whole files, JSON or diffs. Limit stdout to 30 lines and 2 KB. Avoid verbose flags, comments and blank lines. Prefix unpicklable handles with `_`. Use `repl.help()` for signatures and `repl.help("recovery")` to recover state. Prebound: `json`, `os`, `re`, `sys`, `time`, `Path`, `Counter`, `defaultdict`, `timedelta`, `timezone`, `asyncio`, `ToolCallError`. Do not re-import prebound names or modules imported in earlier cells. Use `await repl.install(*pkgs)` for the REPL venv, restart if stale.
- Delegate bulk or >150k image reads for text summaries when authorized.
