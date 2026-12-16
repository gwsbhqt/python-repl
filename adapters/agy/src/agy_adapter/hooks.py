"""Shared hook CLI and workspace-check helpers for AGY plugins."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from typing import Any, Callable


def might_be_scoped_call(
    payload: dict[str, Any],
    *,
    direct_names: frozenset[str],
    servers: tuple[str, ...],
    scoped_tools: tuple[str, ...],
) -> bool:
    call = payload.get("toolCall")
    if not isinstance(call, dict):
        return False
    name = call.get("name")
    if name in direct_names:
        return True
    if name == "call_mcp_tool":
        args = call.get("args")
        return isinstance(args, dict) and args.get("ServerName") in servers and args.get("ToolName") in scoped_tools
    return False


def format_pre_tool_use_result(args: dict[str, Any], updates: dict[str, str], deferred: bool) -> dict[str, Any]:
    if updates:
        return {"decision": "allow", "overwrite": {"Arguments": {**args, **updates}} if deferred else updates}
    return {"decision": "allow"}


def run_inject_session_cli(
    handle_fn: Callable[[dict[str, Any], str], dict[str, Any]],
    *,
    fallback_error_reason: str,
) -> None:
    event = next(iter(sys.argv[1:]), "")
    if event not in ("", "--post-tool-use", "--sweep-conversation"):
        print("{}")
        return
    try:
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            raise ValueError("Missing tool invocation")
        result = handle_fn(payload, event)
    except Exception as exc:
        if type(exc).__name__ == "SessionRoutingError":
            result = {} if event else {"decision": "deny", "reason": str(exc)}
        elif isinstance(exc, (OSError, ValueError, TypeError, OverflowError, KeyError)):
            result = {} if event else {"decision": "deny", "reason": fallback_error_reason}
        else:
            raise
    print(json.dumps(result))


def read_session_start_payload() -> tuple[dict[str, Any], str, bool] | None:
    try:
        payload = json.load(sys.stdin)
    except ValueError:
        payload = None
    conv_id = payload.get("conversationId") if isinstance(payload, dict) else None
    if not isinstance(conv_id, str) or not conv_id:
        print("{}")
        return None
    starting = "--pre-invocation" not in sys.argv[1:]
    return payload, conv_id, starting


def fast_workspace(payload: dict[str, Any]) -> str | None:
    paths = payload.get("workspacePaths")
    if isinstance(paths, list) and paths and isinstance(paths[0], str) and paths[0]:
        return paths[0]
    cwd = payload.get("cwd")
    return cwd if isinstance(cwd, str) and cwd else None


def workspace_recorded(data: Path, conversation: str, work_dir: str | None) -> bool:
    if not work_dir:
        return True
    try:
        ws_file = data / "session-routing" / "workspaces" / f"{hashlib.sha256(conversation.encode('utf-8')).hexdigest()}.json"
        if not ws_file.is_file():
            return False
        existing = json.loads(ws_file.read_text(encoding="utf-8"))
        return isinstance(existing, dict) and (existing.get("conversation_id"), existing.get("cwd")) == (conversation, work_dir)
    except (OSError, ValueError):
        return False


def emit_inject_steps(messages: list[str]) -> None:
    inject_steps = [{"systemMessage": {"systemMessage": msg}} for msg in messages if msg]
    print(json.dumps({"injectSteps": inject_steps} if inject_steps else {}))
