"""Output budgeting, spill capture, and receipt formatting for KernelManager."""

from __future__ import annotations

import io
import json
import tokenize
from pathlib import Path
from typing import Any

from python_repl_core.kernel_client import CellResult
from python_repl_core.output_budget import bound_text

from .display import OVERFLOW_TEXT_BYTES, SUMMARY_BYTES, render_run_code, summarize_restored_names

# Keep inline tool replies compact so large file dumps stay local instead of inflating chat cache.
_HOST_TEXT_BYTES = 8 * 1024


def _compact_cell_hint(code: str) -> str | None:
    comments = 0
    try:
        for tok in tokenize.generate_tokens(io.StringIO(code).readline):
            if tok.type == tokenize.COMMENT:
                comments += 1
    except (tokenize.TokenError, IndentationError):
        return None
    lines = code.splitlines()
    blank_lines = sum(1 for line in lines if not line.strip())
    if comments >= 1 or blank_lines >= 2 or (blank_lines >= 1 and len(lines) < 20):
        return "Style: omit # comments and blank lines in run cells."
    return None


def _json_text(value: Any, *, indent: int | None = None) -> str:
    if indent is None:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return json.dumps(value, ensure_ascii=False, indent=indent)


def _json_bytes(value: Any) -> int:
    return len(_json_text(value).encode("utf-8", errors="replace"))


def _fits_output(receipt: dict[str, Any], text_budget: int, json_budget: int | None = None) -> bool:
    j_budget = text_budget if json_budget is None else json_budget
    return (
        _json_bytes(receipt) <= j_budget
        and len(render_run_code(receipt).encode("utf-8", errors="replace")) <= text_budget
    )


def _summarize_clean_restore(report: Any) -> dict[str, Any] | None:
    if not isinstance(report, dict) or report.get("status") != "ok" or report.get("restored") is not True:
        return None
    ordinary = {"status", "restored", "restored_names", "saved_names", "timestamp", "snapshot_path"}
    if any(value for key, value in report.items() if key not in ordinary):
        return None
    names, saved = report.get("restored_names"), report.get("saved_names")
    if not isinstance(names, list) or not isinstance(saved, list) or len(names) != len(saved):
        return None
    if not all(isinstance(name, str) for group in (names, saved) for name in group):
        return None
    if names != saved and sorted(names) != sorted(saved):
        return None
    summary = {k: v for k, v in report.items() if k not in {"restored_names", "saved_names"}}
    return summary | summarize_restored_names(names)


def _output_receipt(
    metadata: dict[str, Any], res: CellResult, directory: Path, max_chars: int
) -> dict[str, Any]:
    channels = {name: text for name, text in (
        ("stdout", res.stdout), ("stderr", res.stderr), ("result", res.result)
    ) if text is not None and (text or name == "result")}
    limits = {"stdout": max_chars, "stderr": max(4000, max_chars // 2), "result": max_chars}
    raw = metadata | channels
    large_output = sum(map(len, channels.values())) > _HOST_TEXT_BYTES
    large_metadata = _json_bytes(metadata) > SUMMARY_BYTES
    over_budget = large_output or large_metadata or not _fits_output(raw, _HOST_TEXT_BYTES)
    if over_budget and (summary := _summarize_clean_restore(metadata.get("restored"))) is not None:
        metadata = {**metadata, "restored": summary}
        raw = metadata | channels
        large_metadata = _json_bytes(metadata) > SUMMARY_BYTES
        over_budget = large_output or large_metadata or not _fits_output(raw, _HOST_TEXT_BYTES)
    if not over_budget and not any(0 < limits[name] < len(text) for name, text in channels.items()):
        return raw

    captures: dict[str, tuple[str, str]] = {}
    if _json_bytes(metadata) > SUMMARY_BYTES // 2:
        captures["details"] = ("json", _json_text(metadata, indent=2))
        metadata = metadata.copy()
        for key, value in metadata.items():
            if key in {"snapshot_skipped_example", "snapshot_manifest"}:
                continue  # The bounded example and the usable manifest path belong in the inline receipt.
            if isinstance(value, dict):
                # Keep the error or restore outcome inline. The capture retains full diagnostics.
                compact = {
                    field: bound_text(item, max_chars=320).text if isinstance(item, str) else item
                    for field, item in value.items()
                    if field in {"ename", "evalue", "status", "restored", "reason", "shadowed_bindings", "binding_warning", "copy_scope_warning"}
                }
                if key == "error" and isinstance(tb := value.get("traceback"), list) and tb:
                    tb_lines = [ln for ln in "".join(str(item) for item in tb).splitlines() if ln.strip()]
                    if tb_lines:
                        compact["traceback"] = [ln if len(ln) <= 220 else ln[:219] + "…" for ln in tb_lines[-10:]]
                metadata[key] = compact
                if key == "restored" and isinstance(names := value.get("restored_names"), list):
                    metadata[key].update(summarize_restored_names(names))
            elif isinstance(value, str):
                metadata[key] = bound_text(value, max_chars=320).text
        metadata["details_truncated"] = True

    saved: dict[str, str] = {}
    errors: dict[str, str] = {}

    def _capture_path(name: str, extension: str) -> Path:
        return directory / f"{res.cell_id}_{name}.{extension}"

    def _spill(name: str, extension: str, text: str) -> None:
        if name in saved or name in errors:
            return
        path = _capture_path(name, extension)
        try:
            directory.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            errors[name] = bound_text(str(exc), max_chars=320).text
        else:
            saved[name] = str(path)

    for name, (extension, text) in captures.items():
        _spill(name, extension, text)

    def _build_receipt(cap_val: int, *, simulate: bool) -> tuple[dict[str, Any], list[tuple[str, str]]]:
        previews: dict[str, str] = {}
        needed_spills: list[tuple[str, str]] = []
        sim_files: list[str] = list(saved.values())
        for name, text in channels.items():
            limit = min(cap_val, limits[name]) if limits[name] > 0 else cap_val
            preview = bound_text(text, max_chars=limit)
            previews[name] = preview.text
            if preview.truncated:
                needed_spills.append((name, text))
                if simulate and name not in saved and name not in errors:
                    sim_files.append(str(_capture_path(name, "txt")))

        header: dict[str, Any] = {}
        files = sim_files if simulate else list(saved.values())
        if files:
            if _json_bytes(files) <= SUMMARY_BYTES - 1024:
                header["overflow_files"] = files
            else:
                header["overflow_index"] = {"directory": str(directory), "files": [Path(f).name for f in files]}
        if errors:
            header["overflow_errors"] = errors
        header.update(metadata)
        header["truncated"] = True
        if metadata.get("details_truncated"):
            header["output_truncated"] = bool(needed_spills)
        if any(name == "result" for name, _ in needed_spills) and (simulate or "result" in saved):
            header["output_note"] = "The captured result contains the kernel's display text, which may itself be truncated."
        return header | previews, needed_spills

    def _fits_overflow(candidate: dict[str, Any]) -> bool:
        return _fits_output(candidate, OVERFLOW_TEXT_BYTES)

    def _find_cap(high: int) -> int:
        lo, hi = 1, max(1, high)
        best = 1
        while lo <= hi:
            mid = (lo + hi) // 2
            candidate, _ = _build_receipt(mid, simulate=True)
            if _fits_overflow(candidate):
                best = mid
                lo = mid + 1
            else:
                hi = mid - 1
        return best

    cap = _find_cap(OVERFLOW_TEXT_BYTES)
    while True:
        receipt, needed_spills = _build_receipt(cap, simulate=False)
        newly_spilled = False
        for name, text in needed_spills:
            if name not in saved and name not in errors:
                _spill(name, "txt", text)
                newly_spilled = True
        if newly_spilled:
            receipt, needed_spills = _build_receipt(cap, simulate=False)
        if _fits_overflow(receipt) or cap <= 1:
            return receipt
        cap = _find_cap(cap - 1)
