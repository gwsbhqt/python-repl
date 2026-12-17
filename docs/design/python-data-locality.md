中文 | [English](python-data-locality.en.md)

# 把数据留在 Python，只把证据放进对话

让模型分析一份 10,000 行 JSONL 日志，如果把原始输出直接吐回对话，仅仅这一次返回就占掉 **1,976,098 个字符（约 494,025 个估算 token）**。紧接着追问一句“哪个服务报错最多”，无状态的工具循环要么让模型从近五十万 token 的噪音里重新数一遍，要么重新拉取可能已经轮转的日志。

把计算留在持久 Python 内核里，只把 `{catalog: 35, checkout: 35, search: 34}` 和 3 条带序号样本送回对话，返回文本立刻降到 **345 个字符（87 个估算 token，-99.98%）**，而完整的 `report` 对象继续留在变量里等下一轮追问。

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="../assets/python-loop-dark.svg">
  <img alt="传统工具循环与带快照恢复的持久 Python 内核对比" src="../assets/python-loop-light.svg">
</picture>

## 为什么无状态 `run_code` 不够用

在 Agent 工具调用中，三种常见模式各有明确边界：

| 模式 | 适用场景 | 瓶颈所在 |
| --- | --- | --- |
| **直接工具调用** | 查几行配置、改单个文件 | 每次筛选、关联都要模型走完一次完整推理回合 |
| **无状态 PTC（每次调用新进程）** | 步骤事先确定的一次性流水线 | 顶层变量在回合结束时销毁，下一轮追问必须重算或重读 |
| **持久 Python REPL** | 跨轮分析、多仓改造、延迟数据修正 | 需管理变量寿命、快照恢复与逐格权限隔离 |

无状态运行模式每次调用都会启动新进程，而纯内存持久进程在宿主重启或释放会话后状态即清空；同时，直接引入完整独立 Agent 框架会绕开宿主原有的工具目录、审批流与会话历史。因此 `python-repl` 以 [`python-repl-core`](../../packages/core/README.md)（内含上游 Prime Agent `v0.10.8` 的 `repl.py` 内核与快照序列化器）为底座，把持久命名空间与异步工作台藏在宿主已有的工具入口之后：

- **标准 MCP 与工作台（[`packages/runtime`](../../packages/runtime/README.md)）**：提供 `python-repl mcp` / `python-repl proxy`、本地异步工具集（`read`/`edit`/`write`/`glob`/`grep`/`bash`/`repl.*`）与配置驱动安全护栏。
- **Antigravity 适配（[`adapters/agy`](../adapters/agy.md)）**：通过 MCP 工具 `mcp_repl_py_run` 提供会话级内核，配合 `PreToolUse` 钩子把非守护进程 Shell 命令引导回持久内核。

## 一次解析，两格复用：真实调用轨迹

以下两格在运行中的 DSH 工具桥上执行同一份基准检验脚本。第一格通过 `bash` 跑完脚本，并用 `repl.require_complete` 确认命令正常退出且标准输出未被截断：

```python
# Cell 1: 执行一次并把完整结果留给变量 report
run = await bash("python3 benchmarks/run.py --check benchmarks/results.json", "校验基准结果")
report = json.loads(await repl.require_complete(await run))
counts = report["locality"]["result"]
counts["total_rows"], counts["error_rows"]
# -> (10000, 104)
```

第二格不重启命令，直接从内存里的 `counts` 提取分组与样本序号：

```python
# Cell 2: 零额外 I/O 直接追问同一份数据集
counts["errors_by_service"], [row["seq"] for row in counts["first_error_samples"]]
# -> ({'catalog': 35, 'checkout': 35, 'search': 34}, [0, 97, 194])
```

即使工具本身返回了 120 万字符，或者某格末尾意外算出了一个 20 万项的列表，展示预算也只把精简头尾送回对话（完整文本存入宿主溢出存储），下一格在 Python 里执行 `len(_)` 依然是 `200000`。

## 状态寿命、快照恢复与逐格撤权

持久命名空间带来两个工程问题：旧变量无限堆积怎么办？上个格子的遗留异步任务会不会借用下个格子的工具权限？

1. **按未使用格数衰减**：变量不按挂钟时间过期，而是按“未经使用的用户代码格”计数——默认连续 100 格未引用进入归档（后续点名仍可自动取回），200 格删除。高开销结果可用 `repl.keep` 钉住，状态可用 `repl.list` / `repl.describe` 查看。
2. **1.5 秒防抖快照与安全恢复**：成功代码格结束后 1.5 秒防抖写盘（正常重启前补存）。新进程拉起后先重建工具和技能，再恢复可序列化变量与函数；若恢复不完整，关闭内核时保留原快照以免覆盖现场。
3. **变量跨格，会话与调用逐次隔离**：每个会话拥有独立内核与原子快照，Antigravity 适配器通过 SQLite 会话路由把每次工具调用绑定到对应会话与工作区，避免跨会话串台。

## 实测收益与坦诚的边界

在 48 轮长程状态测评中（含第 9 轮强制重启进程后的跨进程恢复，包含早期 DSH 对照数据与 Antigravity 实测数据）：

| 测评宿主 | 通过率 | 工具调用 / 步数 | Token 变化 | 累计耗时 |
| --- | ---: | ---: | --- | ---: |
| **历史 DSH 参照 (`round-002`)** | 42/48 → **48/48** | 请求 374 → **357** | 输出 **-31.3%** · 输入 **-14.0%** | 1,337s → 1,493s (**+11.7%**) |
| **AGY (`round-001`)** | 48/48 → **48/48** | 调用 **-49.1%** · 步数 **-22.9%** | 缓存输入 **-44.3%** · 错误 **-87.5%** | 1,175s → 1,651s (**+40.5%**) |

必须承认的代价与适用边界：

- **单轮墙钟更慢**：内核冷启动、IPC 与快照落盘会拉长单次执行耗时（AGY +40.5%）；如果你的任务只做一两次轻量文件读写，直接调原生工具更快。
- **只保留工具真正交回的数据**：若上游搜索跳过无权限目录、或读取只拿到单页片段，把结果存进变量不会凭空补全缺失行——统计前仍需检查截断标记与分页边界。
- **执行环境边界**：Python 内核本身运行受信任代码，可直接访问宿主文件系统与网络；安全护栏通过 `~/.config/python-repl/guards.json` 与宿主钩子提供合作式约束。

## 参考实现与测试

- 组件说明：[python-repl-core](../../packages/core/README.md) · [python-repl](../../packages/runtime/README.md) · [AGY 适配](../adapters/agy.md) · [整体架构](../architecture.md)
- 上游内核来源：[Prime Agent `v0.10.8` 溯源](../../packages/core/vendor/PROVENANCE.md)
- 核心实现：[多内核管理器](../../packages/runtime/src/python_repl/manager.py) · [内核引导与 `repl.*`](../../packages/runtime/src/python_repl/bootstrap.py) · [输出预算](../../packages/core/src/python_repl_core/output_budget.py)
- 回归测试：[内置工具测试](../../packages/runtime/tests/test_builtin_tools.py) · [宿主输出测试](../../packages/runtime/tests/test_host_output.py) · [取消语义](../../packages/runtime/tests/test_mcp_cancellation.py) · [快照存储](../../packages/core/tests/test_snapshot_store.py) · [基准说明](../../benchmarks/README.md)
