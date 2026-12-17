# vendor 来源清单

## 上游

| 项 | 值 |
|---|---|
| 仓库 | https://github.com/PrimeIntellect-ai/prime-agent |
| 跟踪的 tag | `v0.10.8` |
| **锁定的 commit** | **`821925f705ce9f20ac8a9d5a0ff1ec834d89d01c`** |
| 仓库内路径 | `prime-agent-runtime/src/rlm/` |
| 对应发布 | Prime Agent Rust 版 0.10.8（安装包自带 `share/prime-agent/prime-agent-runtime/`） |
| 许可证 | MIT（见 `prime/LICENSE`） |
| 取用日期 | 2026-10-30（v0.10.2 首次取用）；2026-11-14 核对 v0.10.3；2026-12-17 升级至 v0.10.8 |

**以 commit 为准，不以 tag 为准**：tag 可以被移动，commit 不会。核对时用下面的固定链接，不要用 `main`。

文件取自上述 commit 的 Git 对象，已逐字节核对。v0.10.8 相比 v0.10.3 的关键改进包括：
- `_send` 写入协议帧期间阻塞/延迟 `SIGINT`，防止中断打断 JSONL 帧导致线格式损坏；
- 启动时显式解除继承自宿主的 `SIGINT` 阻塞掩码（`SIG_UNBLOCK`），Windows 下改用 `_thread.interrupt_main` 中断同步单元格；
- `_serve` 将 `execute` 改为任务并发调度（配合 `_admit_beside_sync_cell` 与 `KernelBusy` 拒绝）、支持 `runtime_bootstrap` 标志、完善退出宽限与多单元格中断追踪；
- 新增 `current_cell_id()`、`teardown_started()`、`host_request_sync()` 及 `file_guard` / `factory.boot_arm_persisted_runs` 钩子。

### 精确定位（点开即是我们 vendor 的那个版本）

| vendor 里的文件 | 上游固定链接（commit 锁定） |
|---|---|
| `prime/rlm/repl.py` | [blob](https://github.com/PrimeIntellect-ai/prime-agent/blob/821925f705ce9f20ac8a9d5a0ff1ec834d89d01c/prime-agent-runtime/src/rlm/repl.py) · [raw](https://raw.githubusercontent.com/PrimeIntellect-ai/prime-agent/821925f705ce9f20ac8a9d5a0ff1ec834d89d01c/prime-agent-runtime/src/rlm/repl.py) |
| `prime/rlm/repl.md` | [blob](https://github.com/PrimeIntellect-ai/prime-agent/blob/821925f705ce9f20ac8a9d5a0ff1ec834d89d01c/prime-agent-runtime/src/rlm/repl.md) · [raw](https://raw.githubusercontent.com/PrimeIntellect-ai/prime-agent/821925f705ce9f20ac8a9d5a0ff1ec834d89d01c/prime-agent-runtime/src/rlm/repl.md) |
| `prime/LICENSE` | [blob](https://github.com/PrimeIntellect-ai/prime-agent/blob/821925f705ce9f20ac8a9d5a0ff1ec834d89d01c/LICENSE) · [raw](https://raw.githubusercontent.com/PrimeIntellect-ai/prime-agent/821925f705ce9f20ac8a9d5a0ff1ec834d89d01c/LICENSE) |
| 整个源目录 | [prime-agent-runtime/src/rlm/](https://github.com/PrimeIntellect-ai/prime-agent/tree/821925f705ce9f20ac8a9d5a0ff1ec834d89d01c/prime-agent-runtime/src/rlm) |

## 文件与哈希

sha256，与上述 commit 的内容逐字节一致（已实际下载核对，不是抄的）。

| 文件 | sha256 |
|---|---|
| `prime/rlm/repl.py` | `440c601f06e52b5bc7446adbb68328a4abbd1e9cbc6bdcf238e33f16daecf2eb` |
| `prime/rlm/repl.md` | `524f8bf2d52f4d3682707eabc3dac61ea9122162ede9981504abac08c4cc0187` |
| `prime/LICENSE` | `e0d1bf8d137e6d56e98ee968402b0b7f324c5c85ea505e4fd7b6b78615bc4e7a` |

`repl.md` 是上游的协议文档，随源码一起保留，便于核对 wire 格式。

### 自己核对，别信这份文档

在 `packages/core` 目录跑：

```bash
BASE=https://raw.githubusercontent.com/PrimeIntellect-ai/prime-agent/821925f705ce9f20ac8a9d5a0ff1ec834d89d01c
for f in repl.py repl.md; do
  remote=$(curl -sL "$BASE/prime-agent-runtime/src/rlm/$f" | shasum -a 256 | cut -d' ' -f1)
  local=$(shasum -a 256 "vendor/prime/rlm/$f" | cut -d' ' -f1)
  [ "$remote" = "$local" ] && echo "OK   $f" || echo "DIFF $f  remote=$remote local=$local"
done
remote=$(curl -sL "$BASE/LICENSE" | shasum -a 256 | cut -d' ' -f1)
local=$(shasum -a 256 vendor/prime/LICENSE | cut -d' ' -f1)
[ "$remote" = "$local" ] && echo "OK   LICENSE" || echo "DIFF LICENSE"
```

`packages/core/tests/test_vendor_integration.py` 离线跑同样的校验（对照上表哈希），所以日常开发不需要联网。

## 取用范围：只有内核，没有 Prime 宿主

上游 `rlm/` 包有十余个 Python 文件（`repl` / `bash` / `factory` / `file_guard` / `harness` / `mcp` / `mcp_base` / `skill` / `_winjob` / `board` / `__init__` 等），外加 `machines/` 目录。本项目**只 vendor `repl.py`**。

上游的 `__init__.py` 会导入 bash 和 harness、装配 `bash`/`mcp`/`rlm.spawn` 等原生能力；本项目一个都不要——工具与权限边界由宿主和工作台提供。所以**两边都不放 `__init__.py`**：既避免了照抄上游那份，也正是 PEP 420 命名空间包成立的前提。

未取用且明确不需要的：`bash.py`、`board.py`、`factory.py`、`file_guard.py`、`harness.py`、`inbox_lifecycle.py`、`mcp.py`、`mcp_base.py`、`skill.py`、`_winjob.py`、`machines/`。

- `repl.py` 在文件开头 `from .factory import schedule_activity`，并在非引导 `execute` 与干净 `restore` 时 `from .factory import boot_arm_persisted_runs`：由 `packages/core/src/python_repl_core/compat/rlm/factory.py` 垫一个最小模块（`ACTIVITY_ACTIONS = ()`、`boot_arm_persisted_runs` 为空操作、`schedule_activity` 拒绝未知动作）。
- `repl.py` 在文件开头 `from . import file_guard`，并在启动、`runtime_bootstrap` 单元格与快照/恢复/退出刷盘路径调用 `file_guard.{install,enter_suppress,exit_suppress,suppress}`：由 `packages/core/src/python_repl_core/compat/rlm/file_guard.py` 提供空操作兼容垫片，避免为工作台已接管的文件规则安装全局 `sys.addaudithook`。
- `repl.py` 在处理 `bash_activity`、`mcp_status` 请求时才延迟导入 `rlm.bash.activity_request` 和 `rlm.mcp`，本宿主不发这两种请求，不垫。

## 补丁：没有。这个目录里只有上游文件

`vendor/prime/` **整个目录都是上游的**，一个字节没改。归属由目录决定：

```
packages/core/vendor/prime/                      ← 全部是上游 prime-agent 0.10.8 的文件，只读
packages/core/src/python_repl_core/compat/rlm/   ← 全部是我们自己的最小兼容垫片
```

`packages/core/tests/test_vendor_integration.py` 每次跑测试都会：① 用本文件记录的哈希校验上游文件没被改；② 断言 `vendor/prime/rlm/` 里**除了 `repl.md` 和 `repl.py` 什么都没有**。

### `repl.py` 依赖 `bash.py` / `factory.py` / `file_guard.py`，怎么做到不改它

`repl.py` 导入 `_kill_live_handles` 和 `_rehydrate_persistent_shells` 等内部模块。我们不 vendor 上游的 `bash.py`（它会把整个 Prime bash/`_winjob` 栈拖进来）。

解法是 **PEP 420 命名空间包**：两个目录下各有一个 `rlm/`，**都不含 `__init__.py`**，解释器把它们合并成同一个包。

```
PYTHONPATH = vendor/prime : python_repl_core/compat : ...

vendor/prime/rlm/repl.py                     →  rlm.repl        （上游）
python_repl_core/compat/rlm/bash.py          →  rlm.bash        （我们的）
python_repl_core/compat/rlm/factory.py       →  rlm.factory     （我们的）
python_repl_core/compat/rlm/file_guard.py    →  rlm.file_guard  （我们的）
```

于是 `import rlm.repl` 拿到上游那份，它内部的相对导入落到我们那份。**上游文件完全不用动。**

顺序有意义：`vendor/prime` 排在最前，所以我们的文件永远不可能遮蔽掉同名的上游模块。测试里有一条专门钉这件事。

### 验证

`python3 -m rlm.repl` 在没有 `prime-agent` 的环境里能启动、完成 protocol 3 握手、跨格保留变量、干净退出。`packages/core/tests/test_vendor_integration.py` 含真子进程协议往返。

## 运行环境约束

上游 `prime-agent-runtime/pyproject.toml` 声明 `requires-python = ">=3.11"`，本项目照用。默认用 uv 管理的 3.14：快照依赖的 `dill` 在 3.15 上存不了函数和类。

## 运行时改动与依赖上游模块的地方

vendor 文件不改，但 `python-repl` 在运行时依赖或包裹了上游模块里的内部符号，升级后要确认它们还在、签名与含义没变（`packages/core/tests/test_vendor_integration.py` 与 `idle.py` 校验这些契约）：

- `packages/core/src/python_repl_core/_prime_seam.py`：统一收口跨模块访问的私有符号（`_ALWAYS_SKIP`、`_RESTORE_SKIP`、`_error_event`、`_compile_cell`、`_list_names`、`_last_snapshot_target`、`_snapshot_state`），供 `bootstrap.py`、`manager.py`、`recovery_copies.py`、`snapshot_store.py` 使用。
- `packages/core/src/python_repl_core/snapshot_names.py`：包裹快照序列化与恢复链路（`_SNAPSHOT_MAGIC`、`_read_snapshot_records`、`_snapshot_unpickler`、`_safe_str`、`_snapshot_state`、`_restore_state`、`_revive_with_live_globals`、`_ALWAYS_SKIP`、`_RestoredFileStub`、`_last_snapshot_target`、`_list_names`）。
- `packages/core/src/python_repl_core/idle.py`：`_KERNEL_COROS` 忽略内核自身的 `_serve`、`_mcp_status_lane`、`_handle_request` 协程，避免误判空闲阻塞（由 `test_vendor_integration.py` 对 `repl.py` 的 `create_task` 做 AST 契约校验）。

## 升级策略

**默认冻结，不主动跟随上游版本。** 只有出现明确 bug、安全问题或确实需要的新能力，才做受控升级。

### 升级怎么做

1. 选定新的 tag，**解析成 commit**：`git rev-list -n 1 <tag>`。tag 会移动，记 commit。
2. 先看 diff，别直接覆盖：
   ```bash
   git diff 821925f705ce9f20ac8a9d5a0ff1ec834d89d01c..<新commit> -- prime-agent-runtime/src/rlm/repl.py
   ```
   重点看三处：wire 协议（`repl.md` 的 protocol 版本、事件字段）、`_current_cell` 与任务调度名（`_handle_request` 等）还在不在、`from .` 导入有没有新增符号。
   `repl.md` 不一定列全请求类型，要对照 `repl.py` 里 `_REQUIRED_FIELDS` 和文件开头的 `from . import`。
3. 覆盖 `vendor/prime/rlm/` 下的文件，**只覆盖，不编辑**。
4. 更新本文件：commit、所有固定链接、三个哈希。
5. 跑 `uv run --with pytest --with pytest-asyncio pytest -q`。`packages/core/tests/test_vendor_integration.py` 会立刻告诉你哈希对不对、vendor 目录有没有混进我们的文件、`rlm.repl` 的契约还成不成立。
6. 如果 `repl.py` 开始 import 兼容层里没有的符号，内核启动会 `ImportError` —— 这是故意的绊线，按需在 `packages/core/src/python_repl_core/compat/rlm/` 里补，**仍然不许改 vendor**。
