"""Kernel state models, control-cell helpers, and path/mtime utilities."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import sys
import time
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO

import python_repl_core
from python_repl_core.kernel_client import CellResult, KernelClient, KernelProtocolError
from python_repl_core.output_budget import bound_text
from python_repl_core.skill_discovery import SkillEntry
from python_repl_core.snapshot_store import filter_actionable_skipped

from .bootstrap import SKILL_RETRY_MIME, SNAPSHOT_BUILTINS

_UUID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
_LEGACY_NAME_WARNING = (
    "This flat snapshot was opened by its exact disk spelling. Its original kernel name was not recorded."
)
_CONTROL_TIMEOUT_SECONDS = 30.0
_BOOTSTRAP_REPORT_MIME = "application/vnd.python-repl.bootstrap+json"
_IDLE_BLOCKERS_MIME = "application/vnd.python-repl.idle-blockers+json"
_SNAPSHOT_PROTECTION_MESSAGE = (
    "Saving is paused because the previous snapshot could not be fully restored. "
    'Call kernel_state(action="restore") once its dependencies are available, or kernel_state(action="reset") to discard that snapshot. '
    'Pass existing variable names to save_copy, e.g. await repl.save_copy("rows") if rows is in this kernel. The receipt gives the copy ID.'
)
_SNAPSHOT_PROTECTION_REMINDER = (
    'Saving is still paused because the previous snapshot is protected; call kernel_state(action="restore") or kernel_state(action="reset") when ready.'
)
_HISTORY_CAPACITY = 100
_OVERVIEW_HISTORY_LIMIT = 20


def _name_warning(name: str, storage: Path) -> dict[str, str]:
    if storage.parent == Path(".") and name != "default" and not _UUID.fullmatch(name):
        return {"legacy_name_warning": _LEGACY_NAME_WARNING}
    return {}


async def _control_cell(
    client: KernelClient,
    code: str,
    operation: str,
    *,
    timeout_s: float | None = None,
    runtime_bootstrap: bool = True,
) -> CellResult:
    if timeout_s is None:
        mgr_mod = sys.modules.get("python_repl.manager")
        timeout_s = getattr(mgr_mod, "_CONTROL_TIMEOUT_SECONDS", _CONTROL_TIMEOUT_SECONDS) if mgr_mod is not None else _CONTROL_TIMEOUT_SECONDS
    result = await client.execute(code, timeout_s=timeout_s, runtime_bootstrap=runtime_bootstrap)
    if result.timed_out:
        raise KernelProtocolError(f"{operation} timed out")
    if result.status != "ok":
        error = result.error or {}
        raise KernelProtocolError(f"{operation} failed: {error.get('ename', 'Error')}: {error.get('evalue', result.status)}")
    return result


def _display_value(result: CellResult, mime: str) -> Any:
    return next((frame[mime] for frame in reversed(result.displays) if mime in frame), None)


def _bootstrap_value(result: CellResult) -> Any:
    return _display_value(result, _BOOTSTRAP_REPORT_MIME)


async def _user_names(client: KernelClient) -> list[str]:
    reply = await client.list_names()
    names = reply.get("names")
    if reply.get("status") != "ok" or not isinstance(names, list):
        raise KernelProtocolError(reply.get("reason") or "The kernel did not confirm its variable list.")
    return names


async def _restored_binding_details(client: KernelClient, restored_names: list[str]) -> dict[str, Any]:
    candidates = SNAPSHOT_BUILTINS.intersection(restored_names)
    if not candidates:
        return {}
    # The kernel's variable list excludes bindings that still hold the installed object.
    if not client.alive:
        raise KernelProtocolError("Kernel exited while restoring bindings.")
    try:
        live = await _user_names(client)
    except (KernelProtocolError, OSError):
        if not client.alive:
            raise
        return {"binding_warning": f"Could not confirm which restored names shadow built-ins ({', '.join(sorted(candidates))})."}
    shadowed = sorted(candidates.intersection(live))
    return {"shadowed_bindings": shadowed} if shadowed else {}


def _default_vendor_dir() -> Path:
    candidates: list[Path] = []
    explicit = os.environ.get("PYTHON_REPL_VENDOR_DIR", "").strip()
    if explicit:
        candidates.append(Path(explicit).expanduser())
    for env_name in ("PYTHON_REPL_PROJECT_ROOT", "AGY_REPL_PROJECT_ROOT"):
        root = os.environ.get(env_name, "").strip()
        if root:
            candidates.append(Path(root).expanduser() / "_bundled" / "vendor" / "prime")
    core_pkg = Path(python_repl_core.__file__).resolve()
    candidates.extend([
        core_pkg.parent / "vendor" / "prime",
        core_pkg.parents[2] / "vendor" / "prime",
        Path(__file__).resolve().parents[3] / "_bundled" / "vendor" / "prime",
    ])
    for candidate in candidates:
        if (candidate / "rlm" / "repl.py").is_file():
            return candidate
    raise FileNotFoundError("Could not locate vendored Prime kernel in configured or workspace vendor paths.")


def _default_compat_dir() -> Path:
    return Path(python_repl_core.__file__).resolve().parent / "compat"


def _max_source_mtime() -> float:
    latest = 0.0
    pkg_root = Path(__file__).resolve().parent
    core_root = Path(python_repl_core.__file__).resolve().parent
    for root in (pkg_root, pkg_root / "workbench", pkg_root / "guards", pkg_root / "protocol", core_root):
        for path in root.glob("*.py"):
            with suppress(OSError):
                latest = max(latest, path.stat().st_mtime)
    return latest


_STARTUP_SOURCE_MTIME = _max_source_mtime()


def _default_data_dir() -> Path:
    env_dir = os.environ.get("PYTHON_REPL_DATA_DIR") or os.environ.get("PLUGIN_DATA") or os.environ.get("AGY_PYTHON_REPL_DATA")
    if env_dir:
        return Path(env_dir).expanduser()
    return Path.home() / ".local" / "share" / "python-repl"


@dataclass(slots=True)
class CellHistoryEntry:
    cell_id: str
    kernel: str
    code_preview: str
    status: str
    duration_ms: int
    total_duration_ms: int
    timestamp: float
    truncated: bool = False
    details_truncated: bool = False


@dataclass(slots=True)
class ManagedKernel:
    name: str
    storage: Path
    ownership: BinaryIO
    client: KernelClient
    cwd: Path | None
    skill_entries: list[SkillEntry]
    extra_env: dict[str, str] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)
    last_used_at: float = field(default_factory=time.time)
    skill_report: dict[str, Any] = field(default_factory=dict)
    pending_restore_notice: dict[str, Any] | None = None
    pending_state_loss: bool = False
    snapshot_protected: bool = False
    snapshot_warning_sent: bool = False
    snapshot_reminder_count: int = 0
    last_skipped_digest: bytes | None = None
    reported_skip_reasons: set[str] = field(default_factory=set)
    last_snapshot_bytes: int = 0
    last_snapshot_ms: float = 0.0
    snapshot_dirty: bool = False
    debounce_task: asyncio.Task[None] | None = None
    style_hints_sent: int = 0
    cells_since_style_hint: int = 3
    style_repeats_since_hint: int = 0
    import_hints_sent: int = 0
    import_repeats_since_hint: int = 0
    subprocess_hints_sent: int = 0
    subprocess_repeats_since_hint: int = 0
    reread_hints_sent: int = 0
    reread_repeats_since_hint: int = 0
    overflow_hints_sent: int = 0
    overflow_repeats_since_hint: int = 0

    def should_emit_repeat_hint(self, prefix: str, *, first_immediate: int = 2, every: int = 5) -> bool:
        sent_attr = f"{prefix}_hints_sent"
        since_attr = f"{prefix}_repeats_since_hint"
        sent = getattr(self, sent_attr)
        if sent < first_immediate:
            setattr(self, sent_attr, sent + 1)
            setattr(self, since_attr, 0)
            return True
        since = getattr(self, since_attr) + 1
        if since >= every:
            setattr(self, sent_attr, sent + 1)
            setattr(self, since_attr, 0)
            return True
        setattr(self, since_attr, since)
        return False

    def auto_save_notice(self, skipped: list[dict[str, str]], manifest: Path) -> dict[str, Any]:
        skipped = filter_actionable_skipped(skipped)
        digest = None
        if skipped:
            # Snapshot records follow binding order. The same names and reasons are one notice in any order.
            summary = hashlib.sha256()
            for item in sorted(skipped, key=lambda record: record["name"]):
                pair = json.dumps([item["name"], item["reason"]], ensure_ascii=False)
                summary.update(pair.encode("utf-8", errors="surrogatepass"))
            digest = summary.digest()
        if self.last_skipped_digest == digest:
            return {}
        self.last_skipped_digest = digest
        self.reported_skip_reasons.intersection_update(item["reason"] for item in skipped)
        notice: dict[str, Any] = {
            "snapshot_skipped_count": len(skipped),
            "snapshot_skipped_names": [bound_text(item["name"], max_chars=96).text for item in skipped[:3]],
            "snapshot_manifest": str(manifest),
        }
        for item in skipped:
            reason = item["reason"]
            if reason not in self.reported_skip_reasons:
                self.reported_skip_reasons.add(reason)
                notice["snapshot_skipped_example"] = {
                    "name": bound_text(item["name"], max_chars=96).text,
                    "reason": bound_text(reason, max_chars=256).text,
                }
                break
        return notice

    def apply_skill_retry(self, display: dict[str, Any]) -> None:
        update = display.get(SKILL_RETRY_MIME)
        if not isinstance(update, dict) or "error" not in update:
            return
        name, error = update.get("import_name"), update["error"]
        failed, loaded = self.skill_report["failed"], self.skill_report["loaded"]
        if not isinstance(name, str) or (name not in failed and name not in loaded):
            return
        if error is None and name in failed:
            loaded.append(name)
            loaded.sort()
            del failed[name]
        elif isinstance(error, str):
            if name in loaded:
                loaded.remove(name)
            failed[name] = error

    def skill_status(self) -> dict[str, Any]:
        failed = self.skill_report.get("failed", {})
        return {"skills_loaded": self.skill_report.get("loaded", []), **({"skills_failed": failed.copy()} if failed else {})}
