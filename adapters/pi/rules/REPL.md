# Python REPL (Pi Extension)

- Use `py_run` for Python execution, multi-file search/read (`glob`, `grep`, `read`, `repl.read_many` returning `.files` dict, `repl.outline`), data analysis, and non-daemon `bash(...)`.
- Variables and helper functions persist per Pi session (`ctx.sessionManager.getSessionId()`). Prebound: `json`, `os`, `re`, `sys`, `time`, `Path`, `Counter`, `defaultdict`, `timedelta`, `timezone`, `asyncio`, `ToolCallError`. Do not re-import prebound names or modules imported in earlier cells.
- Use `py_kernel_state` (`vars`, `history`, `snapshot`, `restore`, `restart`, `reset`) to inspect or recover kernel state.
