"""`rlm.file_guard` — Shared compatibility shim for vendored Prime `rlm/repl.py`.

Keeps `rlm.repl` unmodified without installing Prime's global `sys.addaudithook`
observer (this host enforces file rules in its own workbench tools).
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from typing import Any

__all__ = ["enter_suppress", "exit_suppress", "install", "suppress"]


def install() -> None:
    return None


def enter_suppress() -> None:
    return None


def exit_suppress(token: Any) -> None:
    return None


@contextlib.contextmanager
def suppress() -> Iterator[None]:
    yield
