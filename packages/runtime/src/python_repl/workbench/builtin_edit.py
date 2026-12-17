"""Single-file and multi-file atomic edit primitives with mismatch diagnostics."""

from __future__ import annotations

import asyncio
import difflib
import hashlib
import os
import re
from pathlib import Path
from typing import Any, BinaryIO

from .builtin_fs import _mutate_file, _replace_contents, _resolve_path
from .builtin_results import (
    ToolCallError,
    _EDIT_MAX_BYTES,
    _EditManyResult,
    _EditResult,
    _NestedResult,
    _READ_FAST_PATH_BYTES,
    _ToolResult,
    _bt_attr,
    _wrap_nested,
)
from .file_guard import FileStamp, FileStampTracker


def _validate_edit_hunks(
    raw_edits: list[dict[str, Any]],
    *,
    tool_name: str = "edit",
    accept_short_keys: bool = False,
) -> list[dict[str, Any]]:
    allowed = {"old_string", "new_string", "replace_all"}
    if accept_short_keys:
        allowed = allowed | {"old", "new"}
    normalized: list[dict[str, Any]] = []
    for i, change in enumerate(raw_edits):
        if not isinstance(change, dict):
            raise ToolCallError(tool_name, f"change {i + 1} must be a dict")
        if bad := sorted(set(change) - allowed):
            raise ToolCallError(
                tool_name,
                f"change {i + 1} has unsupported fields ({', '.join(bad)}); expected {{old_string, new_string[, replace_all]}}",
            )
        if accept_short_keys:
            if "old" in change and "old_string" in change:
                raise ToolCallError(tool_name, f"change {i + 1} got both 'old' and 'old_string'")
            if "new" in change and "new_string" in change:
                raise ToolCallError(tool_name, f"change {i + 1} got both 'new' and 'new_string'")
            old_val = change.get("old_string", change.get("old"))
            new_val = change.get("new_string", change.get("new"))
        else:
            old_val = change.get("old_string")
            new_val = change.get("new_string")
        if not isinstance(old_val, str) or not isinstance(new_val, str):
            raise ToolCallError(tool_name, f"change {i + 1} old_string and new_string must both be strings")
        if not old_val:
            raise ToolCallError(tool_name, f"change {i + 1} old_string must not be empty")
        if "replace_all" in change and type(change["replace_all"]) is not bool:
            raise ToolCallError(tool_name, f"change {i + 1} replace_all must be a bool")
        if old_val == new_val:
            raise ToolCallError(tool_name, f"change {i + 1} old_string and new_string are identical")
        if "\x00" in new_val:
            raise ToolCallError(tool_name, f"change {i + 1} new_string contains a NUL byte")
        normalized.append({
            "old_string": old_val,
            "new_string": new_val,
            "replace_all": change.get("replace_all", False),
        })
    return normalized


def _read_editable_text(raw_bytes: bytes, target: Path, *, tool_name: str = "edit") -> str:
    if len(raw_bytes) > _EDIT_MAX_BYTES:
        raise ToolCallError(tool_name, f"File exceeds edit limit ({_EDIT_MAX_BYTES} bytes): {target}")
    if b"\x00" in raw_bytes:
        raise ToolCallError(tool_name, f"Cannot edit binary file: {target}")
    try:
        return raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ToolCallError(tool_name, f"File is not valid UTF-8 ({target}): {exc}") from None


def _compile_hunk_pattern(needle: str, *, explicit: bool) -> re.Pattern[str]:
    if explicit:
        # A literal LF must not match the second byte of a CRLF.
        return re.compile(r"(?<!\r)\n".join(re.escape(part) for part in re.split(r"(?<!\r)\n", needle)))
    return re.compile(r"\r?\n".join(re.escape(part) for part in needle.split("\n")))


def _clip_snippet(line: str, limit: int = 80) -> str:
    return line if len(line) <= limit else line[: limit - 1] + "…"


def _first_line_diff_hint(file_lines: list[str], start_idx: int, old_lines: list[str]) -> str:
    for offset, expected in enumerate(old_lines):
        if start_idx + offset >= len(file_lines):
            break
        actual = file_lines[start_idx + offset]
        if actual != expected:
            line_no = start_idx + offset + 1
            return (
                f"first diff at L{line_no}: file has {_clip_snippet(actual)!r} "
                f"vs old_string {_clip_snippet(expected)!r}"
            )
    return ""


def _diagnose_edit_mismatch(
    text: str,
    old: str,
    new: str,
    target: Path,
    *,
    count: int,
    pattern: re.Pattern[str],
    explicit: bool,
) -> str:
    if count > 1:
        line_nums = [text.count("\n", 0, m.start()) + 1 for m in pattern.finditer(text)]
        shown = ", ".join(str(n) for n in line_nums[:6])
        if len(line_nums) > 6:
            shown += f", ... ({len(line_nums)} total)"
        return (
            f"matches {count} places in {target} (lines {shown}); "
            "add surrounding context from one of those lines or set replace_all=True"
        )

    file_lines = text.splitlines()
    if not file_lines:
        return f"was not found in {target} (file is empty)"

    # 1. Check if new_string is already present (common retry/re-apply mistake).
    if len(new) >= 8 or "\n" in new:
        new_pat = _compile_hunk_pattern(new, explicit=explicit)
        if m_new := new_pat.search(text):
            s_line = text.count("\n", 0, m_new.start()) + 1
            e_line = text.count("\n", 0, m_new.end()) + 1
            return (
                f"was not found in {target}, but new_string already appears at "
                f"lines {s_line}-{e_line} (edit may already be applied)"
            )

    old_lines = old.splitlines() or [old]
    old_stripped = [ln.strip() for ln in old_lines]
    file_stripped = [ln.strip() for ln in file_lines]
    win_len = len(old_lines)

    # 2. Exact stripped-line match (indentation / trailing whitespace mismatch).
    if any(old_stripped) and len(file_stripped) >= win_len:
        for idx in range(len(file_stripped) - win_len + 1):
            if file_stripped[idx : idx + win_len] == old_stripped:
                start_l, end_l = idx + 1, idx + win_len
                win_start = max(1, start_l - 3)
                win_limit = max(10, win_len + 6)
                diff_hint = _first_line_diff_hint(file_lines, idx, old_lines)
                detail = f" ({diff_hint})" if diff_hint else ""
                return (
                    f"was not found in {target}; whitespace/indentation mismatch at "
                    f"lines {start_l}-{end_l}{detail}. "
                    f"Re-read with: await read({str(target)!r}, offset={win_start}, limit={win_limit})"
                )

    # 3. Near-miss sliding window using anchor lines (or full scan for small files).
    candidates: set[int] = set()
    anchors = sorted(
        ((i, ln.strip()) for i, ln in enumerate(old_lines) if ln.strip()),
        key=lambda item: len(item[1]),
        reverse=True,
    )[:5]
    for offset, anchor in anchors:
        for f_idx, f_stripped in enumerate(file_stripped):
            if f_stripped == anchor or (len(anchor) >= 12 and anchor in f_stripped):
                cand = max(0, min(f_idx - offset, max(0, len(file_lines) - win_len)))
                candidates.add(cand)
    if not candidates and len(file_lines) <= 400:
        candidates = set(range(max(1, len(file_lines) - win_len + 1)))

    old_norm = "\n".join(old_stripped)
    best_ratio = 0.0
    best_idx = -1
    for cand in sorted(candidates):
        cand_slice = file_stripped[cand : cand + win_len]
        if not cand_slice:
            continue
        ratio = difflib.SequenceMatcher(None, old_norm, "\n".join(cand_slice)).ratio()
        if ratio > best_ratio:
            best_ratio = ratio
            best_idx = cand

    if best_idx >= 0 and best_ratio >= 0.55:
        start_l = best_idx + 1
        end_l = min(len(file_lines), best_idx + win_len)
        win_start = max(1, start_l - 3)
        win_limit = max(10, win_len + 6)
        diff_hint = _first_line_diff_hint(file_lines, best_idx, old_lines)
        detail = f"; {diff_hint}" if diff_hint else ""
        return (
            f"was not found in {target}; closest match at lines {start_l}-{end_l} "
            f"({int(best_ratio * 100)}% similar{detail}). "
            f"Re-read with: await read({str(target)!r}, offset={win_start}, limit={win_limit})"
        )

    return (
        f"was not found in {target} ({len(file_lines)} lines); "
        f"verify current contents with await grep(..., {str(target.parent)!r}) or await read({str(target)!r})"
    )


def _apply_edit_hunks(
    original: str,
    edits: list[dict[str, Any]],
    target: Path,
    *,
    tool_name: str = "edit",
) -> tuple[str, list[dict[str, Any]]]:
    text = original
    first_break = re.search(r"\r?\n", text)
    default_ending = first_break[0] if first_break else "\n"
    results = []
    for i, change in enumerate(edits, 1):
        old, new = change["old_string"], change["new_string"]
        explicit = "\r\n" in old or "\r\n" in new
        pattern = _compile_hunk_pattern(old, explicit=explicit)

        def replacement(match: re.Match[str]) -> str:
            if explicit:
                return new
            ending = re.search(r"\r?\n", match[0]) if "\n" in new else None
            return new.replace("\n", ending[0] if ending else default_ending)

        updated, count = pattern.subn(replacement, text)
        if not count or (count > 1 and not change.get("replace_all")):
            reason = _diagnose_edit_mismatch(
                text, old, new, target, count=count, pattern=pattern, explicit=explicit
            )
            raise ToolCallError(
                tool_name,
                f"batch rejected (no change was applied): change {i} of {len(edits)} old_string {reason}",
            )
        results.append({"path": str(target), "before": text, "after": updated, "replacements": count})
        text = updated
    return text, results


async def _edit_impl(
    payload: dict[str, Any],
    *,
    file_guard: FileStampTracker | None = None,
) -> _ToolResult:
    target = _resolve_path(payload.get("file_path"), "edit")
    if target.is_dir():
        raise ToolCallError("edit", f"Path is a directory: {target}")
    force = payload.get("force", False)
    if type(force) is not bool:
        raise ToolCallError("edit", "force must be a bool")

    raw_edits = payload.get("edits")
    if (
        raw_edits is None
        and isinstance(payload.get("old_string"), (list, tuple))
        and "new_string" not in payload
        and "replace_all" not in payload
    ):
        raw_edits = list(payload["old_string"])
        payload = {k: v for k, v in payload.items() if k != "old_string"}
    if raw_edits is None:
        old_s = payload.get("old_string")
        new_s = payload.get("new_string")
        replace_all = payload.get("replace_all", False)
        if type(replace_all) is not bool:
            raise ToolCallError("edit", "replace_all must be a bool")
        edits = _validate_edit_hunks([{"old_string": old_s, "new_string": new_s, "replace_all": replace_all}])
    else:
        if {"old_string", "new_string", "replace_all"}.intersection(payload):
            raise ToolCallError("edit", "edits cannot be combined with single-edit arguments")
        if not isinstance(raw_edits, list) or not raw_edits or not all(isinstance(e, dict) for e in raw_edits):
            raise ToolCallError("edit", "edits must be a non-empty list of {old_string, new_string[, replace_all]}")
        edits = _validate_edit_hunks(raw_edits, accept_short_keys=True)

    mutate = _bt_attr("_mutate_file", _mutate_file)

    def _apply(stream: BinaryIO, _created: bool) -> _ToolResult:
        raw_bytes = stream.read(_EDIT_MAX_BYTES + 1)
        if file_guard is not None:
            file_guard.check_fd(
                target,
                stream.fileno(),
                tool="edit",
                force=force,
                current_bytes=raw_bytes if len(raw_bytes) <= _EDIT_MAX_BYTES else None,
            )
        original = _read_editable_text(raw_bytes, target)
        text, results = _apply_edit_hunks(original, edits, target)
        encoded = text.encode("utf-8")
        _replace_contents(stream, encoded)
        stream.flush()
        if file_guard is not None:
            sha = hashlib.sha256(encoded).hexdigest() if len(encoded) <= _READ_FAST_PATH_BYTES else None
            file_guard.record_fd(target, stream.fileno(), sha256=sha)
        result = _EditResult(applied=len(results), results=_wrap_nested(results))
        if raw_edits is None:
            result.update(results[0])
        return result

    return await mutate(target, "edit", _apply)


def _normalize_hunk_entry(entry: Any, idx: int) -> dict[str, Any]:
    if isinstance(entry, dict):
        return _validate_edit_hunks([entry], tool_name="edit_many", accept_short_keys=True)[0]
    if isinstance(entry, tuple) and len(entry) in (2, 3):
        hunk: dict[str, Any] = {"old_string": entry[0], "new_string": entry[1]}
        if len(entry) == 3:
            hunk["replace_all"] = entry[2]
        return _validate_edit_hunks([hunk], tool_name="edit_many")[0]
    raise ToolCallError("edit_many", f"entry {idx} must be a {{old_string, new_string[, replace_all]}} dict or (old, new[, replace_all]) tuple")


def _normalize_edit_many_groups(edits: Any) -> list[tuple[str, list[dict[str, Any]]]]:
    """Normalize dict or sequence edit specs into [(raw_path, [hunks...]), ...] preserving order."""
    raw_pairs: list[tuple[str, list[dict[str, Any]]]] = []
    if isinstance(edits, dict):
        if not edits:
            raise ToolCallError("edit_many", "edits must not be empty")
        for idx, (raw_path, spec) in enumerate(edits.items(), 1):
            path_str = os.fspath(raw_path) if isinstance(raw_path, os.PathLike) else raw_path
            if not isinstance(path_str, str) or not path_str.strip():
                raise ToolCallError("edit_many", f"entry {idx} path must be a non-empty string")
            if isinstance(spec, list):
                if not spec:
                    raise ToolCallError("edit_many", f"edits for {path_str!r} must not be empty")
                hunks = [_normalize_hunk_entry(item, j) for j, item in enumerate(spec, 1)]
            elif isinstance(spec, (dict, tuple)):
                hunks = [_normalize_hunk_entry(spec, idx)]
            else:
                raise ToolCallError("edit_many", f"edits for {path_str!r} must be a list of hunks, dict, or tuple")
            raw_pairs.append((path_str, hunks))
    elif isinstance(edits, (list, tuple)):
        if not edits:
            raise ToolCallError("edit_many", "edits must not be empty")
        for idx, item in enumerate(edits, 1):
            if isinstance(item, tuple) and len(item) in (3, 4):
                path_str = os.fspath(item[0]) if isinstance(item[0], os.PathLike) else item[0]
                if not isinstance(path_str, str) or not path_str.strip():
                    raise ToolCallError("edit_many", f"entry {idx} path must be a non-empty string")
                hunk = _normalize_hunk_entry(item[1:], idx)
                raw_pairs.append((path_str, [hunk]))
            elif isinstance(item, dict):
                if "path" in item and "file_path" in item:
                    raise ToolCallError("edit_many", f"entry {idx} got both 'path' and 'file_path'")
                raw_path = item.get("file_path", item.get("path"))
                path_str = os.fspath(raw_path) if isinstance(raw_path, os.PathLike) else raw_path
                if not isinstance(path_str, str) or not path_str.strip():
                    raise ToolCallError("edit_many", f"entry {idx} requires a non-empty 'path' or 'file_path'")
                rest = {k: v for k, v in item.items() if k not in ("path", "file_path")}
                if "edits" in rest:
                    if set(rest) != {"edits"}:
                        raise ToolCallError("edit_many", f"entry {idx} 'edits' cannot be combined with single-edit fields")
                    sub = rest["edits"]
                    if not isinstance(sub, list) or not sub:
                        raise ToolCallError("edit_many", f"entry {idx} 'edits' must be a non-empty list")
                    hunks = [_normalize_hunk_entry(h, j) for j, h in enumerate(sub, 1)]
                else:
                    hunks = [_normalize_hunk_entry(rest, idx)]
                raw_pairs.append((path_str, hunks))
            else:
                raise ToolCallError(
                    "edit_many",
                    f"entry {idx} must be a dict {{path, old_string, new_string[, replace_all]}} or (path, old, new[, replace_all]) tuple",
                )
    else:
        raise ToolCallError("edit_many", "edits must be a non-empty list of edit specs or a {path: edits} dict")

    # Group hunks targeting the same resolved path in first-seen order.
    grouped: dict[str, tuple[str, list[dict[str, Any]]]] = {}
    for raw_path, hunks in raw_pairs:
        try:
            key = str(Path(raw_path).expanduser().resolve())
        except (OSError, RuntimeError, ValueError):
            key = raw_path
        if key in grouped:
            grouped[key][1].extend(hunks)
        else:
            grouped[key] = (raw_path, list(hunks))
    return list(grouped.values())


async def edit_many_impl(
    edits: Any,
    *,
    best_effort: bool = False,
    force: bool = False,
    file_guard: FileStampTracker | None = None,
) -> _EditManyResult:
    """Validate and apply multi-file edits atomically (all-or-nothing unless best_effort=True)."""
    if type(best_effort) is not bool:
        raise ToolCallError("edit_many", "best_effort must be a bool")
    if type(force) is not bool:
        raise ToolCallError("edit_many", "force must be a bool")
    groups = _normalize_edit_many_groups(edits)
    mutate = _bt_attr("_mutate_file", _mutate_file)

    # Phase 1: pre-flight dry-run validation across every target file before touching disk.
    def _preflight() -> tuple[list[tuple[str, Path, list[dict[str, Any]], FileStamp | None]], dict[str, str]]:
        ready: list[tuple[str, Path, list[dict[str, Any]], FileStamp | None]] = []
        errs: dict[str, str] = {}
        for display_path, hunks in groups:
            try:
                target = _resolve_path(display_path, "edit_many")
                if target.is_dir():
                    raise ToolCallError("edit_many", f"Path is a directory: {target}")
                if not os.access(target, os.W_OK):
                    raise ToolCallError("edit_many", f"File is not writable: {target}")
                with target.open("rb") as src:
                    st = os.fstat(src.fileno())
                    raw_bytes = src.read(_EDIT_MAX_BYTES + 1)
                if file_guard is not None:
                    file_guard.check_stat(
                        target,
                        st,
                        tool="edit_many",
                        force=force,
                        current_bytes=raw_bytes if len(raw_bytes) <= _EDIT_MAX_BYTES else None,
                    )
                original = _read_editable_text(raw_bytes, target, tool_name="edit_many")
                _apply_edit_hunks(original, hunks, target, tool_name="edit_many")
                baseline = (
                    FileStampTracker.from_stat(
                        st,
                        sha256=hashlib.sha256(raw_bytes).hexdigest() if len(raw_bytes) <= _READ_FAST_PATH_BYTES else None,
                    )
                    if file_guard is not None
                    else None
                )
            except ToolCallError as exc:
                errs[display_path] = str(exc)
            except OSError as exc:
                errs[display_path] = f"Cannot read {display_path}: {exc}"
            else:
                ready.append((display_path, target, hunks, baseline))
        return ready, errs

    ready, errors = await asyncio.to_thread(_preflight)
    if errors and not best_effort:
        detail = "\n".join(f"  {path}: {msg}" for path, msg in errors.items())
        raise ToolCallError(
            "edit_many",
            f"batch rejected (no files were modified): {len(errors)} of {len(groups)} file(s) failed pre-flight:\n{detail}",
        )

    # Phase 2: commit each validated file under flock, re-checking hunks against live contents.
    applied_files: dict[str, _EditResult] = {}
    committed_targets: list[tuple[str, Path, str]] = []
    for display_path, target, hunks, baseline in ready:
        def _commit(
            stream: BinaryIO,
            _created: bool,
            *,
            _target: Path = target,
            _hunks: list[dict[str, Any]] = hunks,
            _baseline: FileStamp | None = baseline,
        ) -> _EditResult:
            raw_bytes = stream.read(_EDIT_MAX_BYTES + 1)
            if file_guard is not None:
                file_guard.check_fd(
                    _target,
                    stream.fileno(),
                    tool="edit_many",
                    force=force,
                    current_bytes=raw_bytes if len(raw_bytes) <= _EDIT_MAX_BYTES else None,
                    baseline=_baseline,
                )
            original = _read_editable_text(raw_bytes, _target, tool_name="edit_many")
            text, results = _apply_edit_hunks(original, _hunks, _target, tool_name="edit_many")
            encoded = text.encode("utf-8")
            _replace_contents(stream, encoded)
            stream.flush()
            if file_guard is not None:
                sha = hashlib.sha256(encoded).hexdigest() if len(encoded) <= _READ_FAST_PATH_BYTES else None
                file_guard.record_fd(_target, stream.fileno(), sha256=sha)
            return _EditResult(applied=len(results), results=_wrap_nested(results))

        try:
            res = await mutate(target, "edit_many", _commit)
            applied_files[display_path] = res
            committed_targets.append((display_path, target, res["results"][0]["before"]))
        except ToolCallError as exc:
            if not best_effort:
                rollback_errors: list[str] = []
                for prev_display, prev_target, prev_before in reversed(committed_targets):
                    def _restore(
                        stream: BinaryIO,
                        _created: bool,
                        *,
                        _data: bytes = prev_before.encode("utf-8"),
                        _prev_target: Path = prev_target,
                    ) -> bool:
                        _replace_contents(stream, _data)
                        stream.flush()
                        if file_guard is not None:
                            sha = hashlib.sha256(_data).hexdigest() if len(_data) <= _READ_FAST_PATH_BYTES else None
                            file_guard.record_fd(_prev_target, stream.fileno(), sha256=sha)
                        return True
                    try:
                        await mutate(prev_target, "edit_many", _restore)
                    except ToolCallError as rb_exc:
                        rollback_errors.append(f"{prev_display}: {rb_exc}")
                if rollback_errors:
                    raise ToolCallError(
                        "edit_many",
                        f"commit failed on {display_path}: {exc} (rollback failed for: {'; '.join(rollback_errors)})",
                    ) from None
                if committed_targets:
                    raise ToolCallError(
                        "edit_many",
                        f"commit failed on {display_path} (rolled back {len(committed_targets)} file(s)): {exc}",
                    ) from None
                raise
            errors[display_path] = str(exc)

    ordered_files = _NestedResult((p, applied_files[p]) for p, _ in groups if p in applied_files)
    ordered_errors = _NestedResult((p, errors[p]) for p, _ in groups if p in errors)
    total_applied = sum(res["applied"] for res in ordered_files.values())
    total_replacements = sum(step["replacements"] for res in ordered_files.values() for step in res["results"])
    return _EditManyResult(
        files=ordered_files,
        errors=ordered_errors,
        totalFiles=len(ordered_files),
        applied=total_applied,
        totalReplacements=total_replacements,
    )
