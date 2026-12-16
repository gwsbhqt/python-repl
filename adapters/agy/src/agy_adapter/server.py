"""Antigravity MCP server entrypoint wiring conversation session routing and aux_pane UI."""

from __future__ import annotations

import argparse
from pathlib import Path

from python_repl.manager_models import _STARTUP_SOURCE_MTIME
from python_repl.protocol.health import write_server_health
from python_repl.protocol.mcp_server import APP_URI, ReplMcpServer

from .session_routing import (
    mark_conversation_service,
    require_standalone_directory,
    resolve_execution_context,
)

AGY_PANE_META = {
    "ui": {"resourceUri": APP_URI},
    "com.google.antigravity/ui": {
        "entrypoints": [
            {"type": "aux_pane", "title": "Python REPL"},
        ]
    },
}


def build_agy_server(*, managed: bool = False) -> ReplMcpServer:
    return ReplMcpServer(
        name="agy-python-repl",
        pane_meta=AGY_PANE_META,
        resolve_context=resolve_execution_context,
        on_startup=mark_conversation_service,
        on_panel_access=require_standalone_directory,
        managed=managed,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--conversation", action="store_true", help="Receive calls from the desktop conversation hook.")
    managed = parser.parse_args().conversation
    srv = build_agy_server(managed=managed)
    import time

    write_server_health(
        srv.manager.data_dir,
        status="ready",
        started_at=time.time(),
        source_mtime=_STARTUP_SOURCE_MTIME,
    )
    srv.mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
