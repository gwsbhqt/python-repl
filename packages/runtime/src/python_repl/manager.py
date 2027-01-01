"""Multi-kernel session manager for Python REPL."""

from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import os
import re
import sys
import tempfile
import time
import uuid
from collections.abc import Mapping
from contextlib import AsyncExitStack, suppress
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any, BinaryIO

import python_repl_core
from python_repl_core.kernel_client import (
    CellResult, KernelClient, KernelProtocolError, KernelTimeoutInterruptError,
)
from python_repl_core.skill_dependencies import PREPARE_TIMEOUT_SECONDS
from python_repl_core.skill_discovery import SkillEntry, discover_python_skills
from python_repl_core.snapshot_store import (
    SnapshotPair, compact_snapshot, read_manifest, reset_snapshot, resolve_snapshot,
    try_publish_prepared_snapshot,
)
from python_repl_core.storage_gc import (
    DEFAULT_LOCK_TTL_DAYS, DEFAULT_MAX_OVERFLOW_DISK_BYTES, DEFAULT_MAX_SNAPSHOT_DISK_BYTES,
    DEFAULT_OVERFLOW_TTL_DAYS, DEFAULT_SNAPSHOT_TTL_DAYS, StateDirRule,
    delete_snapshot_files as core_delete_snapshot_files, gc_storage as core_gc_storage,
    snapshot_disk_usage as core_snapshot_disk_usage, try_lock_storage as core_try_lock_storage,
)

import ast
from .bootstrap import IMPORT_HINT_MIME, REREAD_HINT_MIME, REUSE_HINT_MIME, SUBPROCESS_HINT_MIME
from .guards.skills import configured_skill_roots
from .protocol.health import write_server_health
from .manager_models import (
    CellHistoryEntry,
    ManagedKernel,
    _BOOTSTRAP_REPORT_MIME,
    _CONTROL_TIMEOUT_SECONDS,
    _HISTORY_CAPACITY,
    _IDLE_BLOCKERS_MIME,
    _LEGACY_NAME_WARNING,
    _OVERVIEW_HISTORY_LIMIT,
    _SNAPSHOT_PROTECTION_MESSAGE,
    _SNAPSHOT_PROTECTION_REMINDER,
    _STARTUP_SOURCE_MTIME,
    _bootstrap_value,
    _control_cell,
    _default_compat_dir,
    _default_data_dir,
    _default_vendor_dir,
    _display_value,
    _max_source_mtime,
    _name_warning,
    _restored_binding_details,
    _user_names,
)
from .manager_output import (
    _HOST_TEXT_BYTES,
    _compact_cell_hint,
    _fits_output,
    _json_bytes,
    _json_text,
    _output_receipt,
    _summarize_clean_restore,
)
from .snapshot_paths import NAMED_DIR, flat_names, has_snapshot, kernel_identity, named_storage, snapshot_paths


_LOGGER = logging.getLogger(__name__)
_UNSET = object()


_SUMMARY_CALLS = frozenset({"len", "bool", "type", "isinstance", "hash", "id", "min", "max", "sum", "any", "all"})


def _expr_is_bulk(node: ast.AST) -> bool:
    if isinstance(node, ast.Subscript):
        return False
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _SUMMARY_CALLS:
        return False
    if isinstance(node, ast.Attribute) and node.attr == "text":
        return True
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "dumps":
        return True
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in {"count", "startswith", "endswith", "find", "rfind", "index"}:
        return False
    for child in ast.iter_child_nodes(node):
        if _expr_is_bulk(child):
            return True
    return False


def _is_bulk_print(code: str) -> bool:
    if "print(" not in code or (".text" not in code and "dumps(" not in code):
        return False
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return False
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "print"):
            continue
        if any(_expr_is_bulk(arg) for arg in node.args):
            return True
    return False


def _env_float(name: str, default: float | None) -> float | None:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value > 0 else None


def _env_int(name: str, default: int | None) -> int | None:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else None


def _should_emit_bash_timeout_note(code: str, timeout_seconds: float | None, effective_limit: float | None) -> bool:
    if timeout_seconds is None and re.search(r"\btimeout_?[mM]s\s*=", code):
        return True
    m_tms = re.search(r"\btimeout_?[mM]s\s*=\s*(\d+(?:\.\d+)?)", code)
    if m_tms and type(effective_limit) in (int, float) and float(m_tms.group(1)) > float(effective_limit) * 1000:
        return True
    return False


class KernelManager:
    """Manages named Prime Python kernels, snapshots, and execution history."""

    def __init__(
        self,
        *,
        data_dir: Path | None = None,
        vendor_dir: Path | None = None,
        compat_dir: Path | None = None,
        python_exe: str | None = None,
        default_cwd: Path | None = None,
        skill_roots: list[Path] | None = None,
        project_skill_roots: list[Path] | None = None,
        max_output_chars: int = _HOST_TEXT_BYTES,
        auto_snapshot: bool = True,
        heavy_snapshot_bytes: int = 2 * 1024 * 1024,
        heavy_snapshot_ms: float = 50.0,
        auto_snapshot_debounce_s: float = 15.0,
        idle_timeout_s: float | None | object = _UNSET,
        max_active_kernels: int | None | object = _UNSET,
        snapshot_ttl_days: float | None = DEFAULT_SNAPSHOT_TTL_DAYS,
        max_snapshot_disk_bytes: int | None = DEFAULT_MAX_SNAPSHOT_DISK_BYTES,
        overflow_ttl_days: float | None = DEFAULT_OVERFLOW_TTL_DAYS,
        max_overflow_disk_bytes: int | None = DEFAULT_MAX_OVERFLOW_DISK_BYTES,
        recovery_ttl_days: float | None = DEFAULT_SNAPSHOT_TTL_DAYS,
        lock_ttl_days: float = DEFAULT_LOCK_TTL_DAYS,
        routing_ttl_days: float = 14.0,
    ) -> None:
        self.data_dir = (data_dir or _default_data_dir()).absolute()
        self._explicit_vendor_dir = vendor_dir is not None
        self._explicit_compat_dir = compat_dir is not None
        self.vendor_dir = vendor_dir or _default_vendor_dir()
        self.compat_dir = compat_dir or _default_compat_dir()
        self.python_exe = python_exe or sys.executable
        self.default_cwd = default_cwd
        self.skill_roots = skill_roots if skill_roots is not None else configured_skill_roots()
        self.project_skill_roots = project_skill_roots if project_skill_roots is not None else [
            Path(".agents") / "skills",
        ]
        self.max_output_chars = max_output_chars
        self.auto_snapshot = auto_snapshot
        self.heavy_snapshot_bytes = heavy_snapshot_bytes
        self.heavy_snapshot_ms = heavy_snapshot_ms
        self.auto_snapshot_debounce_s = auto_snapshot_debounce_s
        self.idle_timeout_s = _env_float('PYTHON_REPL_IDLE_TIMEOUT_S', 1800.0) if idle_timeout_s is _UNSET else idle_timeout_s
        self.max_active_kernels = _env_int('PYTHON_REPL_MAX_ACTIVE_KERNELS', 12) if max_active_kernels is _UNSET else max_active_kernels
        self.snapshot_ttl_days = snapshot_ttl_days
        self.max_snapshot_disk_bytes = max_snapshot_disk_bytes
        self.overflow_ttl_days = overflow_ttl_days
        self.max_overflow_disk_bytes = max_overflow_disk_bytes
        self.recovery_ttl_days = recovery_ttl_days
        self.lock_ttl_days = lock_ttl_days
        self.routing_ttl_days = routing_ttl_days

        self._kernels: dict[str, ManagedKernel] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._health_status: str | None = None
        self._started_at: float = time.time()
        self._history: list[CellHistoryEntry] = []
        self._recorded_kernels: set[str] = set()
        self._maintenance_task: asyncio.Task[None] | None = None

    def _kernel_identity(self, kernel: str) -> tuple[str, Path]:
        name = kernel or "default"
        if name in self._kernels:
            return name, self._kernels[name].storage
        return kernel_identity(self.data_dir, name)

    def _saved_names(self) -> set[str]:
        names = flat_names(self.data_dir)
        for marker in (self.data_dir / "snapshots" / NAMED_DIR).glob("*.name"):
            try:
                name = marker.read_bytes().decode("utf-8")
            except (OSError, UnicodeError):
                continue
            storage = named_storage(name)
            if storage.name == marker.stem and has_snapshot(*snapshot_paths(self.data_dir, storage)):
                names.add(name)
        return names

    def _resolve_requested_cwd(self, cwd: Path | None, anchor: Path | None) -> Path | None:
        if cwd is None:
            return None
        expanded = cwd.expanduser()
        if not expanded.is_absolute():
            base = anchor or self.default_cwd or Path.cwd()
            expanded = base.expanduser() / expanded
        return expanded.resolve(strict=True)

    def _fallback_work_dir(self, existing: ManagedKernel | None) -> Path:
        if existing is not None and existing.cwd is not None:
            return existing.cwd
        if self.default_cwd is not None:
            return self.default_cwd.expanduser().resolve()
        return Path.cwd()

    @staticmethod
    def _merge_restart_skill_entries(existing: list[SkillEntry], fresh: list[SkillEntry]) -> list[SkillEntry]:
        existing_by_name: dict[str, list[SkillEntry]] = {}
        for entry in existing:
            existing_by_name.setdefault(entry.import_name, []).append(entry)
        fresh_by_name: dict[str, list[SkillEntry]] = {}
        for entry in fresh:
            fresh_by_name.setdefault(entry.import_name, []).append(entry)

        merged: list[SkillEntry] = []
        seen: set[str] = set()
        for name, old_group in existing_by_name.items():
            seen.add(name)
            new_group = fresh_by_name.get(name)
            if not new_group:
                merged.extend(old_group)
                continue
            old_locs = {(entry.directory, entry.source_root) for entry in old_group}
            new_projects = [entry for entry in new_group if entry.is_project]
            if new_projects and any((entry.directory, entry.source_root) not in old_locs for entry in new_projects):
                merged.extend(new_projects)
            else:
                merged.extend(old_group)
        for name, new_group in fresh_by_name.items():
            if name not in seen:
                merged.extend(new_group)
        return merged

    async def _ensure_kernel(
        self,
        key: str,
        storage: Path,
        *,
        cwd: Path | None = None,
        extra_env: Mapping[str, str] | None = None,
    ) -> ManagedKernel:
        existing = self._kernels.get(key)
        requested = self._resolve_requested_cwd(cwd, existing.cwd if existing else None)
        if requested is not None and not requested.is_dir():
            raise NotADirectoryError(f"Kernel working directory is not a directory: {requested}")
        if existing and existing.client.alive:
            if extra_env:
                env_delta = {k: str(v) for k, v in extra_env.items() if existing.extra_env.get(k) != str(v)}
                if env_delta:
                    await _control_cell(
                        existing.client,
                        f"__import__('os').environ.update({env_delta!r})",
                        "Updating kernel session environment",
                    )
                    existing.extra_env.update(env_delta)
            if requested is not None and requested != existing.cwd:
                # Cancellation can arrive after the subprocess has already changed directory.
                existing.cwd = None
                await _control_cell(
                    existing.client,
                    f"__import__('os').chdir({str(requested)!r})",
                    f"Switching kernel working directory to {requested}",
                )
                existing.cwd = requested
                if self.project_skill_roots:
                    extra = [
                        replace(entry, source_root=os.path.realpath(entry.source_root))
                        for entry in discover_python_skills(
                            skill_roots=[], project_roots=self.project_skill_roots, cwd=requested
                        )
                    ]
                    existing_by_name: dict[str, list[SkillEntry]] = {}
                    for entry in existing.skill_entries:
                        existing_by_name.setdefault(entry.import_name, []).append(entry)
                    extra_by_name: dict[str, list[SkillEntry]] = {}
                    for entry in extra:
                        extra_by_name.setdefault(entry.import_name, []).append(entry)
                    updates: list[SkillEntry] = []
                    updated_names: set[str] = set()
                    for name, group in extra_by_name.items():
                        old_group = existing_by_name.get(name)
                        old_locs = {(e.directory, e.source_root) for e in old_group} if old_group else set()
                        if not old_group or len(group) > 1 or any((e.directory, e.source_root) not in old_locs for e in group):
                            updates.extend(group)
                            updated_names.add(name)
                    if updates:
                        bind_updates = (
                            f"__import__('rlm.repl', fromlist=['emit']).emit({{{_BOOTSTRAP_REPORT_MIME!r}: "
                            f"await skills._register_and_bind_missing({[asdict(entry) for entry in updates]!r}, allow_override=True)}})"
                        )
                        report = _bootstrap_value(
                            await _control_cell(
                                existing.client,
                                bind_updates,
                                f"Discovering Python skills in {requested}",
                                timeout_s=_CONTROL_TIMEOUT_SECONDS + len(updates) * PREPARE_TIMEOUT_SECONDS,
                            )
                        )
                        if not (
                            isinstance(report, dict)
                            and isinstance(report.get("loaded"), list)
                            and isinstance(report.get("failed"), dict)
                        ):
                            raise KernelProtocolError("Kernel skill discovery returned an invalid skill report")
                        kept = [entry for entry in existing.skill_entries if entry.import_name not in updated_names]
                        existing.skill_entries = [*kept, *updates]
                        existing.skill_report = report
            existing.last_used_at = time.time()
            return existing
        if existing:
            ownership = existing.ownership
            try:
                await existing.client.shutdown()
            except BaseException:
                ownership.close()
                del self._kernels[key]
                raise
            del self._kernels[key]
        else:
            ownership = self._acquire_ownership(key, storage)
        try:
            work_dir = requested or self._fallback_work_dir(existing)
            merged_env = {**(existing.extra_env if existing else {}), **({k: str(v) for k, v in extra_env.items()} if extra_env else {})}
            managed = await self._start_kernel(key, storage, ownership, work_dir, extra_env=merged_env)
        except BaseException:
            ownership.close()
            raise
        managed.pending_state_loss = existing is not None and managed.pending_restore_notice is None
        self._kernels[key] = managed
        await self._evict_excess_kernels(exclude_key=key)
        return managed

    def _acquire_ownership(self, key: str, storage: Path) -> BinaryIO:
        path = self.data_dir / "locks" / storage.with_suffix(".lock")
        path.parent.mkdir(parents=True, exist_ok=True)
        # Never unlink this inode: independent opens must continue to contend on the same file.
        ownership = path.open("a+b")
        try:
            fcntl.flock(ownership.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            ownership.close()
            raise KernelProtocolError(
                f"Kernel {key!r} is in use by another AGY service. "
                "Use kernel_state('list') or the panel overview to inspect it. "
                "Retry after that service releases the kernel, or use another kernel name."
            ) from None
        except BaseException:
            ownership.close()
            raise
        return ownership

    async def _start_kernel(
        self, key: str, storage: Path, ownership: BinaryIO, work_dir: Path, *,
        replacing: ManagedKernel | None = None, restore_from: SnapshotPair | None = None,
        extra_env: Mapping[str, str] | None = None,
    ) -> ManagedKernel:
        fresh_entries = [
            replace(entry, source_root=os.path.realpath(entry.source_root))
            for entry in discover_python_skills(
                skill_roots=self.skill_roots, project_roots=self.project_skill_roots, cwd=work_dir
            )
        ]
        if replacing is not None:
            entries = self._merge_restart_skill_entries(replacing.skill_entries, fresh_entries)
        else:
            entries = fresh_entries
        env_overrides = {
            **(replacing.extra_env if replacing is not None else {}),
            **({k: str(v) for k, v in extra_env.items()} if extra_env else {}),
        }
        ownership_fd = ownership.fileno()
        snapshot, manifest = snapshot_paths(self.data_dir, storage)
        caller_path = os.environ.get("PYTHONPATH")
        launcher_path = os.environ.get("_AGY_CALLER_PYTHONPATH")
        if launcher_path is not None:
            caller_path = launcher_path[1:] if launcher_path else None
        # Python has initialized sys.path. Children should now inherit the caller's original environment.
        restore_pythonpath = ("__import__('os').environ.pop('PYTHONPATH', None)" if caller_path is None
                              else f"__import__('os').environ['PYTHONPATH'] = {caller_path!r}")
        bootstrap_code = (
            # Prime retains the lock through its EOF snapshot. FileIO.close stays idempotent on nested forks.
            f"__import__('os').set_inheritable({ownership_fd}, False)\n"
            "__import__('os').register_at_fork("
            f"after_in_child=__import__('io').FileIO({ownership_fd}, 'r+').close)\n"
            f"{restore_pythonpath}\n"
            "__import__('os').environ.pop('_AGY_CALLER_PYTHONPATH', None)\n"
            # A -m process pins its initial directory in sys.path. An interactive REPL follows cwd.
            "if __import__('sys').path[:1] == [__import__('os').getcwd()]:\n"
            "    __import__('sys').path[0] = ''\n"
            "__import__('python_repl_core.snapshot_store', fromlist=['register_snapshot'])"
            f".register_snapshot({str(snapshot)!r}, {str(manifest)!r})\n"
            "__import__('rlm.repl', fromlist=['emit']).emit({"
            f"{_BOOTSTRAP_REPORT_MIME!r}: "
            "__import__('python_repl.bootstrap', fromlist=['install_antigravity_surface'])"
            f".install_antigravity_surface({[asdict(entry) for entry in entries]!r}, kernel={key!r}, "
            f"copy_session={str(self.data_dir / 'recovery' / storage)!r}, "
            f"capture_dir={str(self.data_dir / 'overflow' / storage)!r})"
            "})"
        )
        # A long-lived MCP server can outlive repo layout refactors that relocate vendor/prime.
        if not self._explicit_vendor_dir and not (self.vendor_dir / "rlm" / "repl.py").is_file():
            self.vendor_dir = _default_vendor_dir()
        if not self._explicit_compat_dir and not self.compat_dir.is_dir():
            self.compat_dir = _default_compat_dir()
        client = KernelClient(
            python_exe=self.python_exe,
            vendor_dir=self.vendor_dir,
            compat_dir=self.compat_dir,
            cwd=work_dir,
            extra_env=env_overrides,
            pass_fds=(ownership_fd,),
            extra_pythonpath=[
                Path(__file__).resolve().parents[1],
                Path(python_repl_core.__file__).resolve().parents[1],
            ],
        )
        try:
            await client.start()
            selected = _bootstrap_value(await _control_cell(client, bootstrap_code, "Kernel bootstrap"))
            if type(selected) is not int or not 0 <= selected <= len(entries):
                raise KernelProtocolError("Kernel bootstrap returned an invalid skill report")
            if selected:
                await _control_cell(client, "await skills._prepare_all()", "Preparing Python skill dependencies",
                                    timeout_s=_CONTROL_TIMEOUT_SECONDS + selected * PREPARE_TIMEOUT_SECONDS)
            set_roots = "".join([
                f"skills._set_project_roots({[str(root) for root in self.project_skill_roots]!r})\n"
                if self.project_skill_roots
                else "",
                f"skills._set_skill_roots({[str(root) for root in self.skill_roots]!r})\n"
                if self.skill_roots
                else "",
            ])
            bind = f"{set_roots}__import__('rlm.repl', fromlist=['emit']).emit({{{_BOOTSTRAP_REPORT_MIME!r}: skills._bind_all()}})"
            report = _bootstrap_value(await _control_cell(client, bind, "Importing Python skills"))
            if not (
                isinstance(report, dict)
                and isinstance(report.get("loaded"), list)
                and isinstance(report.get("failed"), dict)
            ):
                raise KernelProtocolError("Kernel bootstrap returned an invalid skill report")

            restored = None
            initial_bytes = 0
            if self.auto_snapshot or restore_from is not None:
                source = restore_from or SnapshotPair(snapshot, manifest)
                restored = await client.restore_if_present(source.payload, source.manifest)
                if restored is not None:
                    restored.update(_name_warning(key, storage))
                    restored.update(await _restored_binding_details(client, restored["restored_names"]))
                    if restored.get("restored"):
                        try:
                            initial_bytes = source.payload.stat().st_size
                        except OSError:
                            pass
        except KernelProtocolError as exc:
            if replacing is None:
                await client.shutdown()
            else:
                await self._close_for_restart(client)
            if _max_source_mtime() > _STARTUP_SOURCE_MTIME:
                exc = KernelProtocolError(
                    f"{exc} (repl server code changed on disk since startup; "
                    "reload via 'agy plugin disable repl && agy plugin enable repl' for new sessions, "
                    "or use AGY_HOST_SHELL=1)"
                )
            # Keep per-kernel startup failures decoupled from global MCP worker health.
            _LOGGER.warning("Kernel %s failed to start: %s", key, exc)
            raise exc
        except BaseException:
            if replacing is None:
                await client.shutdown()
            else:
                await self._close_for_restart(client)
            raise

        managed = ManagedKernel(
            name=key,
            storage=storage,
            ownership=ownership,
            client=client,
            cwd=work_dir,
            skill_entries=entries,
            extra_env=env_overrides,
            skill_report=report,
            pending_restore_notice=restored,
            snapshot_protected=restored is not None and not restored["restored"],
            last_snapshot_bytes=initial_bytes,
        )
        client.on_display = managed.apply_skill_retry
        if self._health_status != "ready":
            write_server_health(
                self.data_dir,
                status="ready",
                started_at=self._started_at,
                source_mtime=_STARTUP_SOURCE_MTIME,
            )
            self._health_status = "ready"
        return managed

    async def run_code(
        self,
        code: str,
        *,
        kernel: str = "default",
        timeout_seconds: float | None = None,
        cwd: Path | None = None,
        extra_env: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        service_started = time.monotonic()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_seconds if timeout_seconds is not None else None
        key, storage = self._kernel_identity(kernel)
        async with AsyncExitStack() as stack:
            startup = asyncio.timeout_at(deadline)
            try:
                async with startup:
                    await stack.enter_async_context(self._locks.setdefault(key, asyncio.Lock()))
                    managed = await self._ensure_kernel(key, storage, cwd=cwd, extra_env=extra_env)
            except TimeoutError:
                if not startup.expired():
                    raise
                return {"status": "timeout", "timeout_seconds": timeout_seconds, "code_started": False}
            remaining = deadline - loop.time() if deadline is not None else 60.0
            if remaining <= 0:
                return {"status": "timeout", "timeout_seconds": timeout_seconds, "code_started": False}
            execution_started = time.monotonic()
            interrupt_failed = False
            try:
                res: CellResult = await managed.client.execute(code, timeout_s=remaining)
            except KernelTimeoutInterruptError:
                interrupt_failed = True
                self._cancel_debounce(managed)
                res = CellResult(cell_id=f"timeout-{uuid.uuid4().hex[:8]}", status="error", timed_out=True)
            elapsed_ms = int((time.monotonic() - execution_started) * 1000)
            managed.last_used_at = time.time()

            status = "timeout" if res.timed_out else res.status
            out: dict[str, Any] = {"status": status}
            if status == "timeout":
                effective_limit = timeout_seconds if deadline is not None else remaining
                out["timeout_seconds"] = effective_limit
                if interrupt_failed:
                    out["interrupt_failed"] = True
                    out["kernel_recycled"] = True
                if _should_emit_bash_timeout_note(code, timeout_seconds, effective_limit):
                    out["bash_timeout_note"] = True
            if managed.pending_state_loss:
                out["state_loss"] = "The previous kernel exited. Its live state was lost because no snapshot was restored."
                managed.pending_state_loss = False
            if managed.snapshot_protected:
                if not managed.snapshot_warning_sent:
                    out["snapshot_warning"] = _SNAPSHOT_PROTECTION_MESSAGE
                    managed.snapshot_warning_sent = True
                    managed.snapshot_reminder_count = 0
                else:
                    managed.snapshot_reminder_count += 1
                    if managed.snapshot_reminder_count <= 3 or (managed.snapshot_reminder_count - 3) % 20 == 0:
                        out["snapshot_warning"] = _SNAPSHOT_PROTECTION_REMINDER
            elif self.auto_snapshot and not res.timed_out:
                self._cancel_debounce(managed)
                heavy = (
                    managed.last_snapshot_bytes >= self.heavy_snapshot_bytes
                    or managed.last_snapshot_ms >= self.heavy_snapshot_ms
                )
                if not heavy:
                    snapshot, manifest = snapshot_paths(self.data_dir, storage)
                    snap_started = time.monotonic()
                    try:
                        saved = await self._save_snapshot(managed, snapshot, manifest)
                    except Exception as exc:
                        out["snapshot_error"] = f"{type(exc).__name__}: {exc}"
                    else:
                        managed.last_snapshot_ms = (time.monotonic() - snap_started) * 1000.0
                        if saved.get("status") != "ok":
                            out["snapshot_error"] = saved.get("reason") or "Kernel could not save the snapshot"
                        else:
                            managed.last_snapshot_bytes = int(saved.get("bytes", 0))
                            managed.snapshot_dirty = False
                            out.update(managed.auto_save_notice(saved.get("skipped", []), manifest))
                else:
                    managed.snapshot_dirty = True
                    self._schedule_debounce(key, managed)
            if managed.pending_restore_notice is not None:
                out["restored"] = managed.pending_restore_notice
                managed.pending_restore_notice = None
            if res.error is None and not res.timed_out:
                if managed.style_hints_sent < 2:
                    managed.cells_since_style_hint += 1
                    if managed.cells_since_style_hint >= 3 and (hint := _compact_cell_hint(code)):
                        managed.style_hints_sent += 1
                        managed.cells_since_style_hint = 0
                        managed.style_repeats_since_hint = 0
                        out["style_hint"] = hint
                elif (hint := _compact_cell_hint(code)) and managed.should_emit_repeat_hint("style", first_immediate=0, every=5):
                    out["style_hint"] = hint

        if res.error is not None:
            out["error"] = res.error
        if res.error is None and not res.timed_out:
            for frame in res.displays:
                payload = frame.get(IMPORT_HINT_MIME)
                if isinstance(payload, dict) and isinstance(names := payload.get("names"), list) and names:
                    shown = ", ".join(str(name) for name in names[:6])
                    if len(names) > 6:
                        shown += ", ..."
                    if managed.should_emit_repeat_hint("import"):
                        tail = (
                            "Import only new names in later cells."
                            if payload.get("mixed")
                            else "Skip re-importing these in later cells."
                        )
                        out["import_hint"] = f"Redundant import (already in kernel): {shown}. {tail}"
                    break
            for frame in res.displays:
                if frame.get(SUBPROCESS_HINT_MIME) is True:
                    if managed.should_emit_repeat_hint("subprocess"):
                        out["subprocess_hint"] = "Prefer await bash(...) for shell commands so guards, timeouts, and output caps apply."
                    break
            for frame in res.displays:
                payload = frame.get(REREAD_HINT_MIME)
                if isinstance(payload, dict) and isinstance(fname := payload.get("name"), str) and fname:
                    if managed.should_emit_repeat_hint("reread"):
                        out["reread_hint"] = f"Already read unchanged file ({fname}) in this kernel. Reuse the variable instead of re-reading."
                    break
        for frame in res.displays:
            hint = frame.get(REUSE_HINT_MIME)
            if isinstance(hint, str) and hint.strip():
                out["reuse_hint"] = hint
                break

        out = _output_receipt(out, res, self.data_dir / "overflow" / storage, self.max_output_chars)
        is_truncated = bool(out.get("truncated"))
        output_truncated = is_truncated and bool(out.get("output_truncated", True))
        if output_truncated and res.error is None and not res.timed_out and _is_bulk_print(code):
            if managed.should_emit_repeat_hint("overflow"):
                out["overflow_hint"] = "Avoid printing full .text or json.dumps(...); print len, keys, or slices."
        details_truncated = is_truncated and bool(out.get("details_truncated", False))

        self._recorded_kernels.add(key)
        self._history.append(
            CellHistoryEntry(
                cell_id=res.cell_id,
                kernel=key,
                code_preview=code.strip().splitlines()[0][:120] if code.strip() else "",
                status=status,
                duration_ms=elapsed_ms,
                total_duration_ms=int((time.monotonic() - service_started) * 1000),
                timestamp=time.time(),
                truncated=output_truncated,
                details_truncated=details_truncated,
            )
        )
        if len(self._history) > _HISTORY_CAPACITY:
            self._history = self._history[-_HISTORY_CAPACITY:]
        return out

    @staticmethod
    def _record_snapshot_name(managed: ManagedKernel, snapshot: Path) -> None:
        if managed.storage.parent != Path("."):
            marker = snapshot.with_suffix(".name")
            if marker.is_file():
                if marker.read_bytes() != managed.name.encode("utf-8"):
                    raise ValueError("Snapshot name record does not match the requested kernel")
            else:
                marker.parent.mkdir(parents=True, exist_ok=True)
                temp = tempfile.NamedTemporaryFile(dir=marker.parent, delete=False)
                try:
                    with temp:
                        temp.write(managed.name.encode("utf-8"))
                    os.replace(temp.name, marker)
                finally:
                    Path(temp.name).unlink(missing_ok=True)

    @staticmethod
    def _cancel_debounce(managed: ManagedKernel) -> None:
        task = managed.debounce_task
        managed.debounce_task = None
        if task is not None and not task.done():
            task.cancel()

    def _schedule_debounce(self, key: str, managed: ManagedKernel) -> None:
        self._cancel_debounce(managed)

        async def _flush() -> None:
            try:
                await asyncio.sleep(self.auto_snapshot_debounce_s)
                async with self._locks.setdefault(key, asyncio.Lock()):
                    if (
                        self._kernels.get(key) is not managed
                        or not managed.client.alive
                        or not managed.snapshot_dirty
                        or managed.snapshot_protected
                        or not self.auto_snapshot
                    ):
                        return
                    snapshot, manifest = snapshot_paths(self.data_dir, managed.storage)
                    snap_started = time.monotonic()
                    try:
                        saved = await self._save_snapshot(managed, snapshot, manifest)
                    except Exception:
                        return
                    managed.last_snapshot_ms = (time.monotonic() - snap_started) * 1000.0
                    if saved.get("status") == "ok":
                        managed.last_snapshot_bytes = int(saved.get("bytes", 0))
                        managed.snapshot_dirty = False
            except asyncio.CancelledError:
                return
            finally:
                if managed.debounce_task is asyncio.current_task():
                    managed.debounce_task = None

        managed.debounce_task = asyncio.create_task(_flush())

    async def _save_snapshot(self, managed: ManagedKernel, snapshot: Path, manifest: Path) -> dict[str, Any]:
        self._record_snapshot_name(managed, snapshot)
        return await managed.client.snapshot(snapshot, manifest)

    async def _restart_kernel(
        self,
        key: str,
        cwd: Path | None,
        *,
        extra_env: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        async with self._locks.setdefault(key, asyncio.Lock()):
            original = self._kernels.get(key)
            if original is None or not original.client.alive:
                return {"kernel": key, "status": "error", "original_kept": False,
                        "error": "This service has no active process for this kernel. Open it in its owning session."}
            self._cancel_debounce(original)
            refusal = {"kernel": key, "status": "error", "original_kept": True}
            if original.snapshot_protected:
                return {**refusal, "error": _SNAPSHOT_PROTECTION_MESSAGE}

            snapshot, manifest = snapshot_paths(self.data_dir, original.storage)
            replacement = None
            try:
                requested = self._resolve_requested_cwd(cwd, original.cwd) if cwd is not None else original.cwd
                # A crash during a refused restart must not flush unverified variables to the public pair.
                prepare = (
                    "__import__('python_repl_core._prime_seam', fromlist=['clear_last_snapshot_target'])"
                    ".clear_last_snapshot_target()"
                )
                if requested is not None and requested != original.cwd:
                    if not requested.is_dir():
                        raise NotADirectoryError(requested)
                    work_dir = requested
                    await _control_cell(original.client, prepare, "Preparing the live kernel for restart")
                else:
                    where = await _control_cell(
                        original.client, prepare + "\n__import__('builtins').print(__import__('json').dumps(__import__('os').getcwd()))",
                        "Reading the live kernel directory",
                    )
                    work_dir = Path(json.loads(where.stdout))
                snapshot.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.TemporaryDirectory(prefix=".restart-", dir=snapshot.parent, ignore_cleanup_errors=True) as directory:
                    staged = SnapshotPair(Path(directory) / snapshot.name, Path(directory) / manifest.name)
                    await _control_cell(
                        original.client,
                        "__import__('python_repl_core.snapshot_store', fromlist=['write_restart_snapshot'])"
                        f".write_restart_snapshot(__import__('builtins').globals(), {str(staged.payload)!r}, {str(staged.manifest)!r})",
                        "Saving the private restart snapshot",
                    )
                    saved = read_manifest(staged)
                    saved_names = saved.get("savedNames")
                    if not isinstance(saved_names, list) or not isinstance(saved.get("skipped"), list):
                        return {**refusal, "error": "The snapshot did not report which variables it saved or skipped."}
                    if saved["skipped"]:
                        return {**refusal, "error": "Some variables could not be saved.", "skipped": saved["skipped"]}

                    replacement = await self._start_kernel(
                        key, original.storage, original.ownership, work_dir, replacing=original, restore_from=staged,
                        extra_env=extra_env,
                    )
                    report = replacement.pending_restore_notice or {}
                    restored = report.get("restored_names", [])
                    if not report.get("restored") or sorted(restored) != sorted(saved_names):
                        return {**refusal, "error": report.get("reason") or "The new kernel could not restore every saved variable.",
                                "failed": report.get("failed", [])}
                    self._record_snapshot_name(original, snapshot)
                    target = SnapshotPair(snapshot, manifest)
                    while not try_publish_prepared_snapshot(target, staged):
                        await asyncio.sleep(0.05)
                    report["snapshot_path"] = str(snapshot)
                    replacement.cwd = requested
                    self._kernels[key] = replacement
            except Exception as exc:
                return {**refusal, "error": f"{type(exc).__name__}: {exc}"}
            finally:
                if replacement is not None and self._kernels[key] is original:
                    await self._close_for_restart(replacement.client)

            try:
                await self._close_for_restart(original.client)
            except asyncio.CancelledError:
                # The pointer and the live process already changed together; report the committed result.
                pass
            return {"kernel": key, "status": "ok", "restored": restored,
                    **{field: report[field] for field in ("shadowed_bindings", "binding_warning") if field in report}}

    @staticmethod
    async def _close_for_restart(client: KernelClient) -> None:
        # Keep ownership and the per-name lock until the retiring process exits, even on cancellation.
        closing = asyncio.create_task(client.shutdown())
        try:
            await asyncio.shield(closing)
        except asyncio.CancelledError:
            await closing
            raise

    async def kernel_state(
        self,
        action: str,
        *,
        kernel: str = "default",
        cwd: Path | None = None,
        extra_env: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        key, storage = self._kernel_identity(kernel)

        if action == "history":
            return {"kernel": key, "history": self._recent_history(key), "history_capacity": _HISTORY_CAPACITY,
                    "recorded": key in self._recorded_kernels}

        if action == "list":
            def _belongs(name: str) -> bool:
                if key == "default" or name == key:
                    return True
                return ":" not in key and "__" not in key and name.startswith((f"{key}:", f"{key}__"))

            saved = sorted(name for name in self._saved_names() if _belongs(name))
            return {
                "active_kernels": [
                    {
                        "name": k.name,
                        "alive": k.client.alive,
                        "python": k.client.python_version,
                        **k.skill_status(),
                    }
                    for k in self._kernels.values()
                    if _belongs(k.name)
                ],
                "saved_snapshots": saved,
            }

        if action == "restart":
            # MCP can cancel at every await. The task owns the name lock through candidate cleanup.
            restarting = asyncio.create_task(self._restart_kernel(key, cwd, extra_env=extra_env))
            try:
                return await asyncio.shield(restarting)
            except asyncio.CancelledError:
                restarting.cancel()
                raise

        async with self._locks.setdefault(key, asyncio.Lock()):
            if action == "reset":
                existing = self._kernels.get(key)
                if existing:
                    self._cancel_debounce(existing)
                    ownership = existing.ownership
                    try:
                        await existing.client.shutdown()
                    except BaseException:
                        ownership.close()
                        del self._kernels[key]
                        raise
                    del self._kernels[key]
                else:
                    ownership = self._acquire_ownership(key, storage)

                def clear_snapshot() -> None:
                    with ownership:
                        snapshot, manifest = snapshot_paths(self.data_dir, storage)
                        reset_snapshot(snapshot, manifest)
                        if storage.parent != Path("."):
                            snapshot.with_suffix(".name").unlink(missing_ok=True)

                # Cancellation may release the asyncio lock while another process still has a read open.
                # The worker retains ownership until it has removed this kernel's files.
                try:
                    worker = asyncio.create_task(asyncio.to_thread(clear_snapshot))
                except BaseException:
                    ownership.close()
                    raise
                try:
                    await asyncio.shield(worker)
                except asyncio.CancelledError:
                    worker.add_done_callback(lambda task: None if task.cancelled() else task.exception())
                    raise
                return {"kernel": key, "status": "reset"}

            managed = await self._ensure_kernel(key, storage, cwd=cwd, extra_env=extra_env)
            if action == "vars":
                return {"kernel": key, "names": await _user_names(managed.client)}

            snap_path, manifest_path = snapshot_paths(self.data_dir, storage)
            if action == "snapshot":
                self._cancel_debounce(managed)
                if managed.snapshot_protected:
                    return {"kernel": key, "status": "error", "error": _SNAPSHOT_PROTECTION_MESSAGE}
                snap_started = time.monotonic()
                done = await self._save_snapshot(managed, snap_path, manifest_path)
                managed.last_snapshot_ms = (time.monotonic() - snap_started) * 1000.0
                if done.get("status") == "ok":
                    managed.last_snapshot_bytes = int(done.get("bytes", 0))
                    managed.snapshot_dirty = False
                return {"kernel": key, "snapshot_path": str(snap_path), **done}

            if action == "restore":
                self._cancel_debounce(managed)
                was_protected = managed.snapshot_protected
                managed.snapshot_protected = True
                done = await managed.client.restore(snap_path)
                if done.get("reason") == "snapshot not found":
                    managed.snapshot_protected = was_protected
                    return {"kernel": key, "status": "error", "error": f"No snapshot found at {snap_path}"}
                if done.get("status") != "ok" or done.get("reason"):
                    status = "error"
                    if not was_protected:
                        managed.snapshot_warning_sent = False
                        managed.snapshot_reminder_count = 0
                elif done.get("failed"):
                    status = "partial"
                    if not was_protected:
                        managed.snapshot_warning_sent = False
                        managed.snapshot_reminder_count = 0
                else:
                    status = "ok"
                    managed.snapshot_protected = False
                    managed.snapshot_warning_sent = False
                    managed.snapshot_reminder_count = 0
                    managed.snapshot_dirty = False
                    managed.last_snapshot_bytes = 0
                    managed.last_snapshot_ms = 0.0
                managed.pending_restore_notice = None
                manifest = done.pop("snapshot_manifest", {})
                done.pop("snapshot_skipped", None)
                done.update(await _restored_binding_details(managed.client, done.get("restored", [])))
                return {"kernel": key, "snapshot_path": str(snap_path), **done, "status": status,
                        "saved_names": manifest.get("savedNames", []), "skipped": manifest.get("skipped", []),
                        **_name_warning(key, storage)}

            raise ValueError(f"Unknown kernel_state action: {action!r}")

    def _recent_history(self, kernel: str | None) -> list[dict[str, Any]]:
        source = self._history if kernel is None else [h for h in self._history if h.kernel == kernel]
        return [
            {
                "cell_id": h.cell_id,
                "kernel": h.kernel,
                "code_preview": h.code_preview,
                "status": h.status,
                "duration_ms": h.duration_ms,
                "total_duration_ms": h.total_duration_ms,
                "truncated": h.truncated,
                "details_truncated": h.details_truncated,
            }
            for h in reversed(source[-_OVERVIEW_HISTORY_LIMIT:])
        ]

    def get_overview(self, *, kernel: str | None = None) -> dict[str, Any]:
        selected = kernel if isinstance(kernel, str) and kernel else None
        overview: dict[str, Any] = {
            "kernels": [
                {
                    "name": k.name,
                    "alive": k.client.alive,
                    "python": k.client.python_version,
                    **k.skill_status(),
                    "last_used_at": k.last_used_at,
                }
                for k in self._kernels.values()
            ] + [
                {"name": name, "alive": False, "python": "", "skills_loaded": [], "last_used_at": None}
                for name in sorted(self._saved_names() - self._kernels.keys())
            ],
            "history": self._recent_history(selected),
            "history_capacity": _HISTORY_CAPACITY,
            "history_kernels": list(dict.fromkeys(h.kernel for h in reversed(self._history))),
        }
        if selected is not None:
            overview["history_filter"] = selected
            overview["history_filter_recorded"] = selected in self._recorded_kernels
        return overview

    async def _try_reclaim_kernel(self, key: str, managed: ManagedKernel, *, reason: str) -> bool:
        lock = self._locks.setdefault(key, asyncio.Lock())
        if lock.locked():
            _LOGGER.debug("Skip %s reclaim for %s: kernel lock busy", reason, key)
            return False
        async with lock:
            current = self._kernels.get(key)
            if current is not managed or not managed.client.alive:
                return False
            self._cancel_debounce(managed)
            try:
                probe = await _control_cell(
                    managed.client,
                    "__import__('rlm.repl', fromlist=['emit']).emit({"
                    f"{_IDLE_BLOCKERS_MIME!r}: "
                    "__import__('python_repl_core.idle', fromlist=['blockers']).blockers()"
                    "})",
                    "Checking idle kernel blockers",
                    timeout_s=5.0,
                )
            except Exception as exc:
                _LOGGER.debug("Skip %s reclaim for %s: blocker probe failed (%s)", reason, key, exc)
                return False
            blockers = _display_value(probe, _IDLE_BLOCKERS_MIME)
            if blockers != []:
                _LOGGER.info("Skip %s reclaim for %s: blocked by %r", reason, key, blockers)
                return False
            snapshot, manifest = snapshot_paths(self.data_dir, managed.storage)
            if self.auto_snapshot and not managed.snapshot_protected and (
                managed.snapshot_dirty or not has_snapshot(snapshot, manifest)
            ):
                try:
                    saved = await self._save_snapshot(managed, snapshot, manifest)
                except Exception as exc:
                    _LOGGER.warning("Skip %s reclaim for %s: snapshot save raised (%s)", reason, key, exc)
                    return False
                if saved.get("status") != "ok":
                    _LOGGER.warning("Skip %s reclaim for %s: snapshot save failed (%s)", reason, key, saved)
                    return False
                managed.snapshot_dirty = False
            await managed.client.shutdown()
            if self.auto_snapshot:
                compact_snapshot(snapshot, manifest)
            managed.ownership.close()
            del self._kernels[key]
            _LOGGER.info("Reclaimed kernel %s (%s)", key, reason)
            return True

    async def _evict_excess_kernels(self, *, exclude_key: str | None = None) -> list[str]:
        if self.max_active_kernels is None or self.max_active_kernels <= 0:
            return []
        evicted: list[str] = []
        candidates = sorted(
            (
                (managed.last_used_at, key, managed)
                for key, managed in list(self._kernels.items())
                if key != exclude_key and managed.client.alive
            ),
            key=lambda item: item[0],
        )
        for _, key, managed in candidates:
            if len(self._kernels) <= self.max_active_kernels:
                break
            if await self._try_reclaim_kernel(key, managed, reason="lru-cap"):
                evicted.append(key)
        return evicted

    async def reclaim_idle(self) -> list[str]:
        """Shut down idle kernels that have no live background tasks, threads, or child processes."""
        reclaimed: list[str] = []
        if self.idle_timeout_s is not None:
            now = time.time()
            for key, managed in list(self._kernels.items()):
                if now - managed.last_used_at < self.idle_timeout_s:
                    continue
                if await self._try_reclaim_kernel(key, managed, reason="idle-timeout"):
                    reclaimed.append(key)
        reclaimed.extend(await self._evict_excess_kernels())
        return reclaimed

    def _try_lock_storage(self, storage: Path) -> BinaryIO | None:
        return core_try_lock_storage(self.data_dir, storage)

    @staticmethod
    def _snapshot_disk_usage(snap_path: Path, man_path: Path) -> tuple[int, float]:
        return core_snapshot_disk_usage(snap_path, man_path)

    @staticmethod
    def _delete_snapshot_files(storage: Path, snap_path: Path, man_path: Path) -> None:
        core_delete_snapshot_files(storage, snap_path, man_path)

    def gc_storage(self) -> dict[str, int]:
        """Compact and evict expired/excess unlocked snapshots, overflow captures, locks, and AGY routing files."""
        result = core_gc_storage(
            self.data_dir,
            active_storages={k.storage for k in self._kernels.values()},
            snapshot_ttl_days=self.snapshot_ttl_days,
            max_snapshot_disk_bytes=self.max_snapshot_disk_bytes,
            overflow_ttl_days=self.overflow_ttl_days,
            max_overflow_disk_bytes=self.max_overflow_disk_bytes,
            lock_ttl_days=self.lock_ttl_days,
            named_dir=NAMED_DIR,
            extra_dirs=(
                StateDirRule(
                    path=self.data_dir / "routing-guidance",
                    ttl_days=self.routing_ttl_days,
                    key="routing-guidance",
                ),
                StateDirRule(
                    path=self.data_dir / "session-routing" / "workspaces",
                    ttl_days=self.routing_ttl_days,
                    key="session-routing-workspaces",
                ),
                StateDirRule(
                    path=self.data_dir / "recovery",
                    ttl_days=self.recovery_ttl_days,
                    recursive=True,
                    prune_empty_dirs=True,
                    key="recovery",
                ),
            ),
        )
        extra_by_dir = result["extra_by_dir"]
        return {
            "snapshots_deleted": result["snapshots_deleted"],
            "overflow_deleted": result["overflow_deleted"],
            "locks_deleted": result["locks_deleted"],
            "routing_deleted": extra_by_dir.get("routing-guidance", 0) + extra_by_dir.get("session-routing-workspaces", 0),
            "recovery_deleted": extra_by_dir.get("recovery", 0),
        }

    def start_maintenance(self, *, idle_interval_s: float = 60.0, gc_interval_s: float = 3600.0) -> None:
        if self._maintenance_task is not None and not self._maintenance_task.done():
            return

        async def _loop() -> None:
            last_gc = time.monotonic()
            try:
                while True:
                    await asyncio.sleep(idle_interval_s)
                    with suppress(Exception):
                        await self.reclaim_idle()
                    now = time.monotonic()
                    if now - last_gc >= gc_interval_s:
                        with suppress(Exception):
                            await asyncio.to_thread(self.gc_storage)
                        last_gc = time.monotonic()
            except asyncio.CancelledError:
                return

        self._maintenance_task = asyncio.create_task(_loop())

    async def shutdown_all(self) -> None:
        if self._maintenance_task is not None and not self._maintenance_task.done():
            self._maintenance_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._maintenance_task
            self._maintenance_task = None
        # Include in-flight starts and serialize each close with its final execution/save.
        for key, lock in list(self._locks.items()):
            managed = self._kernels.get(key)
            if managed:
                self._cancel_debounce(managed)
            async with lock:
                managed = self._kernels.get(key)
                if managed:
                    self._cancel_debounce(managed)
                    if (
                        self.auto_snapshot
                        and managed.snapshot_dirty
                        and not managed.snapshot_protected
                        and managed.client.alive
                    ):
                        snapshot, manifest = snapshot_paths(self.data_dir, managed.storage)
                        with suppress(Exception):
                            await self._save_snapshot(managed, snapshot, manifest)
                            managed.snapshot_dirty = False
                    await managed.client.shutdown()
                    if self.auto_snapshot:
                        snapshot, manifest = snapshot_paths(self.data_dir, managed.storage)
                        compact_snapshot(snapshot, manifest)
                    managed.ownership.close()
                    del self._kernels[key]
