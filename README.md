# python-repl

[English](README.en.md)

面向 AI Coding Agent 的持久化 Python REPL 工作台与 MCP 服务器（支持 Antigravity、Pi Coding Agent、Claude Code 及标准 MCP 客户端）。

> 本项目由原 `oh-my-harness`（已归档）中的 `python-repl-core` 与 `agy-python-repl` 独立重构而来，剥离个人配置与历史包袱，专注于多宿主通用的持久化 Python 内核与数据本地化工作台。

## 核心特性

- **跨轮次持久化内核**：基于 Prime RLM Protocol 3 的独立子进程内核，支持顶层 `await`、原子快照（`dill` + manifest）、崩溃恢复与显式副本保存。
- **异步数据本地化工作台**：内核内置 `read` / `edit` / `write` / `glob` / `grep` / `bash` 与 `repl.{outline,read_symbol,read_many,edit_many,profile,vars,prune}`，大文件与批量检索留在 Python 内存中消化，只向对话返回有界摘要。
- **配置驱动安全护栏**：通过 `~/.config/python-repl/guards.json`（或 `$PYTHON_REPL_GUARD_POLICY`）按需配置 CLI 重定向规则、受保护路径与安全提交约束，开源代码本身零个人硬编码。
- **动态项目技能运行时**：自动发现 `~/.agents/skills` 与当前工作区 `.agents/skills`，支持按需依赖装配与热重载。
- **分层多宿主适配**：
  - `packages/core`（`python-repl-core`）：零 MCP 依赖的纯内核底座。
  - `packages/runtime`（`python-repl`）：标准 `python-repl mcp` / `python-repl proxy` / `python-repl doctor` / `python-repl install`。
  - `adapters/agy`：Antigravity 插件（会话路由钩子 + 热重载代理 + `aux_pane` 面板）。
  - `adapters/pi`：Pi Coding Agent TS 扩展（直接绑定 Pi session ID）。
  - `adapters/claude-code`：Claude Code MCP 配置与规则模板。

## 快速开始

```bash
# 独立标准 MCP 模式
uv run python-repl mcp

# 环境与健康检查
uv run python-repl doctor

# 安装 Pi Coding Agent 扩展
uv run python-repl install pi
```

## 许可证

MIT License（见 [LICENSE](LICENSE) 与 [THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md)）。
