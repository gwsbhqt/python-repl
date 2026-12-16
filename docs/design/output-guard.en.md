[中文](output-guard.md) | English

# Bound Output Without Confusing a Preview with a Result

“Output” crosses three distinct boundaries in an agent runtime: a Python cell renders a preview, a model streams an answer or tool arguments, and a background monitor batches subprocess lines.

Applying a single “max characters” truncation rule to all three breaks silently in opposite ways. Clipping a **runaway model stream** at `max_tokens` disguises a broken generation loop as a valid final reply; truncating **cell output** without saving it first forces the model to re-run a side-effecting script just to read the tail.

This repository isolates the three boundaries into separate mechanisms:

| Boundary | Component | Default Limits & Action | What Shortening / Stopping Means |
| --- | --- | --- | --- |
| **Cell display** | [`dsh-python-repl`](../../archive/dsh-python-repl/README.en.md) | **8,000** est. tokens: **save first, then clip** (2/3 head + 1/3 tail) | Preview is short; full text is in spill storage and full object stays in Python |
| **Model stream** | [`dsh-guard`](../../archive/dsh-guard/README.en.md) | Repetition cycles / **2,000** blank chars / **50,000**-char tool args | Upstream stream closed immediately; attempt fails and retries at most **1×** |
| **Producer events** | [`dsh-monitor`](../../archive/dsh-monitor/README.en.md) | 200ms batches (≤50 lines / 32KB), **8,192**-byte line cap, **2,000**-line history | Line clipping is irreversible; restart gaps require producer-side replay |

## 1. Cell Display: Save Before Clipping (`output-budget.ts`)

[`boundCellOutput`](../../archive/dsh-python-repl/src/output-budget.ts) estimates cell log length deterministically (0.25 tokens per ASCII char, 1 token per non-ASCII code point; default budget 8,000). Its invariant is **save first, clip second**:

```ts
// dsh-python-repl/src/output-budget.ts
const saved = await save(joined)       // Persist to host spillStore first
if (saved === undefined) return [...logs]  // Never hide text we failed to save
const head = fit(joined, Math.floor((maxTokens * 2) / 3), false)
const tail = fit(joined, Math.floor(maxTokens / 3), true)
```

Only after `spillStore.saveText` succeeds does the cell return a 2/3-head + 1/3-tail preview along with the retrieval locator and an explicit instruction not to re-run the cell. A cell that accidentally evaluates to a 200,000-item list sends a short preview to the model while `len(_)` in the next cell still returns `200000`.

Because previews are short, source completeness travels as structured metadata in [`dsh_kernel.py`](../../archive/dsh-python-repl/python/dsh_kernel.py): `repl.require_complete` enforces clean exit status and `truncated=False` (even with `check_exit=False` for failed-command diagnostics), while `repl.read_window` checks contiguous line numbers and reports the next offset without falsely claiming byte-level completeness.

## 2. Model Stream Guard: Abort Runaway Attempts Instead of Shipping Partial Garbage

When a model loops on the same sentence, streams thousands of whitespace escapes, or emits a 60KB broken tool argument block, hitting `max_tokens` wastes budget and pollutes session history. [`dsh-guard`](../../archive/dsh-guard/src/guard.ts) inspects chunks live on `llm/stream`:

- **Cycle detection ([`detector.ts`](../../archive/dsh-guard/src/detector.ts))**: Normalizes whitespace and Markdown emphasis over a **1,000-char window**, triggering on **4–160** char cycles repeated **≥ 8×** covering **≥ 64 chars**. Units with no letters (numeric tables, Markdown dividers) are exempt, and tool arguments skip repetition checks so legitimate repetitive code passes.
- **Blank runs & oversized arguments**: Aborts at **2,000 consecutive whitespace characters** (tracking JSON `\n`/`\t`/`\r` escapes across chunks) or any tool argument block exceeding **50,000 characters**.
- **Clean retry isolation**: Triggering closes the upstream async iterator immediately. With automatic retry enabled, [`index.ts`](../../archive/dsh-guard/src/index.ts) injects a corrective notice and retries at most once per `(agent, turn, step)`. [`session.test.ts`](../../archive/dsh-guard/test/session.test.ts) verifies against a real DSH Session that the aborted runaway fragment never enters derived conversation history.

## 3. Event Streams: Split `stderr` and Disclaim Durable Queuing

[`dsh-monitor`](../../archive/dsh-monitor/src/index.ts) decodes UTF-8 across chunk boundaries, keeps `stdout` (delivery queue) separate from `stderr` (diagnostics and separate log), batches every **200 ms** (up to **50 lines** or a **32,768-byte** target), caps individual lines at **8,192 bytes** before queuing/history, and keeps **2,000 lines** in recent history.

Crucially, `dsh-monitor` is a live process listener, **not** a durable event queue: lines truncated past 8,192 bytes cannot be recovered from history, and events emitted while the monitor restarts are lost unless the upstream producer exposes a replay cursor.

## Tradeoffs & Boundaries

- **Syntactic loops, not semantic accuracy**: `dsh-guard` stops repetitive loops and whitespace floods; it cannot detect plausible-sounding hallucinations or paraphrased semantic loops.
- **2/3 head + 1/3 tail is a heuristic**: The split keeps command setup and trailing stack traces visible, not an empirically tuned optimum across all workloads; full inspection always means reading the spill file or slicing in Python.
- **Independent components**: `dsh-monitor`, `dsh-guard`, and `dsh-python-repl` share no runtime coupling and can be enabled independently per host profile.

## Sources & Verification

- Component docs: [dsh-python-repl](../../archive/dsh-python-repl/README.en.md) · [dsh-guard](../../archive/dsh-guard/README.en.md) · [dsh-monitor](../../archive/dsh-monitor/README.en.md)
- Implementation: [output budget](../../archive/dsh-python-repl/src/output-budget.ts) · [Python completeness helpers](../../archive/dsh-python-repl/python/dsh_kernel.py) · [detectors](../../archive/dsh-guard/src/detector.ts) · [stream guard](../../archive/dsh-guard/src/guard.ts) · [event monitor](../../archive/dsh-monitor/src/index.ts)
- Tests & benchmarks: [output-budget tests](../../archive/dsh-python-repl/test/output-budget.test.ts) · [result-safety tests](../../archive/dsh-python-repl/test/result-safety.test.ts) · [guard tests](../../archive/dsh-guard/test/guard.test.ts) · [session tests](../../archive/dsh-guard/test/session.test.ts) · [benchmark data](../../benchmarks/results.json)
