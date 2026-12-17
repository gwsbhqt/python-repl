"""Argument folding, path resolution, file locking, and read/write primitives."""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import io
import os
import threading
import time
from contextlib import ExitStack
from pathlib import Path
from typing import Any, BinaryIO

from .builtin_results import (
    ToolCallError,
    _EDIT_MAX_BYTES,
    _MAX_READ_LIMIT,
    _READ_FAST_PATH_BYTES,
    _ReadLine,
    _ReadLineList,
    _ReadResult,
    _ToolResult,
    _WriteResult,
    _bt_attr,
)
from .file_guard import FileStampTracker

_RETRY = object()
_LOCK_TIMEOUT_SECONDS = 30.0

_POSITIONAL: dict[str, tuple[str, ...]] = {
    "read": ("file_path", "offset", "limit"),
    "write": ("file_path", "content"),
    "edit": ("file_path", "old_string", "new_string"),
    "bash": ("command", "description"),
    "glob": ("pattern", "path"),
    "grep": ("pattern", "path"),
}

_OPTIONS = {
    "read": {"offset", "limit", "allow_cli_doc"},
    "write": {"force"},
    "edit": {"replace_all", "edits", "force"},
    "bash": {"workdir", "stdin", "timeoutMs", "env", "run_in_background", "allow_skill_cli"},
    "glob": {"limit", "scope"},
    "grep": {"scope", "include", "case_sensitive", "fixed_strings", "limit"},
}


def _fold_arguments(name: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
    """Accept positional args, a single dict, or keyword args."""
    if not args or (len(args) == 1 and args[0] is None):
        payload: dict[str, Any] = {}
    elif len(args) == 1 and isinstance(args[0], dict):
        payload = dict(args[0])
    else:
        order = _POSITIONAL[name]
        if any(isinstance(a, dict) for a in args):
            raise TypeError(f"{name}() takes one dict, keyword args, or positional {', '.join(order)}")
        if len(args) > len(order):
            raise TypeError(f"{name}() takes at most {len(order)} positional arguments ({', '.join(order)})")
        payload = dict(zip(order, args))
    if kwargs:
        both = sorted(set(payload) & set(kwargs))
        if both:
            raise TypeError(f"{name}() got {', '.join(both)} twice")
        payload.update(kwargs)
    aliases = {"path": "file_path"} if name in ("read", "write", "edit") else {}
    if name == "edit":
        aliases.update({"old": "old_string", "new": "new_string"})
    elif name == "bash":
        aliases = {"cwd": "workdir", "timeout_ms": "timeoutMs", "input": "stdin"}
    for alias, key in aliases.items():
        if alias in payload:
            if key in payload:
                raise TypeError(f"{name}() got both {alias!r} and {key!r}")
            payload[key] = payload.pop(alias)
    extra = payload.keys() - _POSITIONAL[name] - _OPTIONS[name]
    if extra:
        allowed = ", ".join((*_POSITIONAL[name], *sorted(k for k in _OPTIONS[name] if k != "allow_cli_doc")))
        raise ToolCallError(name, f"Unsupported argument(s): {', '.join(sorted(extra))}. Supported: {allowed}")
    return {k: os.fspath(v) if isinstance(v, os.PathLike) else v for k, v in payload.items()}


def _resolve_path(raw: Any, tool_name: str, *, allow_missing: bool = False, absolute: bool = True) -> Path:
    if not isinstance(raw, str) or not raw.strip():
        raise ToolCallError(tool_name, "file_path/path must be a non-empty string")
    try:
        candidate = Path(raw).expanduser()
        if absolute:
            candidate = candidate.resolve()
        if not allow_missing:
            candidate.stat()
    except FileNotFoundError:
        raise ToolCallError(tool_name, f"Path does not exist: {candidate}") from None
    except (OSError, RuntimeError, ValueError) as exc:
        raise ToolCallError(tool_name, f"Cannot access {raw}: {exc}") from None
    return candidate


async def _read_impl(
    payload: dict[str, Any],
    *,
    file_guard: FileStampTracker | None = None,
) -> _ReadResult:
    allow_cli_doc = payload.get("allow_cli_doc", False)
    if type(allow_cli_doc) is not bool:
        raise ToolCallError("read", "allow_cli_doc must be a bool")
    target = _resolve_path(payload.get("file_path"), "read")
    if target.is_dir():
        raise ToolCallError("read", f"Path is a directory, not a file: {target}")
    offset = payload.get("offset", 1)
    limit = payload.get("limit", _MAX_READ_LIMIT)
    if type(offset) is not int or offset < 1:
        raise ToolCallError("read", "offset must be a positive integer (1-based)")
    if type(limit) is not int or not 1 <= limit <= _MAX_READ_LIMIT:
        raise ToolCallError("read", f"limit must be an integer between 1 and {_MAX_READ_LIMIT}")

    def _load() -> _ReadResult:
        lines = []
        total = 0
        try:
            with target.open("rb") as source:
                st = os.fstat(source.fileno())
                if st.st_size <= _READ_FAST_PATH_BYTES:
                    raw = source.read()
                    if b"\x00" in raw:
                        raise ToolCallError("read", f"Cannot read binary file: {target}")
                    decoded_all = raw.decode("utf-8")
                    for total, line in enumerate(io.StringIO(decoded_all, newline="\n"), 1):
                        if offset <= total < offset + limit:
                            text = line.removesuffix("\n").removesuffix("\r") if line.endswith("\n") else line
                            lines.append({"number": total, "text": text})
                    if file_guard is not None:
                        file_guard.record_stat(target, st, sha256=hashlib.sha256(raw).hexdigest())
                else:
                    if b"\x00" in source.read(8192):
                        raise ToolCallError("read", f"Cannot read binary file: {target}")
                    source.seek(0)
                    window_end = offset + limit
                    last_ended_nl = False
                    for raw_line in source:
                        total += 1
                        if b"\x00" in raw_line:
                            raise ToolCallError("read", f"Cannot read binary file: {target}")
                        last_ended_nl = raw_line.endswith(b"\n")
                        if offset <= total < window_end:
                            decoded = raw_line.decode("utf-8")
                            text = decoded.removesuffix("\n").removesuffix("\r") if decoded.endswith("\n") else decoded
                            lines.append({"number": total, "text": text})
                        if total >= window_end - 1:
                            break
                    if total >= window_end - 1 and last_ended_nl:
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
        if offset > max(total, 1):
            raise ToolCallError("read", f"offset {offset} is out of range for {target} ({total} lines)")
        return _ReadResult(path=str(target), offset=offset,
                           lines=_ReadLineList(_ReadLine(row) for row in lines),
                           totalLines=total, truncated=offset - 1 + len(lines) < total)

    return await asyncio.to_thread(_load)


def _try_lock(fd: int) -> bool:
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False


async def _mutate_file(target: Path, tool: str, action, *, create: bool = False, lock_timeout: float | None = None):
    cancelled = threading.Event()
    timeout_s = _bt_attr("_LOCK_TIMEOUT_SECONDS", _LOCK_TIMEOUT_SECONDS) if lock_timeout is None else lock_timeout
    deadline = time.monotonic() + timeout_s if timeout_s is not None else None

    def attempt():
        if cancelled.is_set():
            return _RETRY
        if create:
            target.parent.mkdir(parents=True, exist_ok=True)
        # A newly created file must already be locked when another writer opens it.
        # Release the directory lock before doing any file content I/O.
        with ExitStack() as opening:
            directory = os.open(target.parent, getattr(os, "O_SEARCH", os.O_RDONLY) | os.O_DIRECTORY)
            opening.callback(os.close, directory)
            if not _try_lock(directory):
                return _RETRY
            created = False
            try:
                stream = target.open("r+b")
            except FileNotFoundError:
                if not create:
                    raise
                if cancelled.is_set():
                    return _RETRY
                try:
                    stream = target.open("x+b")
                except FileExistsError:
                    return _RETRY
                created = True
            with stream:
                if not _try_lock(stream.fileno()):
                    return _RETRY
                opening.close()
                if not created and cancelled.is_set():
                    return _RETRY
                return action(stream, created)

    try:
        while (result := await asyncio.to_thread(attempt)) is _RETRY:
            if deadline is not None and time.monotonic() >= deadline:
                raise ToolCallError(tool, f"Timed out waiting for file lock on {target} after {timeout_s:g}s")
            await asyncio.sleep(0.02)
        return result
    except (OSError, UnicodeError) as exc:
        raise ToolCallError(tool, f"Failed to {tool} {target}: {exc}") from None
    finally:
        cancelled.set()


def _replace_contents(stream: BinaryIO, data: bytes) -> None:
    stream.seek(0)
    stream.write(data)
    stream.truncate()


async def _write_impl(
    payload: dict[str, Any],
    *,
    file_guard: FileStampTracker | None = None,
) -> _ToolResult:
    target = _resolve_path(payload.get("file_path"), "write", allow_missing=True)
    content = payload.get("content")
    if not isinstance(content, str):
        raise ToolCallError("write", "content must be a string")
    force = payload.get("force", False)
    if type(force) is not bool:
        raise ToolCallError("write", "force must be a bool")
    if target.is_dir():
        raise ToolCallError("write", f"Path is a directory: {target}")

    try:
        encoded = content.encode("utf-8")
    except UnicodeError as exc:
        raise ToolCallError("write", f"Failed to encode content as UTF-8: {exc}") from None

    max_before_bytes = _bt_attr("_EDIT_MAX_BYTES", _EDIT_MAX_BYTES)

    def _save(stream: BinaryIO, created: bool) -> _ToolResult:
        before: str | None = None
        before_omitted = False
        if not created:
            st = os.fstat(stream.fileno())
            existing_raw = stream.read(max_before_bytes + 1) if st.st_size <= max_before_bytes else None
            if file_guard is not None:
                file_guard.check_stat(
                    target,
                    st,
                    tool="write",
                    force=force,
                    current_bytes=existing_raw if (existing_raw is not None and len(existing_raw) <= max_before_bytes) else None,
                )
            if existing_raw is not None and len(existing_raw) <= max_before_bytes and b"\x00" not in existing_raw:
                try:
                    before = existing_raw.decode("utf-8")
                except UnicodeDecodeError:
                    before_omitted = True
            else:
                before_omitted = True
        _replace_contents(stream, encoded)
        stream.flush()
        if file_guard is not None:
            sha = hashlib.sha256(encoded).hexdigest() if len(encoded) <= _READ_FAST_PATH_BYTES else None
            file_guard.record_fd(target, stream.fileno(), sha256=sha)
        lines = content.count("\n") + int(bool(content) and not content.endswith("\n"))
        extra = {"beforeOmitted": True} if before_omitted else {}
        return _WriteResult(
            path=str(target),
            operation="create" if created else "update",
            before=before,
            after=content,
            bytes=len(encoded),
            lines=lines,
            **extra,
        )

    return await _mutate_file(target, "write", _save, create=True)
