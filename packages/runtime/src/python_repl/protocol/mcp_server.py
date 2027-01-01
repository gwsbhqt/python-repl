"""FastMCP server for Python REPL."""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any, Literal

from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, TextContent
from pydantic import Field
from pydantic.json_schema import SkipJsonSchema

from python_repl_core.prelude import NAMES as _PRELOAD_NAMES
from python_repl.display import render_kernel_state, render_run_code
from python_repl.manager import KernelManager
from python_repl.manager_models import _STARTUP_SOURCE_MTIME
from python_repl.protocol.health import write_server_health

ToolReply = Annotated[CallToolResult, dict[str, Any]]
_PREBOUND_LIST = ", ".join((*_PRELOAD_NAMES, "asyncio", "ToolCallError"))

APP_URI = "ui://python-repl/panel.html"
DEFAULT_PANE_META: dict[str, Any] = {"ui": {"resourceUri": APP_URI}}
APP_ONLY_META: dict[str, Any] = {"ui": {"visibility": ["app"]}}
_MAX_CELL_TIMEOUT_SECONDS = 150.0


def default_resolve_context(
    _data_dir: Path,
    _tool: str,
    args: dict[str, Any],
    *,
    managed: bool = False,
) -> tuple[str, Path | None]:
    """Resolve standalone execution kernel and working directory."""
    del managed
    cwd, named = args.get("cwd"), args.get("kernel")
    if named is not None and (not isinstance(named, str) or not named.strip()):
        raise ValueError("kernel must be a non-empty string when provided.")
    return (named.strip() if isinstance(named, str) else "default"), (Path(cwd).expanduser() if cwd else None)


def _fastmcp_log_level() -> Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]:
    level = (os.environ.get("PYTHON_REPL_LOG_LEVEL") or os.environ.get("AGY_REPL_LOG_LEVEL") or "WARNING").strip().upper()
    if level in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
        return level  # type: ignore[return-value]
    return "WARNING"


def _reply(receipt: dict[str, Any], text: str) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=text)], structuredContent=receipt)


def _unpack_execution_context(resolved: Any) -> tuple[str, Path | None, Mapping[str, str] | None]:
    extra_env = getattr(resolved, "extra_env", None)
    if extra_env is not None:
        kernel, work_dir = resolved
        return kernel, work_dir, extra_env or None
    if isinstance(resolved, tuple) and len(resolved) == 3:
        kernel, work_dir, env_map = resolved
        return kernel, work_dir, env_map or None
    kernel, work_dir = resolved
    return kernel, work_dir, None


class ReplMcpServer:
    """Configurable FastMCP server wrapper for standalone and host-adapted deployments."""

    def __init__(
        self,
        *,
        name: str = "python-repl",
        manager: KernelManager | None = None,
        pane_meta: dict[str, Any] | None = None,
        app_uri: str = APP_URI,
        resolve_context: Callable[..., Any] | None = None,
        on_startup: Callable[[Path], None] | None = None,
        on_panel_access: Callable[[Path], None] | None = None,
        managed: bool = False,
    ) -> None:
        self.manager = manager or KernelManager(default_cwd=Path.home() if managed else None)
        self.managed = managed
        self.resolve_context = resolve_context or default_resolve_context
        self.on_startup = on_startup
        self.on_panel_access = on_panel_access
        self.app_uri = app_uri
        self.pane_meta = pane_meta or {"ui": {"resourceUri": app_uri}}

        @asynccontextmanager
        async def _lifespan(_app: FastMCP):
            if self.managed and self.on_startup is not None:
                self.on_startup(self.manager.data_dir)
            self.manager.start_maintenance()
            try:
                yield
            finally:
                await self.manager.shutdown_all()

        self.mcp = FastMCP(name, lifespan=_lifespan, log_level=_fastmcp_log_level())
        self._register_tools()

    def _panel_manager(self) -> KernelManager:
        if not self.managed and self.on_panel_access is not None:
            self.on_panel_access(self.manager.data_dir)
        return self.manager

    def _register_tools(self) -> None:
        @self.mcp.tool(
            name="run",
            title="Run Python Code",
            description=(
                "Execute a persistent Python cell (default for Python, multi-file search/read via prebound "
                "glob/grep(.matches[{path,lineNumber,line}])/read(.lines[{number,text}],.text)/repl.*, "
                "data analysis, and non-daemon bash tests/builds). State persists across turns; pass `timeout_seconds` above 60s for long runs."
            ),
        )
        async def run_code(
            code: Annotated[str, Field(description=(
                "Python source to run in the persistent kernel (top-level await is supported). "
                f"Prebound: {_PREBOUND_LIST}. Do not re-import prebound names or modules imported in earlier cells. "
                "Keep parsed datasets and helper functions in persistent kernel variables across turns—never re-read unchanged files, "
                "write temp .py scripts to run via bash, or rewrite whole files from multiline strings (use edit(...)). "
                "Assign working data silently and keep stdout concise (never print() whole files/diffs); stdout and a non-None trailing expression display."
            ))],
            timeout_seconds: Annotated[
                float | SkipJsonSchema[None],
                Field(description=("An explicit limit covers kernel startup and the cell, in seconds. "
                                   "If omitted, the cell gets 60 seconds after startup."), json_schema_extra={"default": 60.0}),
            ] = None,
            cwd: Annotated[str | None, Field(description="Optional working directory path; defaults to the workspace.")] = None,
            kernel: SkipJsonSchema[str | None] = None,
        ) -> ToolReply:
            effective_kernel, work_dir, extra_env = _unpack_execution_context(
                self.resolve_context(
                    self.manager.data_dir,
                    "run",
                    {"code": code, "timeout_seconds": timeout_seconds, "cwd": cwd, "kernel": kernel},
                    managed=self.managed,
                )
            )
            clamped_from = timeout_seconds if timeout_seconds is not None and timeout_seconds > _MAX_CELL_TIMEOUT_SECONDS else None
            effective_timeout = _MAX_CELL_TIMEOUT_SECONDS if clamped_from is not None else timeout_seconds
            run_kwargs: dict[str, Any] = {
                "kernel": effective_kernel,
                "timeout_seconds": effective_timeout,
                "cwd": work_dir,
            }
            if extra_env:
                run_kwargs["extra_env"] = extra_env
            receipt = await self.manager.run_code(code, **run_kwargs)
            if clamped_from is not None:
                receipt["timeout_clamped_from"] = clamped_from
            return _reply(receipt, render_run_code(receipt))

        self.run_code = run_code

        @self.mcp.tool(
            title="Manage Kernel State",
            description=(
                "Inspect this session's Python kernel or take a snapshot. Use history for recent cell timings and status. "
                "Restart saves variables "
                "and checks that they restore in a fresh process. Reset clears the kernel and deletes its snapshot."
            ),
        )
        async def kernel_state(
            action: Annotated[
                Literal["list", "vars", "history", "snapshot", "restore", "restart", "reset"],
                Field(description="Kernel management operation to run on this session's Python kernel."),
            ],
            cwd: Annotated[str | None, Field(description="Optional working directory path; defaults to the workspace.")] = None,
            kernel: SkipJsonSchema[str | None] = None,
        ) -> ToolReply:
            effective_kernel, work_dir, extra_env = _unpack_execution_context(
                self.resolve_context(
                    self.manager.data_dir,
                    "kernel_state",
                    {"action": action, "cwd": cwd, "kernel": kernel},
                    managed=self.managed,
                )
            )
            state_kwargs: dict[str, Any] = {"kernel": effective_kernel, "cwd": work_dir}
            if extra_env:
                state_kwargs["extra_env"] = extra_env
            receipt = await self.manager.kernel_state(action, **state_kwargs)
            return _reply(receipt, render_kernel_state(action, receipt))

        self.kernel_state = kernel_state

        @self.mcp.tool(
            name="open_kernel_panel",
            title="Python REPL",
            description="Open the Python REPL panel.",
            meta=self.pane_meta,
        )
        async def open_kernel_panel() -> ToolReply:
            return _reply(self._panel_manager().get_overview(), "Python REPL")

        @self.mcp.tool(name="app_kernel_overview", meta=APP_ONLY_META)
        async def app_kernel_overview(kernel: str | None = None) -> dict[str, Any]:
            return self._panel_manager().get_overview(kernel=kernel)

        @self.mcp.tool(name="app_kernel_action", meta=APP_ONLY_META)
        async def app_kernel_action(
            action: Literal["vars", "snapshot", "restore", "restart", "reset"],
            kernel: str = "default",
        ) -> dict[str, Any]:
            return await self._panel_manager().kernel_state(action, kernel=kernel)

        @self.mcp.resource(
            self.app_uri,
            name="Python REPL Panel",
            mime_type="text/html;profile=mcp-app",
            meta={"ui": {"prefersBorder": False}},
        )
        def panel_html() -> str:
            html_path = Path(__file__).resolve().parents[1] / "ui" / "panel.html"
            return html_path.read_text(encoding="utf-8")

    def run_stdio(self) -> None:
        started_at = time.time()
        write_server_health(
            self.manager.data_dir,
            status="ready",
            started_at=started_at,
            source_mtime=_STARTUP_SOURCE_MTIME,
        )
        self.mcp.run(transport="stdio")


_default_server = ReplMcpServer()
mcp = _default_server.mcp


def main() -> None:
    _default_server.run_stdio()


if __name__ == "__main__":
    main()
