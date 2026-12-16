# Architecture

`python-repl` is organized into three layers:

1. **`packages/core` (`python-repl-core`)**: Host-agnostic kernel client (Prime RLM protocol 3), atomic snapshots, recovery copies, storage GC, output budget, bounded previews, and dynamic Python skill runtime. Zero MCP dependencies.
2. **`packages/runtime` (`python-repl`)**: Multi-kernel `KernelManager`, async workbench (`read`, `edit`, `write`, `glob`, `grep`, `bash`, `repl.*`), config-driven guard engine (`~/.config/python-repl/guards.json`), FastMCP server (`python-repl mcp`), hot-reload stdio proxy (`python-repl proxy`), and MCP Apps panel.
3. **`adapters/`**: Thin host integrations:
   - `adapters/agy`: Antigravity plugin (`plugin.json`, `mcp_config.json`, SQLite conversation routing hooks, `aux_pane` UI).
   - `adapters/pi`: Pi Coding Agent TypeScript extension using `@modelcontextprotocol/client` and native Pi session IDs.
   - `adapters/claude-code`: MCP config, optional Bash hook, and rule snippet.
   - `adapters/dsh` (planned): Direct protocol-3 bridge consuming `python-repl-core` without MCP.
