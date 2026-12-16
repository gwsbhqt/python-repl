#!/usr/bin/env python3
"""Route desktop Python calls before the host asks for approval or dispatches them."""

from __future__ import annotations

import sys
from pathlib import Path

sys.dont_write_bytecode = True

_PLUGIN_ROOT = Path(__file__).resolve().parents[1]
_REPO_ROOT = _PLUGIN_ROOT.parent.parent
for _p in (
    _PLUGIN_ROOT / "src",
    _PLUGIN_ROOT / "_bundled",
    _REPO_ROOT / "packages" / "runtime" / "src",
    _REPO_ROOT / "packages" / "core" / "src",
):
    if _p.is_dir() and str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from agy_adapter.hooks import (  # noqa: E402
    format_pre_tool_use_result,
    might_be_scoped_call,
    run_inject_session_cli,
)

_SERVERS = ("repl_py",)
_SCOPED_TOOLS = ("run", "kernel_state")
_DIRECT_NAMES = frozenset(f"mcp_{s}_{t}" for s in _SERVERS for t in _SCOPED_TOOLS)


def handle(payload: dict, event: str) -> dict:
    if event == "--sweep-conversation" and payload.get("fullyIdle") is not True:
        return {}
    if event != "--sweep-conversation" and not might_be_scoped_call(
        payload, direct_names=_DIRECT_NAMES, servers=_SERVERS, scoped_tools=_SCOPED_TOOLS,
    ):
        return {"decision": "allow"} if not event else {}

    from agy_adapter.session_routing import (
        data_dir_from_env,
        discard_conversation_calls,
        extract_repl_call,
        finish_call,
        register_call,
        require_conversation_id,
        resolve_workspace,
    )

    if event == "--sweep-conversation":
        discard_conversation_calls(data_dir_from_env(), require_conversation_id(payload.get("conversationId")))
        return {}
    extracted = extract_repl_call(payload)
    if extracted is None:
        return {"decision": "allow"} if not event else {}
    tool, args, deferred, call_id = extracted
    conversation = require_conversation_id(payload.get("conversationId"))
    if event == "--post-tool-use":
        finish_call(data_dir_from_env(), tool, args, conversation, call_id)
        return {}
    updates = register_call(data_dir_from_env(), tool, args, conversation, call_id, workspace=resolve_workspace(payload))
    return format_pre_tool_use_result(args, updates, deferred)


def main() -> None:
    run_inject_session_cli(
        handle,
        fallback_error_reason="Check the Python REPL arguments and plugin data directory, then retry.",
    )


if __name__ == "__main__":
    main()
