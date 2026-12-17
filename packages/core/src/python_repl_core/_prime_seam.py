"""Thin boundary for private symbol access into the vendored Prime `rlm.repl` kernel."""
from __future__ import annotations

from collections.abc import Callable, Iterable
from types import ModuleType
from typing import Any


def _prime() -> ModuleType:
    import rlm.repl as prime

    return prime


def list_user_names(ns: dict[str, Any]) -> list[str]:
    """Return sorted user-defined top-level variable names under Prime's active filter."""
    return _prime()._list_names(ns)


def get_always_skip() -> set[str]:
    """Return Prime's active `_ALWAYS_SKIP` membership container."""
    return _prime()._ALWAYS_SKIP


def get_restore_skip() -> set[str]:
    """Return Prime's active `_RESTORE_SKIP` set."""
    return _prime()._RESTORE_SKIP


def set_always_skip(skip: Any) -> None:
    """Replace Prime's `_ALWAYS_SKIP` membership container."""
    _prime()._ALWAYS_SKIP = skip


def update_restore_skip(names: Iterable[str]) -> None:
    """Add names that snapshot restore must never overwrite in `__main__`."""
    _prime()._RESTORE_SKIP.update(names)


def clear_last_snapshot_target() -> None:
    """Disarm Prime's EOF final-snapshot flush target."""
    _prime()._last_snapshot_target = None


def call_snapshot_state(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """Invoke Prime's currently installed `_snapshot_state` hook."""
    return _prime()._snapshot_state(*args, **kwargs)


def wrap_error_event(
    factory: Callable[[Callable[..., Any]], Callable[..., Any]],
    *,
    marker_attr: str,
) -> None:
    """Idempotently wrap Prime's `_error_event` builder."""
    prime = _prime()
    original = getattr(prime, "_error_event", None)
    if original is None or getattr(original, marker_attr, False):
        return
    wrapped = factory(original)
    setattr(wrapped, marker_attr, True)
    prime._error_event = wrapped


def wrap_compile_cell(
    factory: Callable[[Callable[..., Any]], Callable[..., Any]],
    *,
    marker_attr: str,
) -> None:
    """Idempotently wrap Prime's `_compile_cell` compiler."""
    prime = _prime()
    original = prime._compile_cell
    if getattr(original, marker_attr, False):
        return
    wrapped = factory(original)
    setattr(wrapped, marker_attr, True)
    prime._compile_cell = wrapped
