#!/usr/bin/env python3
"""Optional Claude Code PreToolUse hook to steer inline Python to the MCP REPL."""

from __future__ import annotations

import json
import re
import sys

_PY_INLINE = re.compile(r"^\s*(?:python3?(?:\.\d+)?\s+-c\b|python3?(?:\.\d+)?\s+-m\s+py_compile\b)")


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except ValueError:
        return 0
    cmd = (payload.get("tool_input") or {}).get("command", "")
    if isinstance(cmd, str) and "# host-shell" not in cmd and _PY_INLINE.search(cmd):
        print(json.dumps({
            "decision": "block",
            "reason": "Use the `py` MCP tool (`run`) for persistent Python execution instead of inline python -c (add # host-shell to bypass).",
        }))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
