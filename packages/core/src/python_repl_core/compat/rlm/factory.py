"""`rlm.factory` — Shared compatibility shim for vendored Prime `rlm/repl.py`."""

from __future__ import annotations

from typing import Any

__all__ = ["ACTIVITY_ACTIONS", "ACTIVITY_TIMEOUT_MS_CAP", "boot_arm_persisted_runs", "schedule_activity"]

ACTIVITY_ACTIONS: tuple[str, ...] = ()
ACTIVITY_TIMEOUT_MS_CAP = 0


def boot_arm_persisted_runs() -> None:
    """No-op: this host does not run Prime persisted factories."""
    return None


def schedule_activity(request: dict[str, Any]) -> None:
    raise RuntimeError("factory_activity is not supported in this host")
