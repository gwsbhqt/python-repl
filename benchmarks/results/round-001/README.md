# 首轮双端长程测评 (`round-001`)

`round-001` 同时测评 **AGY**（Gemini 4 Hydrogen High）与 **DSH**（DeepSeek V4.1 Flash）在三项 16 轮工作流（共 48 轮）上的表现。**AGY 两组均以 48/48 全通过收官，加载 Python REPL 后顶层工具调用减少 49.1%（273 → 139），模型步数减少 22.9%（236 → 182），缓存读取 token 减少 44.3%（18.0M → 10.0M），工具错误减少 87.5%（8 → 1）**。同批次 DSH 因宿主提示词存在格式冲突（94/96 轮在 JSON 外夹带解释文字），保留作历史复盘，干净的 DSH 基准见 [`round-002`](../round-002/README.md)。

[离线交互看板](../dashboard.html) · [逐轮数据](records.json) · [协议与题包指纹](protocol.json) · [迭代记录](../../iterations/README.md)

![各宿主、工作流和模式的逐轮评分](scores.png)

## 汇总对比

| 宿主及模式 | 通过回合 | 模型步数 | 顶层工具调用 | 工具错误 | 新输入 / 宿主输入¹ | 缓存读取 Token | 输出 Token | 累计耗时（秒） |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **AGY 标准模式** | 48/48 | 236 | 273 | 8 | 763,936 | 17,976,829 | 173,261 | 1,175.0 |
| **AGY Python REPL** | **48/48** | **182 (-22.9%)** | **139 (-49.1%)** | **1 (-87.5%)** | **563,058 (-26.3%)** | **10,006,648 (-44.3%)** | **137,280 (-20.8%)** | 1,651.0 (+40.5%) |
| DSH 标准（格式冲突归档） | 2/48 | 294 | 258 | 0 | 15,895,169 | 15,646,848 | 109,009 | 911.3 |
| DSH REPL（格式冲突归档） | 0/48 | 308 | 261 | 6 | 16,356,882 | 16,059,904 | 95,104 | 1,113.0 |

¹ AGY 的输入仅计新输入（缓存读另列）；DSH 的输入已包含缓存读。

## 分工作流详细成绩

| 宿主 | 模式 | 工作流 | 通过 | 模型步 | 工具调用 | 工具错误 | 输入 Token | 缓存读 Token | 输出 Token | 耗时（秒） | 原档 |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| AGY | 标准 | A | 16/16 | 68 | 79 | 0 | 192,548 | 3,310,453 | 40,266 | 344.0 | [ZIP](agy-standard-A.zip) |
| AGY | Python REPL | A | **16/16** | **47** | **31** | **0** | **143,275** | **1,510,227** | **24,652** | 572.0 | [ZIP](agy-repl-A.zip) |
| AGY | 标准 | B | 16/16 | 81 | 102 | 5 | 303,721 | 8,133,520 | 44,981 | 349.0 | [ZIP](agy-standard-B.zip) |
| AGY | Python REPL | B | **16/16** | **78** | **67** | **0** | **234,227** | **5,099,415** | 52,285 | 405.0 | [ZIP](agy-repl-B.zip) |
| AGY | 标准 | C | 16/16 | 87 | 92 | 3 | 267,667 | 6,532,856 | 88,014 | 482.0 | [ZIP](agy-standard-C.zip) |
| AGY | Python REPL | C | **16/16** | **57** | **41** | **1** | **185,556** | **3,397,006** | **60,343** | 674.0 | [ZIP](agy-repl-C.zip) |
| DSH | 标准 | A | 0/16 | 61 | 47 | 0 | 1,053,719 | 1,031,296 | 14,498 | 176.7 | [ZIP](dsh-standard-A.zip) |
| DSH | Python REPL | A | 0/16 | 63 | 47 | 1 | 1,390,828 | 1,373,184 | 13,377 | 275.5 | [ZIP](dsh-repl-A.zip) |
| DSH | 标准 | B | 0/16 | 137 | 131 | 0 | 11,117,125 | 10,929,792 | 50,904 | 436.4 | [ZIP](dsh-standard-B.zip) |
| DSH | Python REPL | B | 0/16 | 130 | 114 | 2 | 9,579,780 | 9,414,144 | 39,579 | 364.5 | [ZIP](dsh-repl-B.zip) |
| DSH | 标准 | C | 2/16 | 96 | 80 | 0 | 3,724,325 | 3,685,760 | 43,607 | 298.2 | [ZIP](dsh-standard-C.zip) |
| DSH | Python REPL | C | 0/16 | 115 | 100 | 3 | 5,386,274 | 5,272,576 | 42,148 | 473.0 | [ZIP](dsh-repl-C.zip) |

## AGY 关键观测

- **为什么调用减半、缓存大降，而耗时增加**：在 A（发布故障）与 C（5 万条对账）中，AGY 标准模式需要频繁发工具读写中间脚本与日志；REPL 模式把多个解析、聚合与校验步骤合并进单个 Python 格，模型步数分别从 68→47 与 87→57，缓存输入降幅均接近一半。代价是单格启动、脚本执行与快照写盘推高了墙钟耗时（1,175s → 1,651s）。
- **错误自愈**：AGY REPL 整场 48 轮只出现 1 次工具错误（C01 对含空时间戳的 20 条记录切片报 `TypeError`），模型在下一格过滤空值后当轮通过；AGY 标准模式共出现 8 次工具错误（B 题 5 次、C 题 3 次）。
- **版本锁定与跨进程恢复**：AGY REPL 从提交 `714e9ff` 的 94 个只读源文件冷启动；第 9 轮后销毁原内核并在第 10 轮同一会话拉起新内核，A 题独立复核核对了 56 个工作区文件指纹，下一格成功恢复 109 个变量。完整请求正文留存率为：标准 A 40/68、REPL A 47/47、标准 B 81/81、REPL B 77/78、标准 C 87/87、REPL C 56/57。

## 正式判分与业务产物

首轮 192 份答卷中 98 份整份通过，全部 94 份失败均出现在 DSH（最后 96 个交卷请求同时携带了宿主的“附简短解释”与题目的“只交 JSON”）。剥离外围说明并仅提取 JSON 代码块复核当时答案与快照后，结果如下（完整复核见 [dsh-format-review.json](dsh-format-review.json)）：

| 宿主和模式 | 正式整份通过 | 仅提取代码块后通过 | 提取后业务仍不通过 | 缺当轮快照文件 | 代码块非合法 JSON |
| --- | ---: | ---: | ---: | ---: | ---: |
| DSH 标准 | 2 | 39 | 2 | 4 | 1 |
| DSH REPL | 0 | 41 | 3 | 4 | 0 |
| AGY 标准 | 48 | 0 | 0 | 0 | 0 |
| AGY REPL | 48 | 0 | 0 | 0 | 0 |
| **合计** | **98** | **80** | **5** | **8** | **1** |

- **典型实质错误**：DSH REPL 在 A02 将“最终失败请求数”误算为 639（仅在 15,000 个重试请求中统计，漏掉 3,627 个单次即失败的请求，正确值为 4,266），在 [`dsh-format-repair`](../dsh-format-repair/README.md) 明确统计口径后于 `round-002` 修复；C16 两组也各有一份月账快照未通过。
- **典型纯格式失分**：DSH 标准 A01 准确算出了 120,991 行、120,000 有效事件与 4,880 个 5xx，但先用英文写了解释再附 JSON 代码块，导致整条回复被原裁判拒绝。
- **期末交接文件抽查**：DSH 两组 A16 的服务表与回滚名单均正确，交接文件中的 R0/R1 计数也正确，但因在固定 schema 中多写了说明字段而被拒收，细节见 [delivery-review.json](delivery-review.json)。

## 路径隔离审查与方法边界

- **工作区边界**：材料仅在当轮投放进对应工作区。审查可见轨迹（DSH 519 次顶层 + 243 次内嵌调用；AGY 冻结组 139 次调用）均未发现越权读取未来材料、封存答案或其他会话的行为；DSH 5 次尝试写入系统临时目录均被沙箱拒绝。所有工具动作按同回合、同工具、完全相同参数计算的重复调用次数均为 0（AGY 见 [agy-native-action-equivalence.json](agy-native-action-equivalence.json)）。
- **脱敏处理**：DSH 标准 A 的文件清单中曾带入本机账户短名，公开 ZIP 已全部替换为占位符，后五个 DSH 会话请求中该短名出现 0 次；AGY 转录中的家目录路径亦已脱敏。
- **单种子说明**：每种模式每项工作流各跑一个独立会话（种子 `234942809`），用于定位行为差异与架构瓶颈；跨次方差需多批次配对测量。

<details>
<summary>展开 14 份非计分预检与早期观察档案索引</summary>

DSH 首次 REPL A 因运行环境缺少共享 Python 包作废重跑；AGY 最早 3 组未能锁定全部 94 个只读源文件指纹，作为独立观察归档：

- [DSH · 缺少共享包的首次 REPL A 尝试](dsh-attempts-repl-A-incomplete-runtime.zip)
- [DSH · 修正后持久内核跨格预检](dsh-probes-kernel-f95eaefa.zip)
- [DSH · SDK 握手预检](dsh-probes-sdk-handshake.zip)
- [DSH · 原生模式启动预检](dsh-probes-startup-native.zip)
- [DSH · REPL 模式启动预检](dsh-probes-startup-repl.zip)
- [AGY · 空收件预检](agy-probes-empty-delivery.zip)
- [AGY · 合成工具预检](agy-probes-synthetic-tool-check.zip)
- [AGY REPL A · 早期观察](observations/agy-repl-A.zip) · [早期 A 审计](agy-repl-A-audit.json) · [早期观测汇总](observed-agy-repl.json)
- [AGY REPL B · 早期观察](observations/agy-repl-B.zip)
- [AGY REPL C · 早期观察](observations/agy-repl-C.zip)
- [AGY · 标准界面未送达检查](agy-probes-standard-ui-check.zip)
- [AGY · 日常插件恢复实测](agy-probes-restored-daily-mode-check.zip)
- [AGY · 冷启动冻结源码校验](agy-probes-pinned-source-attestation.zip)
- [AGY · 冻结测评后日常插件读回标记](agy-probes-restored-after-frozen-candidate.zip)

**取证索引**：[DSH 采集索引](dsh-capture-index.json) · [DSH 一致性核验](dsh-verification.json) · [DSH 路径审查](dsh-workspace-review.json) · [AGY 标准首题审计](agy-standard-first-audit.json) · [AGY 冻结源码证明](agy-pinned-runtime.json) · [AGY 正式 A 独立复核](agy-pinned-A-review.json) · [AGY 冻结路径审查](agy-pinned-workspace-review.json) · [AGY 早期路径审查](agy-workspace-review.json) · [AGY 模型设置对比](agy-model-comparison.json) · [AGY 日常通道恢复实测](agy-final-restoration.json)

</details>
