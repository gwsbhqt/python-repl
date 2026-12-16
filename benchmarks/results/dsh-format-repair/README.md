# DSH 交卷格式冲突修复与验收 (`dsh-format-repair`)

`round-001` 中 DSH 两种模式共 96 次交卷请求同时携带了宿主的“附简短解释”和题目的“只交 JSON”指令，导致 94/96 轮因夹带说明被原裁判拒收（见 [首轮诊断明细](../round-001/dsh-format-review.json) 与 [round-001 报告](../round-001/README.md#正式判分与业务产物)）。本实验通过两阶段受控验证解决该冲突并消除题面歧义，随后触发 [`round-002`](../round-002/README.md) 全量重跑。

## 修复内容（保持数据与答案不变）

1. **澄清 4 处题面歧义（仅改 `suite.json`）**：
   - A02 明确“曾重试请求”与“全部请求最终失败数”各自的统计全集（避免漏计 3,627 个单次即失败请求）。
   - A09 将固定 schema 交付文件与自由格式交接笔记分离；A12/A16 明确“可信版本”指业务版本标签。
   - C09 区分快照字段与答卷摘要字段；C16 复核同一快照。
   - 沿用首轮种子 `234942809`，A 的 61 份材料、C 的 39 份材料、标准答案与裁判源码指纹均与首轮逐字节一致（[修订 A 包](fixtures/A.zip) · [修订 C 包](fixtures/C.zip) · [原 B 包](../round-001/fixtures/B.zip)）。
2. **引入回合末格式检查钩子**：两种 DSH 模式共用 [`benchmark-final-format.mjs`](../../../../archive/dsh-python-repl/scripts/benchmark-final-format.mjs)，仅检查末次答复是否为合法 JSON（或单个 JSON 代码围栏）。若夹带多余文字，允许模型在原回合内补交一次，额外请求与用量全部计入该回合（[指纹清单](protocol.json)）。

## 两阶段实测验收

| 阶段 | 测试条件 | DSH 标准模式 | DSH Python REPL | 关键观测 | 数据 |
| --- | --- | --- | --- | --- | --- |
| **1 · 仅改宿主提示** | 原 A 题包 A01–A02，去掉“附简短解释” | **1/2**（A01 首答过，A02 算错） | **0/2**（两题首答仍夹带说明，A02 算错） | 仅改提示无法稳定约束模型只交 JSON，且 A02 统计范围存在歧义 | [prompt-only](prompt-only/results.json) |
| **2 · 离线 SDK 回放** | 原生与 REPL 隔离进程重放首轮违规文本 | 仅改提示 0/2；加载钩子后对照 pass/fail 100% 符合预期 | 同左 | 零额外模型请求，确认格式检查钩子在双模式下行为一致 | [sdk-replay.zip](sdk-replay.zip) |
| **3 · 定稿设置实测** | 修订 A01–A02 + 格式检查钩子 | **2/2**（补交 2 次，额外 +20,015 输入 / +35 输出 token） | **2/2**（**首答 2/2 直过**，0 次补交） | 两组 A01 均给出 120,991 / 120,000 / 4,880；A02 均给出 15,000 / 4,266 | [validated](validated/results.json) |

定稿设置验证通过后，同一套配置进入 [DSH round-002 完整 48 轮重跑](../round-002/README.md)。

- **原始会话归档**：阶段一 [标准](prompt-only/dsh-standard-A.zip) / [REPL](prompt-only/dsh-repl-A.zip)；阶段三 [标准](validated/dsh-standard-A.zip) / [REPL](validated/dsh-repl-A.zip)。
