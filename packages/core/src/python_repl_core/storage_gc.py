"""Harness-agnostic TTL and disk-budget garbage collection for REPL state directories."""
from __future__ import annotations

import fcntl
import hashlib
import os
import time
from collections.abc import Iterable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

from .snapshot_store import compact_snapshot, reset_snapshot

DEFAULT_NAMED_DIR = "named-v2"
DEFAULT_SNAPSHOT_TTL_DAYS = 7.0
DEFAULT_OVERFLOW_TTL_DAYS = 3.0
DEFAULT_LOCK_TTL_DAYS = 7.0
DEFAULT_MAX_SNAPSHOT_DISK_BYTES = 512 * 1024 * 1024
DEFAULT_MAX_OVERFLOW_DISK_BYTES = 64 * 1024 * 1024


@dataclass(frozen=True)
class StateDirRule:
    """TTL and optional disk-budget cleanup rule for a state directory."""

    path: Path
    ttl_days: float | None
    recursive: bool = False
    max_disk_bytes: int | None = None
    prune_empty_dirs: bool = False
    exclude_names: frozenset[str] = frozenset()
    key: str = ""


def snapshot_paths(data_dir: Path, storage: Path) -> tuple[Path, Path]:
    """Return the (payload, manifest) paths for a relative snapshot storage key."""
    stem = data_dir / "snapshots" / storage
    return stem.with_name(stem.name + ".dill"), stem.with_name(stem.name + ".manifest.json")


def try_lock_storage(data_dir: Path, storage: Path) -> BinaryIO | None:
    """Acquire a non-blocking exclusive lock on a snapshot storage lockfile, or return None."""
    lock_path = data_dir / "locks" / storage.with_suffix(".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_path.open("a+b")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        return None
    except BaseException:
        handle.close()
        raise
    return handle


def snapshot_store_dir(snap_path: Path) -> Path:
    """Return the hidden framed-generation directory for a snapshot payload path."""
    return snap_path.parent / (".snapshot-" + hashlib.sha256(snap_path.name.encode("utf-8")).hexdigest())


def snapshot_disk_usage(snap_path: Path, man_path: Path) -> tuple[int, float]:
    """Return (total_bytes, newest_mtime) across a snapshot's files and store directory."""
    total = 0
    newest = 0.0
    for p in (snap_path, man_path, snap_path.with_suffix(".name")):
        try:
            info = p.lstat()
        except OSError:
            continue
        if not os.path.islink(p):
            total += info.st_size
        newest = max(newest, info.st_mtime)
    store = snapshot_store_dir(snap_path)
    if store.is_dir():
        for child in store.rglob("*"):
            try:
                info = child.lstat()
            except OSError:
                continue
            if not os.path.islink(child) and child.is_file():
                total += info.st_size
            newest = max(newest, info.st_mtime)
    return total, newest


def delete_snapshot_files(storage: Path, snap_path: Path, man_path: Path) -> None:
    """Remove a snapshot pair, its generation store, and any named marker file."""
    reset_snapshot(snap_path, man_path)
    if storage.parent != Path("."):
        snap_path.with_suffix(".name").unlink(missing_ok=True)


def _prune_empty_subdirs(root: Path) -> None:
    for subdir in sorted((p for p in root.rglob("*") if p.is_dir() and not p.is_symlink()), reverse=True):
        with suppress(OSError):
            subdir.rmdir()


def gc_state_directory(rule: StateDirRule, *, now: float | None = None) -> int:
    """Evict expired and over-budget files from a single state directory."""
    root = rule.path
    if not root.is_dir():
        return 0
    current_time = time.time() if now is None else now
    ttl_s = None if rule.ttl_days is None else max(0.0, rule.ttl_days) * 86400.0
    deleted = 0
    survivors: list[tuple[float, int, Path]] = []

    entries = root.rglob("*") if rule.recursive else root.iterdir()
    for p in entries:
        if p.name in rule.exclude_names or p.is_symlink() or not p.is_file():
            continue
        try:
            info = p.stat()
        except OSError:
            continue
        if ttl_s is not None and (current_time - info.st_mtime) > ttl_s:
            with suppress(OSError):
                p.unlink()
                deleted += 1
        elif rule.max_disk_bytes is not None:
            survivors.append((info.st_mtime, info.st_size, p))

    if rule.max_disk_bytes is not None and survivors:
        survivors.sort(key=lambda row: row[0])
        total_bytes = sum(row[1] for row in survivors)
        for _mt, size_bytes, p in survivors:
            if total_bytes <= rule.max_disk_bytes:
                break
            with suppress(OSError):
                p.unlink()
                deleted += 1
                total_bytes -= size_bytes

    if rule.recursive and rule.prune_empty_dirs:
        _prune_empty_subdirs(root)
    return deleted


def gc_locks(
    data_dir: Path,
    *,
    active_storages: Iterable[Path] = (),
    lock_ttl_days: float = DEFAULT_LOCK_TTL_DAYS,
    now: float | None = None,
) -> int:
    """Keep lock files intact so independent opens always contend on the same inode."""
    # Unlinking a lock file while another process holds an open fd before flock()
    # splits mutual exclusion across two inodes for the same logical storage.
    del data_dir, active_storages, lock_ttl_days, now
    return 0


def _discover_snapshot_storages(snapshots_dir: Path, named_dir: str) -> list[Path]:
    candidates: list[Path] = []
    seen: set[Path] = set()
    if not snapshots_dir.is_dir():
        return candidates
    bases: list[tuple[Path, Path]] = [(snapshots_dir, Path("."))]
    if named_dir:
        bases.append((snapshots_dir / named_dir, Path(named_dir)))
    for base, prefix in bases:
        if not base.is_dir():
            continue
        for entry in base.iterdir():
            name = entry.name
            if name.endswith(".dill"):
                stem = name.removesuffix(".dill")
            elif name.endswith(".manifest.json"):
                stem = name.removesuffix(".manifest.json")
            else:
                continue
            storage_path = Path(stem) if prefix == Path(".") else prefix / stem
            if storage_path not in seen:
                seen.add(storage_path)
                candidates.append(storage_path)
    return candidates


def gc_snapshots(
    data_dir: Path,
    *,
    active_storages: Iterable[Path] = (),
    snapshot_ttl_days: float | None = DEFAULT_SNAPSHOT_TTL_DAYS,
    max_snapshot_disk_bytes: int | None = DEFAULT_MAX_SNAPSHOT_DISK_BYTES,
    named_dir: str = DEFAULT_NAMED_DIR,
    now: float | None = None,
) -> int:
    """Compact and evict expired/over-budget unlocked snapshots."""
    current_time = time.time() if now is None else now
    active_set = set(active_storages)
    deleted = 0
    survivors: list[tuple[float, int, Path, Path, Path]] = []
    ttl_s = None if snapshot_ttl_days is None else max(0.0, snapshot_ttl_days) * 86400.0

    for storage in _discover_snapshot_storages(data_dir / "snapshots", named_dir):
        if storage in active_set:
            continue
        lock_handle = try_lock_storage(data_dir, storage)
        if lock_handle is None:
            continue
        try:
            snap_path, man_path = snapshot_paths(data_dir, storage)
            compact_snapshot(snap_path, man_path)
            size_bytes, mtime = snapshot_disk_usage(snap_path, man_path)
            if size_bytes == 0 and not snap_path.exists() and not man_path.exists():
                continue
            if ttl_s is not None and mtime and (current_time - mtime) > ttl_s:
                delete_snapshot_files(storage, snap_path, man_path)
                deleted += 1
            elif max_snapshot_disk_bytes is not None:
                survivors.append((mtime, size_bytes, storage, snap_path, man_path))
        finally:
            lock_handle.close()

    if max_snapshot_disk_bytes is not None and survivors:
        survivors.sort(key=lambda row: row[0])
        total_snap_bytes = sum(row[1] for row in survivors)
        for prev_mtime, size_bytes, storage, snap_path, man_path in survivors:
            if total_snap_bytes <= max_snapshot_disk_bytes:
                break
            if storage in active_set:
                continue
            lock_handle = try_lock_storage(data_dir, storage)
            if lock_handle is None:
                continue
            try:
                cur_size, cur_mtime = snapshot_disk_usage(snap_path, man_path)
                if (cur_size, cur_mtime) != (size_bytes, prev_mtime):
                    total_snap_bytes += cur_size - size_bytes
                    continue
                delete_snapshot_files(storage, snap_path, man_path)
                deleted += 1
                total_snap_bytes -= size_bytes
            finally:
                lock_handle.close()

    return deleted


def gc_storage(
    data_dir: Path,
    *,
    active_storages: Iterable[Path] = (),
    snapshot_ttl_days: float | None = DEFAULT_SNAPSHOT_TTL_DAYS,
    max_snapshot_disk_bytes: int | None = DEFAULT_MAX_SNAPSHOT_DISK_BYTES,
    overflow_ttl_days: float | None = DEFAULT_OVERFLOW_TTL_DAYS,
    max_overflow_disk_bytes: int | None = DEFAULT_MAX_OVERFLOW_DISK_BYTES,
    lock_ttl_days: float = DEFAULT_LOCK_TTL_DAYS,
    named_dir: str = DEFAULT_NAMED_DIR,
    extra_dirs: Sequence[StateDirRule] = (),
    now: float | None = None,
) -> dict[str, Any]:
    """Run TTL and disk-budget GC across snapshots/, overflow/, locks/, and caller-registered dirs."""
    active_set = set(active_storages)
    snapshots_deleted = gc_snapshots(
        data_dir,
        active_storages=active_set,
        snapshot_ttl_days=snapshot_ttl_days,
        max_snapshot_disk_bytes=max_snapshot_disk_bytes,
        named_dir=named_dir,
        now=now,
    )
    overflow_deleted = gc_state_directory(
        StateDirRule(
            path=data_dir / "overflow",
            ttl_days=overflow_ttl_days,
            recursive=True,
            max_disk_bytes=max_overflow_disk_bytes,
            prune_empty_dirs=True,
        ),
        now=now,
    )
    locks_deleted = gc_locks(
        data_dir,
        active_storages=active_set,
        lock_ttl_days=lock_ttl_days,
        now=now,
    )
    extra_by_dir: dict[str, int] = {}
    extra_deleted = 0
    for rule in extra_dirs:
        count = gc_state_directory(rule, now=now)
        label = rule.key or rule.path.name
        extra_by_dir[label] = extra_by_dir.get(label, 0) + count
        extra_deleted += count

    return {
        "snapshots_deleted": snapshots_deleted,
        "overflow_deleted": overflow_deleted,
        "locks_deleted": locks_deleted,
        "extra_deleted": extra_deleted,
        "extra_by_dir": extra_by_dir,
    }
