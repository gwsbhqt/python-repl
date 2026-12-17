"""Observed-only optimistic CAS file-change guard for workbench tools.

Tracks `(st_dev, st_ino, st_mtime_ns, st_size)` (plus optional SHA-256 for
full fast-path reads/writes) for files observed by this kernel's workbench
tools (`read`, `read_many`, `read_symbol`, `write`, `edit`, `edit_many`).

Design contract:
- Unseen paths are ALWAYS allowed to be written/edited (preserving host
  workflows where the agent reads via a native host tool outside the kernel
  and then edits/writes via the REPL).
- Observed paths that drift externally before a subsequent `write`/`edit`/
  `edit_many` raise `ToolCallError` unless `force=True` is explicitly passed.
- Each kernel creates its own `FileStampTracker` instance (no module-global
  singleton), keeping unit tests isolated by default.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import threading

from .builtin_results import ToolCallError


@dataclass(frozen=True, slots=True)
class FileStamp:
    """Point-in-time filesystem identity and version stamp for a regular file."""

    dev: int
    ino: int
    mtime_ns: int
    size: int
    sha256: str | None = None

    def matches_stat(self, st: os.stat_result) -> bool:
        return (
            self.dev == st.st_dev
            and self.ino == st.st_ino
            and self.mtime_ns == st.st_mtime_ns
            and self.size == st.st_size
        )


def _format_drift(expected: FileStamp, actual: os.stat_result) -> str:
    details: list[str] = []
    if actual.st_size != expected.size:
        delta = actual.st_size - expected.size
        sign = "+" if delta > 0 else ""
        details.append(f"size {expected.size} -> {actual.st_size} bytes ({sign}{delta})")
    if actual.st_dev != expected.dev or actual.st_ino != expected.ino:
        details.append("file inode replaced (atomic write/recreate)")
    if actual.st_mtime_ns != expected.mtime_ns:
        dt_s = (actual.st_mtime_ns - expected.mtime_ns) / 1_000_000_000
        sign = "+" if dt_s >= 0 else ""
        details.append(f"mtime {sign}{dt_s:.3f}s")
    return ", ".join(details) if details else "metadata changed"


class FileStampTracker:
    """Thread-safe bounded LRU tracker of observed file stamps for one kernel."""

    def __init__(self, *, max_entries: int = 512) -> None:
        self._max_entries = max(1, int(max_entries))
        self._stamps: OrderedDict[str, FileStamp] = OrderedDict()
        self._lock = threading.Lock()

    @staticmethod
    def _key(path: Path | str) -> str:
        return os.path.realpath(os.fspath(path))

    @staticmethod
    def from_stat(st: os.stat_result, *, sha256: str | None = None) -> FileStamp:
        return FileStamp(
            dev=st.st_dev,
            ino=st.st_ino,
            mtime_ns=st.st_mtime_ns,
            size=st.st_size,
            sha256=sha256,
        )

    def get(self, path: Path | str) -> FileStamp | None:
        key = self._key(path)
        with self._lock:
            stamp = self._stamps.get(key)
            if stamp is not None:
                self._stamps.move_to_end(key)
            return stamp

    def record_stat(
        self,
        path: Path | str,
        st: os.stat_result,
        *,
        sha256: str | None = None,
    ) -> FileStamp:
        key = self._key(path)
        stamp = self.from_stat(st, sha256=sha256)
        with self._lock:
            self._stamps[key] = stamp
            self._stamps.move_to_end(key)
            while len(self._stamps) > self._max_entries:
                self._stamps.popitem(last=False)
        return stamp

    def record_fd(
        self,
        path: Path | str,
        fd: int,
        *,
        sha256: str | None = None,
    ) -> FileStamp:
        return self.record_stat(path, os.fstat(fd), sha256=sha256)

    def forget(self, path: Path | str) -> None:
        key = self._key(path)
        with self._lock:
            self._stamps.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._stamps.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._stamps)

    def check_stat(
        self,
        path: Path | str,
        current_st: os.stat_result,
        *,
        tool: str,
        force: bool = False,
        current_bytes: bytes | None = None,
        baseline: FileStamp | None = None,
    ) -> None:
        if force:
            return
        expected = self.get(path)
        if expected is None:
            expected = baseline
        if expected is None:
            return
        if expected.matches_stat(current_st):
            return
        if (
            current_st.st_size == expected.size
            and expected.sha256 is not None
            and current_bytes is not None
            and hashlib.sha256(current_bytes).hexdigest() == expected.sha256
        ):
            self.record_stat(path, current_st, sha256=expected.sha256)
            return
        drift = _format_drift(expected, current_st)
        raise ToolCallError(
            tool,
            f"External modification detected for {path} since last observation ({drift}). "
            f"Re-read with await read({str(path)!r}) to inspect changes, or pass force=True to proceed anyway.",
        )

    def check_fd(
        self,
        path: Path | str,
        fd: int,
        *,
        tool: str,
        force: bool = False,
        current_bytes: bytes | None = None,
        baseline: FileStamp | None = None,
    ) -> os.stat_result:
        st = os.fstat(fd)
        self.check_stat(
            path,
            st,
            tool=tool,
            force=force,
            current_bytes=current_bytes,
            baseline=baseline,
        )
        return st
