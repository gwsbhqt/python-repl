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

DSH 原生 Node 运行时默认采用 `per-call`（每次新进程），也提供内存持久选项，但宿主重启或释放 Agent 后状态即清空。同时，直接引入完整 Prime Agent 会绕开宿主原有的工具目录、审批流与会话历史。因此 `dsh-python-repl` 与 `agy-python-repl` 选择共用 [`python-repl-core`](../../python-repl-core/README.md)（内含上游 Prime Agent `v0.10.3` 的 `repl.py` 内核与快照序列化器），把持久命名空间藏在宿主已有的工具入口之后：

- **DSH (`dsh-python-repl`)**：替换 `ptcRuntime` 槽位，保留官方 `run_code` 入口与策略审批，代码格通过工具桥调用 DSH 工具。
- **Antigravity (`agy-python-repl`)**：通过 MCP 工具 `mcp_repl_py_run` 提供会话级内核，配合 `PreToolUse` 钩子把非守护进程 Shell 命令引导回持久内核。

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
3. **变量跨格，权限随格销毁**：[`LeaseRegistry`](../../archive/dsh-python-repl/src/lease.ts) 按 `(runId, epoch)` 绑定每次 `run_code` 的宿主工具能力。格子结束或取消时，该租约在外层 Promise 兑现前同步撤销：

```ts
// dsh-python-repl/src/lease.ts: 绝不回退到“当前最新格子”
resolve(runId: string, epoch: number, tool: string): LeaseLookup {
  const lease = this.#leases.get(runId)
  if (lease === undefined) return { ok: false, denial: { reason: 'unknown-run', runId } }
  if (lease.epoch !== epoch) {
    return { ok: false, denial: { reason: 'stale-epoch', runId, expected: lease.epoch, got: epoch } }
  }
  const call = lease.tools.get(tool)
  return call === undefined ? { ok: false, denial: { reason: 'unknown-tool', runId, tool } } : { ok: true, call }
}
```

来自上一格或上一代内核（旧 `epoch`）的游离异步任务会被明确拒绝；真正需要跨格运行的后台作业必须显式走 `repl.background`，受限于原格工具范围并在任务结束时撤权。

## 实测收益与坦诚的边界

在 48 轮长程状态测评中（含第 9 轮强制重启进程后的跨进程恢复）：

| 测评宿主 | 通过率 | 工具调用 / 步数 | Token 变化 | 累计耗时 |
| --- | ---: | ---: | --- | ---: |
| **DSH (`round-002`)** | 42/48 → **48/48** | 请求 374 → **357** | 输出 **-31.3%** · 输入 **-14.0%** | 1,337s → 1,493s (**+11.7%**) |
| **AGY (`round-001`)** | 48/48 → **48/48** | 调用 **-49.1%** · 步数 **-22.9%** | 缓存输入 **-44.3%** · 错误 **-87.5%** | 1,175s → 1,651s (**+40.5%**) |

必须承认的代价与适用边界：

- **单轮墙钟更慢**：内核冷启动、IPC 与快照落盘会拉长单次执行耗时（DSH +11.7%，AGY +40.5%）；如果你的任务只做一两次轻量文件读写，直接调原生工具更快。
- **占用 DSH 的 `ptcRuntime` 槽位**：启用 `dsh-python-repl` 会替换官方 Node PTC 后端并禁用依赖 TypeScript 检查的 `workflow-ptc` 预设；现有 TypeScript 工作流仍需原生 Node 后端。
- **只保留工具真正交回的数据**：若上游搜索跳过无权限目录、或读取只拿到单页片段，把结果存进变量不会凭空补全缺失行——统计前仍需检查 `repl.read_window` 与分页边界。
- **执行环境边界**：Python 内核本身运行受信任代码，可直接访问宿主文件系统与网络；宿主审批策略覆盖的是经由工具桥转发的 DSH 工具调用。

## 参考实现与测试

- 组件说明：[dsh-python-repl](../../archive/dsh-python-repl/README.md) · [agy-python-repl](../../agy-python-repl/README.md) · [python-repl-core](../../python-repl-core/README.md)
- 上游内核来源：[Prime Agent `v0.10.3` 溯源](../../python-repl-core/vendor/PROVENANCE.md) · [本地兼容层](../../archive/dsh-python-repl/python/compat/README.md)
- 核心实现：[运行时注册](../../archive/dsh-python-repl/src/index.ts) · [会话协调](../../archive/dsh-python-repl/src/session.ts) · [逐格租约](../../archive/dsh-python-repl/src/lease.ts) · [后台授权](../../archive/dsh-python-repl/src/background-tools.ts)
- 回归测试：[结果完整性](../../archive/dsh-python-repl/test/result-safety.test.ts) · [展示上限](../../archive/dsh-python-repl/test/output-budget.test.ts) · [租约撤销](../../archive/dsh-python-repl/test/lease.test.ts) · [取消语义](../../archive/dsh-python-repl/test/cancel.test.ts) · [跨进程快照](../../archive/dsh-python-repl/test/kernel-snapshot.test.ts) · [10K 行微基准](../../benchmarks/README.md)
