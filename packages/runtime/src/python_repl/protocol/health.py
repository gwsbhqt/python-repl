"""Lightweight server health status persistence for hook diagnostics."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

HEALTH_FILENAME = "server-health.json"


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def write_server_health(
    data_dir: Path,
    *,
    status: str,
    started_at: float | None = None,
    source_mtime: float | None = None,
    error: str | None = None,
    pid: int | None = None,
) -> None:
    """Atomically write server health status; never raises on I/O errors."""
    now = time.time()
    resolved_pid = os.getpid() if pid is None else pid
    payload = {
        "pid": resolved_pid,
        "started_at": now if started_at is None else started_at,
        "updated_at": now,
        "source_mtime": source_mtime,
        "status": status,
        "error": error[:300] if isinstance(error, str) and error else None,
    }
    target = data_dir / HEALTH_FILENAME
    tmp = data_dir / f".{HEALTH_FILENAME}.tmp.{resolved_pid}"
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        os.replace(tmp, target)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def check_server_health(data_dir: Path) -> dict[str, Any]:
    """Read server health status and verify PID liveness."""
    unknown = {"healthy": None, "pid": None, "pid_alive": False, "status": "unknown", "error": None}
    target = data_dir / HEALTH_FILENAME
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return unknown
    if not isinstance(raw, dict):
        return unknown
    pid = raw.get("pid")
    if type(pid) is not int:
        return unknown
    status = raw.get("status")
    if not isinstance(status, str) or not status:
        return unknown
    error = raw.get("error")
    if not isinstance(error, str):
        error = None
    pid_alive = _is_pid_alive(pid)
    return {
        "healthy": pid_alive and status == "ready",
        "pid": pid,
        "pid_alive": pid_alive,
        "status": status if pid_alive else "dead",
        "error": error,
    }
