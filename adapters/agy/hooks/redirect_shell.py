#!/usr/bin/env python3
"""Redirect non-daemon run_command calls to mcp_repl_py_run."""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any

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

from python_repl.guards.shell import (  # noqa: E402
    check_all_command_guards,
    has_lexical_env_assignment as _has_lexical_env_assignment,
    has_unquoted_comment_marker as _has_unquoted_comment_marker,
    split_shell_segments as _split_shell_segments,
    unwrap_segment as _unwrap_segment,
)
from python_repl.protocol.health import check_server_health  # noqa: E402
from agy_adapter.session_routing import data_dir_from_env  # noqa: E402
from python_repl.guards.skills import (  # noqa: E402
    detect_pyskill_cli_invocation,
    discover_pyskill_commands,
)

SERVER_NAME = "repl_py"
RUN_CODE_TOOL = f"mcp_{SERVER_NAME}_run"
_REPL_TOOL_NAMES = frozenset({"mcp_repl_py_run", "mcp_agy-python-repl_py_run", "py_run"})
_REPL_SERVER_NAMES = frozenset({"repl_py", "agy-python-repl"})
_REPL_UNKNOWN_TOOL_RE = re.compile(
    r'unknown tool:\s*"(?:mcp_repl_py_run|mcp_agy-python-repl_py_run|py_run)"|'
    r"server name (?:repl_py|agy-python-repl) failed to load",
    re.IGNORECASE,
)
_REPL_UNAVAILABLE_RE = re.compile(
    r'unknown tool:\s*"(?:mcp_repl_py_run|mcp_agy-python-repl_py_run|py_run)"|'
    r"server name (?:repl_py|agy-python-repl) failed to load|"
    r"Failed to validate request:\s*\d+\s+validation errors? for ClientRequest|"
    r"MCP tool call to server [^\n]+ (?:timed out|failed)|McpError:|"
    r"MCP worker failed to start|Worker exited during handshake|connection closed|transport closed|"
    r"Kernel failed to start|Reload the Python REPL MCP server|could not access the conversation route|"
    r"Error invalid tool call",
    re.IGNORECASE,
)


def _is_repl_tool_call(tc: Any) -> bool:
    if not isinstance(tc, dict):
        return False
    name = tc.get("name")
    if name in _REPL_TOOL_NAMES:
        return True
    if name != "call_mcp_tool":
        return False
    args = tc.get("args") or tc.get("arguments") or {}
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            return False
    if not isinstance(args, dict):
        return False
    server = args.get("ServerName") or args.get("serverName") or ""
    if isinstance(server, str):
        server = server.strip().strip('"')
    return server in _REPL_SERVER_NAMES

_ENV_OPT_OUT = "AGY_PYTHON_REPL_ALLOW_RUN_COMMAND"


def _has_host_env_allow(command_line: str) -> bool:
    return _has_lexical_env_assignment(
        command_line,
        lambda key, value: (key == "AGY_HOST_SHELL" and value == "1") or (key == "AGY_ACCOUNT" and bool(value)),
    )

_PYTHON_CMD_RE = re.compile(r"^python3?(?:\.\d+)?$")
_INLINE_PY_HEREDOC_RE = re.compile(r"(?:^|[;&|\s])(?:[^\s;&|]*/)?python3?(?:\.\d+)?\s+(?:-u\s+)?-\s*<<")

_INTERACTIVE_COMMANDS = frozenset({
    "btop",
    "doas",
    "emacs",
    "htop",
    "less",
    "more",
    "nano",
    "nvim",
    "passwd",
    "screen",
    "su",
    "sudo",
    "tmux",
    "top",
    "vi",
    "vim",
})

_INSPECT_COMMANDS = frozenset({
    "ack",
    "ag",
    "awk",
    "cat",
    "cut",
    "diff",
    "du",
    "egrep",
    "fd",
    "fgrep",
    "file",
    "find",
    "grep",
    "head",
    "jq",
    "la",
    "ll",
    "ls",
    "nl",
    "readlink",
    "realpath",
    "rg",
    "sed",
    "sort",
    "stat",
    "tail",
    "tree",
    "uniq",
    "wc",
    "yq",
})

_TRIVIAL_HOST_SHELL_COMMANDS = frozenset({
    "basename",
    "date",
    "defaults",
    "dirname",
    "echo",
    "env",
    "false",
    "id",
    "lsof",
    "mkdir",
    "pgrep",
    "PlistBuddy",
    "printenv",
    "printf",
    "ps",
    "pwd",
    "sw_vers",
    "true",
    "type",
    "uname",
    "which",
    "whoami",
})

_READONLY_GIT_SUBCOMMANDS = frozenset({
    "branch",
    "describe",
    "diff",
    "log",
    "ls-files",
    "rev-parse",
    "show",
    "status",
})

_GIT_VALUE_FLAGS = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--exec-path"})
_GIT_BOOL_FLAGS = frozenset({"-p", "--paginate", "--no-pager", "-P", "--bare", "--no-optional-locks", "--literal-pathspecs", "--glob-pathspecs", "--noglob-pathspecs", "--icase-pathspecs"})

_REASONS = {
    "python": (
        f"Blocked by repl: run Python directly in {RUN_CODE_TOOL} "
        "instead of spawning Python via run_command (variables persist across turns with no shell quoting overhead)."
    ),
    "inspect": (
        f"Blocked by repl: use {RUN_CODE_TOOL} with prebound glob, grep, read, "
        "repl.outline, repl.read_many, or repl.profile (batch with asyncio.gather) instead of shell search/inspection "
        "via run_command. Print only compact selected results. Use native read_file for single-file reads."
    ),
    "shell": (
        f"Blocked by repl: run this inside {RUN_CODE_TOOL} via r = await bash(...) "
        "(pass timeout_seconds=150 on run for long tests/builds, or use # host-shell if >150s; avoid -v unless debugging one test). "
        "Print 'ok' when r.ok, or r.summary() / r.errors() on failure—never dump passing logs into context. "
        "Use IsDaemon=True for background servers."
    ),
}


def _is_test_runner_python(cmd: str, args: list[str]) -> bool:
    for idx, arg in enumerate(args):
        if arg == "-m" and idx + 1 < len(args) and args[idx + 1] in ("pytest", "unittest", "nose", "nose2"):
            return True
        if arg.startswith("-m") and arg[2:] in ("pytest", "unittest"):
            return True
    return False


def _is_uv_python(cmd: str, args: list[str]) -> tuple[bool, list[str]]:
    if cmd != "uv":
        return False, []
    # Find 'run' subcommand and inspect the target command inside `uv run ...`.
    i = 0
    while i < len(args):
        if args[i] == "run":
            rest = args[i + 1 :]
            j = 0
            while j < len(rest):
                tok = rest[j]
                if tok in ("--python", "-p", "--directory", "--with", "--with-editable", "--from"):
                    j += 2
                    continue
                if tok.startswith("-"):
                    j += 1
                    continue
                target = Path(tok).name
                if _PYTHON_CMD_RE.match(target):
                    return True, rest[j + 1 :]
                return False, []
            return False, []
        i += 1
    return False, []


def _has_output_redirect(tokens: list[str]) -> bool:
    return any(tok in (">", ">>") or (tok.startswith(">") and not tok.startswith(">&")) for tok in tokens)


def _git_subcommand(args: list[str]) -> str | None:
    i = 0
    while i < len(args):
        tok = args[i]
        if tok in _GIT_VALUE_FLAGS:
            i += 2
            continue
        if tok.startswith(("--git-dir=", "--work-tree=", "--namespace=", "--super-prefix=", "--exec-path=")):
            i += 1
            continue
        if tok in _GIT_BOOL_FLAGS or tok.startswith("-"):
            i += 1
            continue
        return tok
    return None


def _is_trivial_host_shell_command(command_line: str) -> bool:
    segments = _split_shell_segments(command_line)
    parsed = [_unwrap_segment(seg) for seg in segments]
    meaningful = [
        (Path(cmd).name, args, seg)
        for (cmd, args), seg in zip(parsed, segments)
        if cmd and Path(cmd).name != "cd"
    ]
    if not meaningful:
        return False
    for cmd_name, args, seg in meaningful:
        if _has_output_redirect(seg):
            return False
        if cmd_name in _INSPECT_COMMANDS or cmd_name in _TRIVIAL_HOST_SHELL_COMMANDS:
            continue
        if cmd_name == "git" and _git_subcommand(args) in _READONLY_GIT_SUBCOMMANDS:
            continue
        return False
    return True


def _meaningful_segments(command_line: str) -> list[tuple[str, list[str], list[str]]]:
    segments = _split_shell_segments(command_line)
    parsed = [_unwrap_segment(seg) for seg in segments]
    return [(cmd, args, seg) for (cmd, args), seg in zip(parsed, segments) if cmd and cmd != "cd"]


def _is_non_test_python_segment(cmd: str, args: list[str]) -> bool:
    if _PYTHON_CMD_RE.match(cmd) and not _is_test_runner_python(cmd, args):
        return True
    is_uv_py, py_args = _is_uv_python(cmd, args)
    return is_uv_py and not _is_test_runner_python("python", py_args)


def _classify_command(command_line: str) -> str:
    """Return 'allow', 'python', 'inspect', or 'shell'."""
    segments = _split_shell_segments(command_line)
    parsed = [_unwrap_segment(seg, strip_privilege=False) for seg in segments]
    parsed = [(cmd, args, seg) for (cmd, args), seg in zip(parsed, segments) if cmd]

    if any(cmd in _INTERACTIVE_COMMANDS for cmd, _args, _seg in parsed):
        return "allow"

    meaningful = [(cmd, args, seg) for cmd, args, seg in parsed if cmd != "cd"]
    if not meaningful:
        return "shell"

    for cmd, args, _seg in meaningful:
        if _is_non_test_python_segment(cmd, args):
            return "python"

    if all(cmd in _INSPECT_COMMANDS and not _has_output_redirect(seg) for cmd, _args, seg in meaningful):
        return "inspect"

    return "shell"


def _scan_transcript_tail_for_repl(lines: list[str]) -> tuple[bool, bool]:
    """Scan parsed transcript tail lines; return (saw_repl_signal, unavailable)."""
    repl_indices: set[int] = set()
    generic_idx = 0
    saw_signal = False
    unavailable = False
    for line in lines:
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        stype = obj.get("type")
        if stype == "PLANNER_RESPONSE":
            calls = obj.get("tool_calls") or []
            repl_indices = {i for i, tc in enumerate(calls) if _is_repl_tool_call(tc)}
            generic_idx = 0
        elif stype == "GENERIC":
            status = obj.get("status") or ""
            combined = f"{obj.get('error') or ''}\n{obj.get('content') or ''}"
            if _REPL_UNKNOWN_TOOL_RE.search(combined):
                saw_signal = True
                unavailable = True
            elif generic_idx in repl_indices:
                if _REPL_UNAVAILABLE_RE.search(combined):
                    saw_signal = True
                    unavailable = True
                elif status == "DONE":
                    saw_signal = True
                    unavailable = False
            generic_idx += 1
    return saw_signal, unavailable


def _repl_unavailable_in_transcript(transcript_path: Any) -> bool:
    """Return True if the latest REPL attempt in this transcript failed as unavailable."""
    if not isinstance(transcript_path, str) or not transcript_path.strip():
        return False
    path = Path(transcript_path).expanduser()
    try:
        size = path.stat().st_size
    except OSError:
        return False
    for window in (65536, 262144, 1048576):
        offset = max(0, size - window)
        try:
            with path.open("rb") as fh:
                fh.seek(offset)
                chunk = fh.read()
        except OSError:
            return False
        lines = chunk.decode("utf-8", errors="replace").splitlines()
        if offset > 0 and lines:
            lines = lines[1:]
        saw_signal, unavailable = _scan_transcript_tail_for_repl(lines)
        if saw_signal or offset == 0:
            return unavailable
    return False


def _repl_is_unavailable(payload: dict, health: dict) -> bool:
    return (health["pid_alive"] and health["status"] == "error") or _repl_unavailable_in_transcript(
        payload.get("transcriptPath")
    )


def _workspace_from_payload(payload: dict) -> str | None:
    paths = payload.get("workspacePaths")
    if isinstance(paths, list) and paths and isinstance(paths[0], str) and paths[0]:
        return paths[0]
    cwd = payload.get("cwd")
    return cwd if isinstance(cwd, str) and cwd else None


def handle(payload: dict) -> dict:
    """Decide whether to allow run_command or redirect to agy-python-repl."""
    if os.environ.get(_ENV_OPT_OUT) == "1":
        return {"decision": "allow"}

    call = payload.get("toolCall")
    if not isinstance(call, dict) or call.get("name") != "run_command":
        return {"decision": "allow"}

    args = call.get("args")
    if not isinstance(args, dict):
        return {"decision": "allow"}
    command_line = args.get("CommandLine")
    if not isinstance(command_line, str) or not command_line.strip():
        return {"decision": "allow"}
    guard_reason = check_all_command_guards(command_line, cwd=_workspace_from_payload(payload) or Path.home(), env=os.environ)
    if guard_reason:
        return {"decision": "deny", "reason": guard_reason}

    if args.get("IsDaemon") is True:
        return {"decision": "allow"}
    if _has_host_env_allow(command_line):
        return {"decision": "allow"}
    pyskill_hit = detect_pyskill_cli_invocation(
        command_line,
        discover_pyskill_commands(_workspace_from_payload(payload)),
    )
    if pyskill_hit is not None:
        if _repl_is_unavailable(payload, check_server_health(data_dir_from_env())):
            return {"decision": "allow"}
        cli_name, import_name = pyskill_hit
        return {
            "decision": "deny",
            "reason": (
                f"Blocked by repl: '{cli_name}' is available as Python skill skills.{import_name} in {RUN_CODE_TOOL}. "
                f"Call skills.{import_name} directly (use await skills.describe({cli_name!r}) for SKILL.md docs, "
                f"or await skills.reload({cli_name!r}) after editing source). "
                "Set AGY_HOST_SHELL=1 only when testing the CLI binary itself or running a >150s host-shell task."
            ),
        }
    if _has_unquoted_comment_marker(command_line, "host-shell"):
        health = check_server_health(data_dir_from_env())
        if _repl_is_unavailable(payload, health):
            return {"decision": "allow"}
        if _INLINE_PY_HEREDOC_RE.search(command_line):
            return {
                "decision": "deny",
                "reason": (
                    f"Blocked by repl: do not use # host-shell to run inline Python heredocs (python3 - <<). "
                    f"Run Python directly in {RUN_CODE_TOOL}. If you reloaded the repl plugin via "
                    f"'agy plugin disable repl && agy plugin enable repl', open a fresh conversation to connect, "
                    f"or set AGY_HOST_SHELL=1 if {RUN_CODE_TOOL} is broken in this session."
                ),
            }
        if _classify_command(command_line) == "python":
            meaningful = _meaningful_segments(command_line)
            if all(_is_non_test_python_segment(cmd, args) for cmd, args, _seg in meaningful):
                return {
                    "decision": "deny",
                    "reason": (
                        f"Blocked by repl: do not use # host-shell to bypass {RUN_CODE_TOOL} for Python "
                        f"(python3 -c, -m py_compile, or scripts). Run Python directly in {RUN_CODE_TOOL}, "
                        "or set AGY_HOST_SHELL=1 only if host-shell execution is strictly required."
                    ),
                }
        if _classify_command(command_line) == "inspect" or _is_trivial_host_shell_command(command_line):
            if health["healthy"] is True:
                return {
                    "decision": "deny",
                    "reason": (
                        f"Blocked by repl: Python REPL server is healthy (pid {health['pid']}); "
                        "do not use # host-shell for inspection or short read-only shell commands. "
                        f"Switch back to {RUN_CODE_TOOL} (use glob/grep/read or r = await bash(...)). "
                        "Reserve # host-shell for >150s builds/tests only, "
                        f"or set AGY_HOST_SHELL=1 only if {RUN_CODE_TOOL} fails in this turn."
                    ),
                }
            return {
                "decision": "deny",
                "reason": (
                    "Blocked by repl: do not use # host-shell for inspection or short read-only shell commands. "
                    f"Run this in {RUN_CODE_TOOL} (use glob/grep/read or r = await bash(...)). "
                    "Reserve # host-shell for >150s builds/tests only, "
                    f"or set AGY_HOST_SHELL=1 only if {RUN_CODE_TOOL} fails in this turn."
                ),
            }
        return {"decision": "allow"}

    category = _classify_command(command_line)
    if category == "allow":
        return {"decision": "allow"}
    health = check_server_health(data_dir_from_env())
    if _repl_is_unavailable(payload, health):
        return {"decision": "allow"}
    return {"decision": "deny", "reason": _REASONS[category]}


def main() -> int:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
    except (OSError, ValueError):
        print(json.dumps({"decision": "allow"}))
        return 0
    if not isinstance(payload, dict):
        payload = {}
    print(json.dumps(handle(payload)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
