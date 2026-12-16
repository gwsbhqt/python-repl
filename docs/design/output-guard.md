中文 | [English](output-guard.en.md)

# 输出防护：别把“缩短预览”和“熔断失控流”混为一谈

Agent 系统里有三种截然不同的“输出失控”：代码格不小心打印出一个 200,000 项的列表；模型在生成阶段陷入死循环，连续吐出几十遍同一句话或几千个空格；后台监控把长达几 MB 的构建日志往会话里灌。

如果用同一把“截断长度”的剪刀处理这三件事，就会制造更隐蔽的故障：**把模型死循环从第 4,000 个 token 一刀切掉，表面上交出了一份完整回复，实际上把一次失败尝试伪装成了成功答案；把代码格输出直接丢弃尾部，模型为了看后半段只能重跑一次有副作用的脚本**。

本项目将三个边界彻底拆开：

| 边界 | 插件模块 | 默认阈值与动作 | 截断或中止后的含义 |
| --- | --- | --- | --- |
| **代码格展示** | [`dsh-python-repl`](../../archive/dsh-python-repl/README.md) | 超 **8,000** 估算 token：**先落盘再裁切**（2/3 头 + 1/3 尾） | 展示变短，完整文本在溢出文件，原始对象仍在 Python 变量里 |
| **模型生成流** | [`dsh-guard`](../../archive/dsh-guard/README.md) | 检测循环重复 / **2,000** 连续空白 / **50,000** 字符超大工具参数 | 立即关闭上游流并判本步失败，附纠正提示最多原地重试 **1 次** |
| **后台事件流** | [`dsh-monitor`](../../archive/dsh-monitor/README.md) | 200ms 批处理（≤50 行 / 32KB），单行上限 **8,192** 字节，历史保留 **2,000** 行 | 行级截断不可逆；重启间隙的事件需依赖产生方自身游标重放 |

## 1. 代码格展示：先存盘，后裁剪（`output-budget.ts`）

[`boundCellOutput`](../../archive/dsh-python-repl/src/output-budget.ts) 按固定字符规则估算单格日志体积（ASCII 计 0.25 token，其余码点计 1 token，默认预算 8,000）。超标时的铁律是**先保存、后裁剪**：

```ts
// dsh-python-repl/src/output-budget.ts
const saved = await save(joined)       // 先写入宿主 spillStore
if (saved === undefined) return [...logs]  // 落盘失败则绝不隐藏原文
const head = fit(joined, Math.floor((maxTokens * 2) / 3), false)
const tail = fit(joined, Math.floor(maxTokens / 3), true)
```

只有 `spillStore.saveText` 确认成功，返回给模型的文本才缩成“前 2/3 + 省略字符数 + 后 1/3 + 读取路径提示”，并明确提醒模型**不要重跑代码格，直接读溢出文件或在 Python 中切片**。例如一个 200,000 项的列表被缩成几百字符预览后，下一格访问 `len(_)` 依然是 `200000`。

预览变短之后，判断数据是否完整全靠来源回执：[`dsh_kernel.py`](../../archive/dsh-python-repl/python/dsh_kernel.py) 中的 `repl.require_complete` 会检查前台 Bash 命令的退出状态与截断标记（即使设 `check_exit=False` 分析失败日志，仍拒绝中断或截断输出）；`repl.read_window` 会校验连续行号与截断标志并给出下一偏移量，同时诚实保留“行内字节是否被上游截断”为未知。

## 2. 模型生成流：直接熔断失控尝试，绝不“截成成功”

模型进入复读机模式、吐出大段空白或生成畸形超大工具参数时，只靠 `max_tokens` 限制会让残次品直接落进对话历史。[`dsh-guard`](../../archive/dsh-guard/src/guard.ts) 在 `llm/stream` 阶段实时扫描分块：

- **文字循环检测 ([`detector.ts`](../../archive/dsh-guard/src/detector.ts))**：在最近 **1,000** 字符窗口内剥离空白与常见 Markdown 强调符，命中 **4–160** 字符片段连续重复 **≥ 8 次**且覆盖 **≥ 64 字符**即触发（纯数字、Markdown 表格分隔线等无字母结构自动豁免；工具参数本身也豁免文字循环检测，避免误杀合法的重复代码）。
- **连续空白与超大参数防护**：连续空白达到 **2,000 字符**（含跨分块的 JSON `\n`/`\t`/`\r` 转义）或单个工具参数超过 **50,000 字符**时立刻中止。
- **失败不进历史，单次纠正重试**：触发防护后立即关闭上游异步迭代器；启用自动重试时，[`index.ts`](../../archive/dsh-guard/src/index.ts) 对同一 `(Agent, turn, step)` 注入一条纠正提示并最多重试 1 次。[`session.test.ts`](../../archive/dsh-guard/test/session.test.ts) 在真实 DSH Session 中验证了失败碎片不会留在派生历史中，若重试仍失败则交回 DSH 正常错误处理。

## 3. 事件监控流：分离标准错误与非持久队列契约

[`dsh-monitor`](../../archive/dsh-monitor/src/index.ts) 分开读取子进程的 stdout（进投递队列）和 stderr（进诊断历史与独立日志），并在 UTF-8 解码时保留跨块拆开的字符：

- 按 **200 毫秒**批处理投递，单条通知最多 **50 行**、目标字节预算 **32,768** 字节（首行超限仍会发出）；
- 单行超过 **8,192 字节**在入队与进历史前即截断并附截断标记，历史环形缓冲上限 **2,000 行**。

重要边界在于：**`dsh-monitor` 是进程监听与批处理投递器，不是持久化事件队列**。单行在截断后无法从监控器恢复原始长行；监控进程重启期间产生的事件如果事件源不支持游标重放，同样无法找回。

## 边界与取舍

- **`dsh-guard` 抓语法循环，不抓语义错误**：看起来流畅但事实错误、或每次换个措辞的语义兜圈不在正则/循环检测的覆盖范围内。
- **2/3 头 + 1/3 尾是工程经验值**：`boundCellOutput` 偏向同时保住启动参数和尾部报错堆栈，并没有针对所有任务做过最优比例标定；真正需要全文时，唯一可靠路径是读溢出文件或用 Python 聚合。
- **三者互不绑定**：监控器不依赖输出防护，显示预算也不依赖流防护；每个插件都可以在对应问题出现时独立启停。

## 参考实现与测试

- 组件说明：[dsh-python-repl](../../archive/dsh-python-repl/README.md) · [dsh-guard](../../archive/dsh-guard/README.md) · [dsh-monitor](../../archive/dsh-monitor/README.md)
- 核心实现：[代码格预算](../../archive/dsh-python-repl/src/output-budget.ts) · [Python 完整性辅助](../../archive/dsh-python-repl/python/dsh_kernel.py) · [循环与空白检测](../../archive/dsh-guard/src/detector.ts) · [流拦截与重试](../../archive/dsh-guard/src/guard.ts) · [事件批处理](../../archive/dsh-monitor/src/index.ts)
- 回归测试：[输出预算测试](../../archive/dsh-python-repl/test/output-budget.test.ts) · [结果安全测试](../../archive/dsh-python-repl/test/result-safety.test.ts) · [流熔断测试](../../archive/dsh-guard/test/guard.test.ts) · [会话历史隔离测试](../../archive/dsh-guard/test/session.test.ts) · [微基准数据](../../benchmarks/results.json)
