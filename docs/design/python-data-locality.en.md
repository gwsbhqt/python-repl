[中文](python-data-locality.md) | English

# Keep the Data in Python, Put the Evidence in the Conversation

Dump 10,000 JSONL log rows straight into an agent conversation and that single tool return consumes **1,976,098 UTF-16 code units (~494,025 estimated tokens)**. Follow up with “which service had the most errors?” and a stateless tool loop forces the model to either re-scan half a million tokens of noise or re-run the query against logs that may already have rotated.

Parse that same log inside a persistent Python kernel and return only the service counts plus three sample IDs: the conversation payload drops to **345 UTF-16 units (87 estimated tokens, -99.98%)**, while the complete `report` structure stays live in memory for follow-up questions.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="../assets/python-loop-dark.en.svg">
  <img alt="Traditional tool loop versus a persistent Python kernel with snapshot recovery" src="../assets/python-loop-light.en.svg">
</picture>

## Why Stateless `run_code` Breaks on Multi-Turn Work

Three execution models fit different shapes of work:

| Model | Best Fit | Failure Mode |
| --- | --- | --- |
| **Direct tool calls** | Reading a few config lines, single-file edits | Every filter or join burns a full model inference round |
| **Stateless PTC (`per-call`)** | Fixed, single-turn pipelines | Top-level variables vanish on return; follow-ups re-fetch or re-compute |
| **Persistent Python REPL** | Iterative investigation, multi-repo edits, late data fixes | Requires variable lifecycle, snapshot recovery, and per-cell lease isolation |

DSH's stock Node runtime defaults to `per-call` (a fresh process per invocation); its in-memory persistent options still wipe state when an agent is disposed or the host restarts. Conversely, swapping in the full Prime Agent harness bypasses DSH's tool catalog, approval prompts, and session transcript.

Both `dsh-python-repl` and `agy-python-repl` share [`python-repl-core`](../../python-repl-core/README.en.md)—wrapping Prime Agent `v0.10.3`'s `repl.py` kernel and snapshot serializer—behind each host's native entry point:

- **DSH (`dsh-python-repl`)**: Registers in DSH's `ptcRuntime` slot behind the stock `run_code` entry point, routing tool calls back through DSH's approval and dispatch pipeline.
- **Antigravity (`agy-python-repl`)**: Exposes a conversation-scoped kernel via MCP (`mcp_repl_py_run`), paired with a `PreToolUse` hook that redirects non-daemon shell commands into the kernel.

## One Run, Two Cells: A Real Execution Trace

Running against the live DSH bridge, Cell 1 executes the verification script once and uses `repl.require_complete` to verify zero exit and untruncated stdout before parsing:

```python
# Cell 1: Run once and keep the parsed report in memory
run = await bash("python3 benchmarks/run.py --check benchmarks/results.json", "Check fictional log benchmark")
report = json.loads(await repl.require_complete(await run))
counts = report["locality"]["result"]
counts["total_rows"], counts["error_rows"]
# -> (10000, 104)
```

Cell 2 answers a follow-up directly from `counts` with zero additional I/O:

```python
# Cell 2: Query the same in-memory object
counts["errors_by_service"], [row["seq"] for row in counts["first_error_samples"]]
# -> ({'catalog': 35, 'checkout': 35, 'search': 34}, [0, 97, 194])
```

Even when a tool delivers 1.2M characters or a cell ends on a 200,000-item list, the display budget sends only a bounded head/tail preview to the model (spilling the full text to host storage), while `len(_)` in the next cell still evaluates to `200000`.

## State Lifetime, Snapshots, and Per-Cell Authority

Keeping a Python namespace alive across turns introduces two failure modes: unbounded variable accumulation and stale async tasks borrowing permissions from later cells.

1. **Cell-aged eviction**: Variables age by unused user cells rather than wall-clock time—archived after 100 idle cells (auto-restored if referenced by name later) and evicted after 200. Expensive intermediates can be pinned with `repl.keep` and inspected via `repl.list` / `repl.describe`.
2. **1.5-second debounced snapshots**: After each successful cell, the host debounces a snapshot write (and flushes on orderly shutdown). A restarted kernel rebuilds its tools and skills before restoring serializable variables and functions; if restoration is partial, closing the kernel preserves the prior snapshot rather than overwriting it.
3. **Variables outlive a cell; tool grants do not**: [`LeaseRegistry`](../../archive/dsh-python-repl/src/lease.ts) keys every tool grant by `(runId, epoch)` and revokes it synchronously before the outer `run_code` promise resolves:

```ts
// dsh-python-repl/src/lease.ts: never fall back to "the current cell"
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

A leftover `asyncio` task from Cell 1 or a previous kernel `epoch` is rejected explicitly instead of riding Cell 2's bindings. Long-running work must use `repl.background`, which gets a tracked grant scoped to the originating cell and revoked on job completion.

## Empirical Gains & Honest Tradeoffs

Across 48-turn stateful evaluations (including forced process replacement after turn 9):

| Host | Pass Rate | Tool Calls / Steps | Token Impact | Cumulative Duration |
| --- | ---: | ---: | --- | ---: |
| **DSH (`round-002`)** | 42/48 → **48/48** | 374 → **357** requests | Output **-31.3%** · Input **-14.0%** | 1,337s → 1,493s (**+11.7%**) |
| **AGY (`round-001`)** | 48/48 → **48/48** | Calls **-49.1%** · Steps **-22.9%** | Cached **-44.3%** · Errors **-87.5%** | 1,175s → 1,651s (**+40.5%**) |

Where this design pays a cost or reaches its boundary:

- **Higher per-turn wall-clock latency**: Kernel startup, IPC, and snapshot serialization add real overhead (+11.7% on DSH, +40.5% on AGY). One-off file edits are faster with direct tool calls.
- **Exclusive `ptcRuntime` slot on DSH**: Enabling `dsh-python-repl` disables the stock Node PTC runtime and DSH's TypeScript-checked `workflow-ptc` entries; existing TypeScript PTC workflows still require the Node backend.
- **Persistence does not fix partial reads**: Storing a truncated read, single search page, or skipped-directory listing in a Python variable preserves only what arrived. Callers still need `repl.read_window` and pagination checks before computing totals.
- **Trusted Python execution**: The interpreter runs trusted code with direct host filesystem and network access; DSH approvals govern calls routed through the tool bridge, not arbitrary Python syscalls.

## Sources & Verification

- Components: [dsh-python-repl](../../archive/dsh-python-repl/README.en.md) · [agy-python-repl](../../agy-python-repl/README.en.md) · [python-repl-core](../../python-repl-core/README.en.md)
- Upstream kernel: [Prime Agent `v0.10.3` provenance](../../python-repl-core/vendor/PROVENANCE.md) · [compat layer](../../archive/dsh-python-repl/python/compat/README.md)
- Implementation: [runtime registration](../../archive/dsh-python-repl/src/index.ts) · [session coordinator](../../archive/dsh-python-repl/src/session.ts) · [per-cell leases](../../archive/dsh-python-repl/src/lease.ts) · [background grants](../../archive/dsh-python-repl/src/background-tools.ts)
- Tests & benchmarks: [result safety](../../archive/dsh-python-repl/test/result-safety.test.ts) · [output budget](../../archive/dsh-python-repl/test/output-budget.test.ts) · [leases](../../archive/dsh-python-repl/test/lease.test.ts) · [cancellation](../../archive/dsh-python-repl/test/cancel.test.ts) · [snapshots](../../archive/dsh-python-repl/test/kernel-snapshot.test.ts) · [10K-row benchmark](../../benchmarks/README.en.md)
