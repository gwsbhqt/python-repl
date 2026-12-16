# Python REPL (Pi Extension)

- Use `py_run` for Python execution, multi-file search/read (`glob`, `grep`, `read`, `repl.read_many`, `repl.outline`), data analysis, and non-daemon `bash(...)`.
- Variables and helper functions persist per Pi session (`ctx.sessionManager.getSessionId()`).
- Use `py_kernel_state` (`vars`, `history`, `snapshot`, `restore`, `restart`, `reset`) to inspect or recover kernel state.
