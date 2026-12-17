[中文](output-guard.md) | English

# Bound Output Without Confusing a Preview with a Result

“Output” crosses three distinct boundaries in an agent runtime: a Python cell renders a preview, a model streams an answer or tool arguments, and a background monitor batches subprocess lines.

Applying a single “max characters” truncation rule to all three breaks silently in opposite ways. Clipping a **runaway model stream** at `max_tokens` disguises a broken generation loop as a valid final reply; truncating **cell output** without saving it first forces the model to re-run a side-effecting script just to read the tail.

This repository isolates the three boundaries into separate mechanisms:

| Boundary | Component | Default Limits & Action | What Shortening / Stopping Means |
| --- | --- | --- | --- |
| **Cell display** | [`python-repl`](../../packages/runtime/README.md) / [`output_budget.py`](../../packages/core/src/python_repl_core/output_budget.py) | **8,000** est. tokens: **save first, then clip** (2/3 head + 1/3 tail) | Preview is short; full text is in spill storage and full object stays in Python |
| **Model stream** | Host stream guard (archived stream-guard pattern) | Repetition cycles / **2,000** blank chars / **50,000**-char tool args | Upstream stream closed immediately; attempt fails and retries at most **1×** |
| **Producer events** | Host event monitor (archived monitor pattern) | 200ms batches (≤50 lines / 32KB), **8,192**-byte line cap, **2,000**-line history | Line clipping is irreversible; restart gaps require producer-side replay |

## 1. Cell Display: Save Before Clipping (`output_budget.py`)

[`output_budget.py`](../../packages/core/src/python_repl_core/output_budget.py) and [`manager_output.py`](../../packages/runtime/src/python_repl/manager_output.py) estimate cell log length deterministically (0.25 tokens per ASCII char, 1 token per non-ASCII code point; default budget 8,000). The invariant is **save first, clip second**:

```python
# Conceptual invariant: persist full output before emitting a 2/3-head + 1/3-tail preview
saved = save_overflow(joined)
if saved is None:
    return joined  # Never hide text we failed to persist
preview = head_tail_clip(joined, max_tokens=8000)
```

Only after the overflow file is durably written does the cell return a 2/3-head + 1/3-tail preview along with the retrieval locator and an explicit instruction not to re-run the cell. A cell that accidentally evaluates to a 200,000-item list sends a short preview to the model while `len(_)` in the next cell still returns `200000`.

Because previews are short, source completeness travels as structured metadata in [`bootstrap.py`](../../packages/runtime/src/python_repl/bootstrap.py): `repl.require_complete` enforces clean exit status and `truncated=False` (even with `check_exit=False` for failed-command diagnostics), preventing truncated output from being mistaken for complete data.

## 2. Model Stream Guard: Abort Runaway Attempts Instead of Shipping Partial Garbage

When a model loops on the same sentence, streams thousands of whitespace escapes, or emits a 60KB broken tool argument block, hitting `max_tokens` wastes budget and pollutes session history. A host-side stream guard inspects chunks live during generation:

- **Cycle detection**: Normalizes whitespace and Markdown emphasis over a **1,000-char window**, triggering on **4–160** char cycles repeated **≥ 8×** covering **≥ 64 chars**. Units with no letters (numeric tables, Markdown dividers) are exempt, and tool arguments skip repetition checks so legitimate repetitive code passes.
- **Blank runs & oversized arguments**: Aborts at **2,000 consecutive whitespace characters** (tracking JSON `\n`/`\t`/`\r` escapes across chunks) or any tool argument block exceeding **50,000 characters**.
- **Clean retry isolation**: Triggering closes the upstream async iterator immediately. With automatic retry enabled, the host injects a corrective notice and retries at most once per `(agent, turn, step)` without committing the aborted fragment to conversation history.

## 3. Event Streams: Split `stderr` and Disclaim Durable Queuing

A host-side process monitor decodes UTF-8 across chunk boundaries, keeps `stdout` (delivery queue) separate from `stderr` (diagnostics and separate log), batches every **200 ms** (up to **50 lines** or a **32,768-byte** target), caps individual lines at **8,192 bytes** before queuing/history, and keeps **2,000 lines** in recent history.

Crucially, such a monitor is a live process listener, **not** a durable event queue: lines truncated past 8,192 bytes cannot be recovered from history, and events emitted while the monitor restarts are lost unless the upstream producer exposes a replay cursor.

## Tradeoffs & Boundaries

- **Syntactic loops, not semantic accuracy**: A stream guard stops repetitive loops and whitespace floods; it cannot detect plausible-sounding hallucinations or paraphrased semantic loops.
- **2/3 head + 1/3 tail is a heuristic**: The split keeps command setup and trailing stack traces visible, not an empirically tuned optimum across all workloads; full inspection always means reading the spill file or slicing in Python.
- **Independent layers**: `python-repl` implements Layer 1 (cell output budgets and overflow persistence) directly; Layers 2 and 3 are complementary host-side boundaries.

## Sources & Verification

- Component docs: [python-repl-core](../../packages/core/README.md) · [python-repl](../../packages/runtime/README.md) · [AGY adapter](../adapters/agy.md)
- Implementation: [output budget](../../packages/core/src/python_repl_core/output_budget.py) · [host overflow persistence](../../packages/runtime/src/python_repl/manager_output.py) · [completeness helper `repl.require_complete`](../../packages/runtime/src/python_repl/bootstrap.py)
- Tests & benchmarks: [host output tests](../../packages/runtime/tests/test_host_output.py) · [builtin tool tests](../../packages/runtime/tests/test_builtin_tools.py) · [benchmarks](../../benchmarks/README.md)
