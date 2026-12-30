"""Bind a desktop REPL call to its conversation before opening a kernel."""

from __future__ import annotations

import json
import math
import os
import sqlite3
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .routing_core import (  # noqa: E402
    SessionRoutingError,
    claim_call_route,
    data_dir_from_env as _data_dir_from_env,
    discard_conversation_calls as _discard_conversation_calls,
    extract_scoped_call,
    finish_call_route,
    insert_call_route,
    lookup_workspace as _lookup_workspace,
    mark_conversation_service,
    record_workspace,
    require_conversation_id as _require_conversation_id,
    require_standalone_directory as _require_standalone_directory,
    resolve_workspace,
    route_token as _route_token_shared,
)

PLUGIN_NAME = "repl"
SERVER_NAME = "repl_py"
SCOPED_TOOLS = ("run", "kernel_state")
ROUTE_PREFIX = "agy-repl-call:"
RELOAD_MESSAGE = (
    "Reload the Python REPL MCP server under Customizations → Installed → MCP Servers, "
    "then retry with the listed conversation server."
)
_LABEL = "The Python REPL"
_ENV_NAMES = ("PLUGIN_DATA", "AGY_PYTHON_REPL_DATA", "PYTHON_REPL_DATA_DIR")


def require_conversation_id(value: object) -> str:
    return _require_conversation_id(value, label=_LABEL)


def data_dir_from_env() -> Path:
    """Resolve the persistent plugin data directory from environment variables."""
    return _data_dir_from_env(PLUGIN_NAME, _ENV_NAMES)


def scope_kernel(raw_kernel: object, conv_id: str) -> str:
    """Scope a kernel name to an Antigravity conversation ID."""
    kernel = raw_kernel if isinstance(raw_kernel, str) and raw_kernel.strip() else "default"
    if kernel in ("default", conv_id):
        return conv_id
    if kernel.startswith(f"{conv_id}:"):
        return kernel
    if kernel.startswith(f"{conv_id}__"):
        return f"{conv_id}:{kernel.removeprefix(f'{conv_id}__')}"
    return f"{conv_id}:{kernel}"


def extract_repl_call(payload: dict[str, Any]) -> tuple[str, dict[str, Any], bool, str] | None:
    return extract_scoped_call(
        payload,
        server_names=(SERVER_NAME,),
        scoped_tools=SCOPED_TOOLS,
        label=_LABEL,
    )


def call_key(tool: str, args: dict[str, Any]) -> str:
    import hashlib

    cwd = args.get("cwd") or None
    if tool == "run":
        given = args.get("timeout_seconds")
        timeout = float(given) if given is not None else None
        if timeout is not None and not math.isfinite(timeout):
            raise ValueError("The timeout must be finite.")
        fields: Any = (tool, args["code"], timeout, cwd)
    elif tool == "kernel_state":
        fields = (tool, args["action"], cwd)
    else:
        raise ValueError("Unknown Python REPL tool.")
    return hashlib.sha256(
        json.dumps(fields, separators=(",", ":"), sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def lookup_workspace(data_dir: Path, conv_id: str) -> str | None:
    """Return the saved workspace directory for a conversation, if recorded."""
    return _lookup_workspace(data_dir, conv_id, label=_LABEL)


def _route_token(cwd: object) -> str | None:
    return _route_token_shared(cwd, route_prefix=ROUTE_PREFIX, label="Python REPL")


def _matches_call(row: sqlite3.Row | None, tool: str, args: dict[str, Any]) -> bool:
    if row is None:
        return False
    if call_key(tool, {**args, "cwd": row["requested_cwd"]}) != row["signature"]:
        return False
    named = args.get("kernel")
    return named is None or scope_kernel(named, row["conversation"]) == row["kernel"]


class ExecutionContext(tuple[Any, ...]):
    """Resolved execution context that unpacks as (kernel, cwd) while carrying session env."""

    kernel: str
    cwd: Path | None
    extra_env: dict[str, str]

    def __new__(
        cls,
        kernel: str,
        cwd: Path | None,
        extra_env: Mapping[str, str] | None = None,
    ) -> ExecutionContext:
        obj = super().__new__(cls, (kernel, cwd))
        obj.kernel = kernel
        obj.cwd = cwd
        obj.extra_env = dict(extra_env) if extra_env else {}
        return obj


def _anchor_work_dir(cwd: str | None, base_workspace: str | None) -> str | None:
    if not cwd:
        return base_workspace
    cwd_path = Path(cwd).expanduser()
    if cwd_path.is_absolute():
        return str(cwd_path)
    anchor_raw = Path(base_workspace).expanduser() if base_workspace else Path.home()
    anchor = anchor_raw if anchor_raw.is_absolute() else Path.home()
    return os.path.normpath(str(anchor / cwd_path))


def register_call(
    data_dir: Path,
    tool: str,
    args: dict[str, Any],
    conversation: str,
    call_id: str,
    *,
    workspace: str | None = None,
) -> dict[str, str]:
    """Return the PreToolUse overwrite; an unambiguous ordinary call needs none."""
    require_conversation_id(conversation)
    cwd, requested_kernel = args.get("cwd"), args.get("kernel")
    if cwd is not None and not isinstance(cwd, str):
        raise SessionRoutingError("The Python REPL working directory must be a path.")
    if cwd and cwd.startswith(ROUTE_PREFIX):
        raise SessionRoutingError("For a relative directory starting with agy-repl-call:, use its absolute path or prefix it with ./.")
    if "kernel" in args and (not isinstance(requested_kernel, str) or not requested_kernel.strip()):
        raise SessionRoutingError("Use the exact name of the Python kernel to recover.")
    kernel = scope_kernel(requested_kernel, conversation)
    record_workspace(data_dir, conversation, workspace)
    base_workspace = workspace or lookup_workspace(data_dir, conversation)
    work_dir = _anchor_work_dir(cwd, base_workspace)
    signature = call_key(tool, args)
    return insert_call_route(
        data_dir,
        label=_LABEL,
        signature=signature,
        conversation=conversation,
        call_id=call_id,
        requested_cwd=cwd,
        work_dir=work_dir,
        allow_plain=requested_kernel is None,
        route_prefix=ROUTE_PREFIX,
        carrier_key="cwd",
        kernel=kernel,
    )


def finish_call(data_dir: Path, tool: str, args: dict[str, Any], conversation: str, call_id: str) -> None:
    """Release exactly the registration the completed hook can identify."""
    finish_call_route(
        data_dir,
        label=_LABEL,
        token=_route_token(args.get("cwd")),
        conversation=conversation,
        call_id=call_id,
        signature_fn=lambda: call_key(tool, args),
        matches_fn=lambda row: _matches_call(row, tool, args),
        include_kernel_col=True,
    )


def discard_conversation_calls(data_dir: Path, conversation: str) -> None:
    _discard_conversation_calls(data_dir, conversation, label=_LABEL, include_kernel_col=True)


def require_standalone_directory(data_dir: Path) -> None:
    _require_standalone_directory(
        data_dir,
        env_names=_ENV_NAMES,
        managed_names=(PLUGIN_NAME, "agy-python-repl"),
        label="Python REPL",
        reload_message=RELOAD_MESSAGE,
        check_routing_guidance=True,
    )


def resolve_execution_context(data_dir: Path, tool: str, args: dict[str, Any], *, managed: bool) -> ExecutionContext:
    cwd, named = args.get("cwd"), args.get("kernel")
    try:
        if not managed:
            require_standalone_directory(data_dir)
            if named is not None and (not isinstance(named, str) or not named.strip()):
                raise SessionRoutingError("Use the exact name of the Python kernel to recover.")
            return ExecutionContext(named or "default", Path(cwd).expanduser() if cwd else None)
        row = claim_call_route(
            data_dir,
            label="Python REPL",
            reload_message=RELOAD_MESSAGE,
            token=_route_token(cwd),
            signature_fn=lambda: call_key(tool, args),
            matches_fn=lambda r: _matches_call(r, tool, args),
            include_kernel_col=True,
        )
        work_dir = Path(row["work_dir"]).expanduser() if row["work_dir"] else Path.home()
        conv_id = row["conversation"]
        extra_env = {"ANTIGRAVITY_CONVERSATION_ID": conv_id} if isinstance(conv_id, str) and conv_id else {}
        return ExecutionContext(row["kernel"], work_dir, extra_env=extra_env)
    except OSError as exc:
        raise SessionRoutingError("The Python REPL could not access the conversation route before execution.") from exc