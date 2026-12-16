# Python REPL 提交迭代记录

按公开提交追踪双端共用内核与工具桥的演进。单点功能由单元测试覆盖，端到端收益以同题 48 轮实测为准。[测评汇总](../results/README.md) · [48 轮题本](../tasks.json)

| 公开提交 | 关键改动 | 回归验证 |
| --- | --- | --- |
| `4dd797a` | DSH 与 AGY 共用结果安全检查；恢复副本中绑定在函数内的数据与直接读取保持一致。 | [副本测试](../../../python-repl-core/tests/test_recovery_copies.py) |
| `7a64a1e` | 可重新导入的模块在进程重启后自动恢复至原变量名；技能发现先返回摘要再按需展开。 | [AGY 重启用例](../../../agy-python-repl/tests/test_kernel_restart.py) · [技能发现用例](../../../python-repl-core/tests/test_skills_runtime.py) |
| `c51d4f7` | 保存副本显式指定变量名；搜索结果直接携带可用路径、行号与正文。 | [共享契约](../../../python-repl-core/tests/workbench_contract.py) · [AGY 工具用例](../../../agy-python-repl/tests/test_builtin_tools.py) |
| `714e9ff` | 预览与大小检查识别保存在副本里的内置工具回执；排名引导对齐用户所问字段与并列项。 | [DSH 回执验收](../../../archive/dsh-python-repl/test/python/test_result_safety.py) · [AGY 预置环境](../../../agy-python-repl/tests/test_prelude.py) · [共享预览测试](../../../python-repl-core/tests/test_introspect.py) |

## 基准基线对应关系

- **`714e9ff`（当前长程基线）**：AGY 组从 `714e9ff` 的 94 个只读源文件冷启动运行完整 48 轮，结果见 [round-001](../results/round-001/README.md) 与[版本趋势](../results/README.md#版本趋势与四种模式对照)；早期 3 个指纹覆盖不全的观察会话单独归档。
- **DSH 格式修复与重跑**：`round-001` 因宿主提示冲突暂停横向比较后，同一代码基线在启用交卷格式检查后完成 48 轮重跑，成为 DSH 官方基线，见 [DSH 修复验收](../results/dsh-format-repair/README.md) 与 [round-002](../results/round-002/README.md)。
