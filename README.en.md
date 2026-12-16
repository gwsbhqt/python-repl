# python-repl

[中文](README.md)

Persistent Python REPL workbench and MCP server for AI coding agents (Antigravity, Pi Coding Agent, Claude Code, and standard MCP hosts).

> Extracted and refactored from `oh-my-harness` (now archived) into a clean, host-agnostic workspace with thin per-agent adapters.

## Architecture

- **`packages/core` (`python-repl-core`)**: Host-agnostic kernel client, atomic snapshots, storage GC, output budget, bounded previews, and Python skill runtime (zero MCP dependencies).
- **`packages/runtime` (`python-repl`)**: Multi-kernel manager, async local workbench (`read`, `edit`, `write`, `glob`, `grep`, `bash`, `repl.*`), config-driven guard engine (`~/.config/python-repl/guards.json`), FastMCP server, hot-reload proxy, and CLI (`mcp`, `proxy`, `doctor`, `install`).
- **`adapters/agy`**: Antigravity plugin with SQLite conversation routing, shell redirect hooks, and `aux_pane` UI.
- **`adapters/pi`**: Pi Coding Agent ESM/TS extension using `@modelcontextprotocol/client` and native Pi session IDs.
- **`adapters/claude-code`**: Lightweight Claude Code MCP config and hook template.

## Quickstart

```bash
uv sync --all-packages
uv run python-repl doctor
uv run python-repl mcp
```

## License

MIT — see [LICENSE](LICENSE) and [THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md).
