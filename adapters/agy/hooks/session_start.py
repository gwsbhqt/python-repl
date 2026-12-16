#!/usr/bin/env python3
"""Tell each conversation how to find its Python REPL and resume its data."""

from __future__ import annotations

import hashlib
import os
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
    emit_inject_steps,
    fast_workspace,
    read_session_start_payload,
    workspace_recorded,
)

SERVER_NAME = "repl_py"

START_GUIDANCE = (
    f"Python REPL ready: mcp_{SERVER_NAME}_run / mcp_{SERVER_NAME}_kernel_state "
    f"(call_mcp_tool(ServerName={SERVER_NAME}, ToolName='run'|'kernel_state')); repl.help()."
)


def _default_data_dir() -> Path:
    return Path.home() / ".gemini" / "antigravity" / "plugin_data" / "repl"


def _data_dir() -> Path:
    env_dir = os.environ.get("PLUGIN_DATA") or os.environ.get("AGY_PYTHON_REPL_DATA")
    if env_dir:
        return Path(env_dir).expanduser()
    return _default_data_dir()


def _skills_guidance(work_dir: str | None) -> str:
    try:
        from python_repl.guards.skills import discover_pyskill_commands

        commands = discover_pyskill_commands(work_dir)
    except Exception:
        return ""
    if not commands:
        return ""
    names = ", ".join(sorted(set(commands.values())))
    return f"Python skills (use skills.<name>, see SKILL.md): {names}."


def _guidance_key(conversation: str, _skills_msg: str = "") -> str:
    return hashlib.sha256((conversation + "\0" + START_GUIDANCE).encode()).hexdigest()


def _claim_guidance(data: Path, conversation: str, _skills_msg: str = "") -> bool:
    # Key only on START_GUIDANCE so skill-catalog edits never re-inject mid-session and bust KV cache.
    key = _guidance_key(conversation)
    directory = data / "routing-guidance"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        (directory / key).touch(mode=0o600, exist_ok=False)
    except FileExistsError:
        return False
    return True


def _snapshot_hint(data: Path, conversation: str) -> str:
    from python_repl.workbench.builtin_tools import BUILTIN_TOOL_NAMES
    from python_repl.snapshot_paths import kernel_identity, snapshot_paths
    from python_repl_core.snapshot_store import open_snapshot, read_manifest

    try:
        _, storage = kernel_identity(data, conversation)
        with open_snapshot(*snapshot_paths(data, storage), wait=False) as pair:
            if pair is None:
                return ""
            manifest = read_manifest(pair)
    except BlockingIOError:
        # Keep the hook within its deadline. The first cell waits for the snapshot.
        return ""
    except (OSError, ValueError):
        return "The saved Python REPL snapshot could not be read. The first cell will report its restore status."

    msg = "Saved Python REPL snapshot ready. The first run cell will restore it."
    saved_names = manifest.get("savedNames")
    if isinstance(saved_names, list) and saved_names:
        preview_names = ", ".join(str(n) for n in saved_names[:12])
        more = f" (+{len(saved_names) - 12} more)" if len(saved_names) > 12 else ""
        msg += f" Saved variables include {preview_names}{more}."
        if len(saved_names) >= 40:
            msg += " Use repl.prune(keep=[...]) to drop unneeded scratch variables."
        shadowed = sorted(name for name in saved_names if isinstance(name, str) and name in BUILTIN_TOOL_NAMES)
        if shadowed:
            msg += (
                f" Saved names match built-in helpers ({', '.join(shadowed)}). The first restore receipt will"
                " report which user values took precedence. Keep an alias for any value you need before using"
                f" await repl.restore_binding({shadowed[0]!r})."
            )
    return msg


def _pre_invocation_noop(data: Path, conversation: str, work_dir: str | None, skills_msg: str = "") -> bool:
    try:
        if not (data / "routing-guidance" / _guidance_key(conversation, skills_msg)).is_file():
            return False
        return workspace_recorded(data, conversation, work_dir)
    except OSError:
        return False


def main() -> None:
    parsed = read_session_start_payload()
    if parsed is None:
        return
    payload, conv_id, starting = parsed
    data = _data_dir()
    fast_ws = fast_workspace(payload)
    if not starting and _pre_invocation_noop(data, conv_id, fast_ws):
        print("{}")
        return

    src_dir = str(_PLUGIN_ROOT / "src")
    if src_dir not in sys.path:
        sys.path.insert(0, src_dir)
    skills_msg = _skills_guidance(fast_ws)

    from agy_adapter.session_routing import record_workspace, resolve_workspace

    try:
        record_workspace(data, conv_id, resolve_workspace(payload))
    except OSError:
        pass
    try:
        first = _claim_guidance(data, conv_id, skills_msg)
    except OSError:
        # Without a receipt only SessionStart is known to run once.
        first = starting
    hint = _snapshot_hint(data, conv_id) if starting or first else ""
    parts = [part for part in (START_GUIDANCE if first else "", skills_msg if first else "", hint) if part]
    emit_inject_steps(["\n".join(parts)] if parts else [])


if __name__ == "__main__":
    main()
