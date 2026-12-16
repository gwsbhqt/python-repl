# Python REPL 48 轮长程测评

用同一套 48 轮合成题本与自动评分程序，在 **DSH** 与 **AGY** 两个宿主上对照“标准工具模式”与“持久 Python 工作区模式”。每项工作流包含 16 轮连续委托，在第 9 轮后强制重启执行进程，检验状态复用、延迟数据修正、跨进程恢复与产物完整性。

[48 轮题本](tasks.json) · [测评汇总与离线看板](results/README.md) · [DSH round-002](results/round-002/README.md) · [round-001](results/round-001/README.md) · [迭代记录](iterations/README.md)

## 三项工作流设计

| 工作流 | 任务规模与输入 | 重点考察能力 |
| --- | --- | --- |
| **A · 发布故障复盘** | 4 台虚构主机、48 份小时日志、120,000 条事件 | 时钟漂移校正、重投去重、迟到更正与撤销、跨进程接续重算回滚名单 |
| **B · 多仓插件升级与回退** | 4 个合成仓库、48 个包、6 套配置 | 真实依赖识别、批量升级、部分回退、跨进程重跑测试与净补丁一致性 |
| **C · 用量与费用对账** | 50,000 条虚构请求尝试 | 重复投递、缓存阶梯合同、中途调价、退款与封账后迟到回执的差额交代 |

## 实测基线与对照配置

| 宿主 | 模型 | 对照组（标准模式） | 实验组（Python REPL） | 当前基线批次 |
| --- | --- | --- | --- | --- |
| **DSH** | DeepSeek V4.1 Flash | 原生工具 + 统一交卷格式检查 | `dsh-python-repl` + 统一交卷格式检查 | [`round-002`](results/round-002/README.md)（42/48 → **48/48**） |
| **AGY** | Gemini 4 Hydrogen High | 关闭 REPL 插件的原生工具通道 | 冻结提交 `714e9ff` 冷启动 `agy-python-repl` | [`round-001`](results/round-001/README.md)（同为 48/48，工具调用 **-49.1%**） |

- **DSH 配置入口**：通过 [`benchmarkPatch`](../../archive/dsh-python-repl/scripts/benchmark.ts) 为两种模式生成一致的 SDK 配置，并加载 [`benchmark-final-format.mjs`](../../archive/dsh-python-repl/scripts/benchmark-final-format.mjs) 检查回合末 JSON 格式。纠正格式产生的额外请求、时间与 token 全部计入原回合。
- **首轮格式冲突说明**：`round-001` 中 DSH 同时下发了“附简短解释”与“只交 JSON”导致 94/96 轮格式违规；[`dsh-format-repair`](results/dsh-format-repair/README.md) 验证修复后，[`round-002`](results/round-002/README.md) 建立干净的 DSH 基线。

## 本地投放、评分与复现

需要 Python 3.10+（内置标准库与支持窗口函数的 SQLite）。工作流 B 的评分器会在 macOS `sandbox-exec` 下实际运行参测补丁（读写隔离到临时目录、阻断外网）。

```sh
judge_dir=$(mktemp -d)
participant_dir=$(mktemp -d)

# 1. 生成题包并按轮投放材料（题包与裁判保留在工作区外）
python3 suite.py generate --campaign A --seed 20261129 --output "$judge_dir/A.zip"
python3 suite.py release --pack "$judge_dir/A.zip" --turn 1 --workspace "$participant_dir"

# 2. 对单轮回复与工作区产物评分，并可选打包证据
python3 suite.py grade --pack "$judge_dir/A.zip" --turn 1 \
  --reply "$judge_dir/reply-01.json" --workspace "$participant_dir"

python3 records.py grade-reply --host dsh --pack "$judge_dir/A.zip" --turn 1 \
  --reply "$judge_dir/final-01.txt" --workspace "$participant_dir" \
  --evidence "$judge_dir/turn-01-evidence.zip"

# 3. 运行题包与评分器自带单测
python3 -m unittest discover -s .
```

## 归档校验与趋势重建

每个会话档案均保存原始宿主事件、题面、首答与终答、工具调用回执、逐请求用量与当轮判分证据；个人路径与账号短名在公开副本中以占位符替换，并通过成员 SHA-256 维持完整溯源。

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="../../docs/assets/repl-evolution-dark.svg">
  <img alt="Python REPL 随 commit 演进趋势图" src="../../docs/assets/repl-evolution-light.svg">
</picture>

```sh
python3 records.py verify results/round-001/records.json
python3 records.py verify results/round-002/records.json
python3 records.py verify results/round-003/records.json
python3 dashboard.py results --output results/dashboard.html
python3 render_evolution.py
uv run --script render.py --trends results results/trends.png
uv run --script render.py results/round-003/records.json results/round-003/scores.png
```

- **计量单位与统计纪律**：一轮测评的独立样本单位是“一项完整 16 轮工作流”，而非 16 个相互依赖的单个回合。单种子批次报告原始实测点与差值；判断后续代码改动是否带来稳定改善，应在固定题包与模型条件下预设关注阈值（如耗时 ±10% 或通过率 ±5 个百分点），再做多种子配对检验。
- **工具重复调用审计**：[`actions.py`](actions.py) 统计同回合内工具名与完整参数完全一致的重复调用；AGY 另通过脱敏前生成的 [`agy-native-action-equivalence.json`](results/round-001/agy-native-action-equivalence.json) 核对等价编号。
