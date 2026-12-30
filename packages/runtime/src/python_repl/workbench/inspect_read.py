"""Concurrent multi-file and line-slice reading for Python REPL cells."""

from __future__ import annotations

import asyncio
import hashlib
import io
import os
from typing import Any

from .builtin_tools import (
    ToolCallError,
    _GlobResult,
    _GrepResult,
    _MAX_READ_LIMIT,
    _NestedResult,
    _READ_FAST_PATH_BYTES,
    _ReadLine,
    _ReadLineList,
    _ReadResult,
    _read_impl,
    _resolve_path,
)
from .file_guard import FileStampTracker
from .inspect_results import _ReadManyFiles, _ReadManyResult, _coerce_paths


def _normalize_slice_ranges(spec: Any, raw_path: str) -> list[tuple[int, int]]:
    if isinstance(spec, tuple) and len(spec) == 2 and all(type(x) is int for x in spec):
        raw_ranges = [spec]
    elif isinstance(spec, list) and len(spec) == 2 and all(type(x) is int for x in spec):
        raw_ranges = [(spec[0], spec[1])]
    elif isinstance(spec, (list, tuple)) and spec:
        raw_ranges = []
        for item in spec:
            if not isinstance(item, (list, tuple)) or len(item) != 2 or not all(type(x) is int for x in item):
                raise ToolCallError("read_many", f"invalid line range {item!r} for {raw_path!r}; expected (start, end)")
            raw_ranges.append((item[0], item[1]))
    else:
        raise ToolCallError("read_many", f"invalid line ranges for {raw_path!r}; expected (start, end) or [(start, end), ...]")

    for start, end in raw_ranges:
        if start < 1 or end < start:
            raise ToolCallError("read_many", f"invalid line range ({start}, {end}) for {raw_path!r}; expected 1 <= start <= end (inclusive line numbers, not (start, limit))")

    raw_ranges.sort()
    merged: list[tuple[int, int]] = []
    for start, end in raw_ranges:
        if merged and start <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))

    requested = sum(end - start + 1 for start, end in merged)
    if requested > _MAX_READ_LIMIT:
        raise ToolCallError(
            "read_many",
            f"requested {requested} lines across slices for {raw_path!r} (max {_MAX_READ_LIMIT})",
        )
    return merged


def _coerce_slice_map(target: Any) -> list[tuple[str, list[tuple[int, int]]]] | None:
    if isinstance(target, (list, tuple)):
        if not target or not any(isinstance(item, (list, tuple)) for item in target):
            return None
        grouped: dict[str, list[tuple[int, int]]] = {}
        for item in target:
            if not isinstance(item, (list, tuple)) or len(item) not in (2, 3):
                raise ToolCallError(
                    "read_many",
                    f"invalid slice entry {item!r}; expected (path, start, end) or (path, (start, end))",
                )
            raw_path = item[0]
            spec = (item[1], item[2]) if len(item) == 3 else item[1]
            path_str = os.fspath(raw_path) if isinstance(raw_path, os.PathLike) else raw_path
            if not isinstance(path_str, str) or not path_str.strip():
                raise ToolCallError("read_many", "slice entry path must be a non-empty string")
            grouped.setdefault(path_str, []).extend(_normalize_slice_ranges(spec, path_str))
        return [(path_str, _normalize_slice_ranges(ranges, path_str)) for path_str, ranges in grouped.items()]
    if not isinstance(target, dict) or isinstance(target, (_GlobResult, _GrepResult)):
        return None
    if isinstance(target.get("paths"), list) and all(isinstance(p, (str, os.PathLike)) for p in target["paths"]):
        return None
    if isinstance(target.get("matches"), list) and all(isinstance(m, dict) and "path" in m for m in target["matches"]):
        return None
    out: list[tuple[str, list[tuple[int, int]]]] = []
    for raw_path, spec in target.items():
        path_str = os.fspath(raw_path) if isinstance(raw_path, os.PathLike) else raw_path
        if not isinstance(path_str, str) or not path_str.strip():
            raise ToolCallError("read_many", "slice map keys must be non-empty paths")
        out.append((path_str, _normalize_slice_ranges(spec, path_str)))
    return out


async def _read_slices_file(
    raw_path: str,
    ranges: list[tuple[int, int]],
    *,
    file_guard: FileStampTracker | None = None,
) -> _ReadResult:
    target = _resolve_path(raw_path, "read")
    if target.is_dir():
        raise ToolCallError("read", f"Path is a directory, not a file: {target}")

    def _load() -> _ReadResult:
        lines: list[dict[str, Any]] = []
        total = 0
        range_idx = 0
        num_ranges = len(ranges)
        max_end = ranges[-1][1]
        try:
            with target.open("rb") as source:
                st = os.fstat(source.fileno())
                if st.st_size <= _READ_FAST_PATH_BYTES:
                    raw = source.read()
                    if b"\x00" in raw:
                        raise ToolCallError("read", f"Cannot read binary file: {target}")
                    decoded_all = raw.decode("utf-8")
                    for total, line in enumerate(io.StringIO(decoded_all, newline="\n"), 1):
                        while range_idx < num_ranges and total > ranges[range_idx][1]:
                            range_idx += 1
                        if range_idx < num_ranges and ranges[range_idx][0] <= total <= ranges[range_idx][1]:
                            text = line.removesuffix("\n").removesuffix("\r") if line.endswith("\n") else line
                            lines.append({"number": total, "text": text})
                    if file_guard is not None:
                        file_guard.record_stat(target, st, sha256=hashlib.sha256(raw).hexdigest())
                else:
                    if b"\x00" in source.read(8192):
                        raise ToolCallError("read", f"Cannot read binary file: {target}")
                    source.seek(0)
                    last_ended_nl = False
                    for raw_line in source:
                        total += 1
                        if b"\x00" in raw_line:
                            raise ToolCallError("read", f"Cannot read binary file: {target}")
                        last_ended_nl = raw_line.endswith(b"\n")
                        while range_idx < num_ranges and total > ranges[range_idx][1]:
                            range_idx += 1
                        if range_idx < num_ranges and ranges[range_idx][0] <= total <= ranges[range_idx][1]:
                            decoded = raw_line.decode("utf-8")
                            text = decoded.removesuffix("\n").removesuffix("\r") if decoded.endswith("\n") else decoded
                            lines.append({"number": total, "text": text})
                        if total >= max_end:
                            break
                    if total >= max_end and last_ended_nl:
                        trailing_nonempty = False
                        last_chunk_nl = True
                        while chunk := source.read(_READ_FAST_PATH_BYTES):
                            if b"\x00" in chunk:
                                raise ToolCallError("read", f"Cannot read binary file: {target}")
                            total += chunk.count(b"\n")
                            last_chunk_nl = chunk.endswith(b"\n")
                            trailing_nonempty = True
                        if trailing_nonempty and not last_chunk_nl:
                            total += 1
                    if file_guard is not None:
                        file_guard.record_stat(target, st)
        except (OSError, UnicodeError) as exc:
            raise ToolCallError("read", f"Failed to read {target} as UTF-8: {exc}") from None
        first_start = ranges[0][0]
        if first_start > max(total, 1):
            raise ToolCallError("read", f"offset {first_start} is out of range for {target} ({total} lines)")
        return _ReadResult(
            path=str(target),
            offset=first_start,
            lines=_ReadLineList(_ReadLine(row) for row in lines),
            totalLines=total,
            truncated=len(lines) < total,
        )

    return await asyncio.to_thread(_load)


async def read_many(
    paths: Any,
    *,
    offset: int = 1,
    limit: int = 200,
    concurrency: int = 16,
    max_files: int = 200,
    file_guard: FileStampTracker | None = None,
) -> _ReadManyResult:
    """Read multiple files concurrently; returns .files dict ({path: result}). Accepts paths, glob/grep result, or {path: (start, end)} with inclusive line numbers."""
    if type(concurrency) is not int or concurrency < 1:
        raise ToolCallError("read_many", "concurrency must be a positive integer")
    if type(max_files) is not int or max_files < 1:
        raise ToolCallError("read_many", "max_files must be a positive integer")
    slice_map = _coerce_slice_map(paths)
    sem = asyncio.Semaphore(concurrency)
    files: dict[str, Any] = {}
    errors: dict[str, str] = {}
    truncated = False

    if slice_map is not None:
        if len(slice_map) > max_files:
            slice_map = slice_map[:max_files]
            truncated = True
        unique_paths = [p for p, _ in slice_map]

        async def _one_slice(raw_path: str, ranges: list[tuple[int, int]]) -> None:
            async with sem:
                try:
                    files[raw_path] = await _read_slices_file(raw_path, ranges, file_guard=file_guard)
                except ToolCallError as exc:
                    errors[raw_path] = str(exc)

        await asyncio.gather(*(_one_slice(p, r) for p, r in slice_map))
    else:
        path_list, _ = _coerce_paths(paths, "read_many")
        unique_paths = list(dict.fromkeys(path_list))
        if len(unique_paths) > max_files:
            unique_paths = unique_paths[:max_files]
            truncated = True

        async def _one(raw_path: str) -> None:
            async with sem:
                try:
                    files[raw_path] = await _read_impl(
                        {"file_path": raw_path, "offset": offset, "limit": limit},
                        file_guard=file_guard,
                    )
                except ToolCallError as exc:
                    errors[raw_path] = str(exc)

        await asyncio.gather(*(_one(p) for p in unique_paths))

    ordered_files = _ReadManyFiles((p, files[p]) for p in unique_paths if p in files)
    ordered_errors = _NestedResult((p, errors[p]) for p in unique_paths if p in errors)
    total_lines = sum(len(page["lines"]) for page in ordered_files.values())
    total_bytes = sum(len(page.text.encode("utf-8", errors="replace")) for page in ordered_files.values())
    extra = {"truncated": True} if truncated else {}
    return _ReadManyResult(
        files=ordered_files,
        errors=ordered_errors,
        totalFiles=len(ordered_files),
        totalLines=total_lines,
        totalBytes=total_bytes,
        **extra,
    )
