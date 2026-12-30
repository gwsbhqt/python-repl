"""Async stdio JSONL client for the vendored Prime REPL kernel (protocol 3)."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import stat
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

PROTOCOL_VERSION = 3
DEFAULT_MAX_FRAME_BYTES = 64 * 1024 * 1024


@dataclass(slots=True)
class CellResult:
    cell_id: str
    status: str  # "ok" | "error"
    stdout: str = ""
    stderr: str = ""
    result: str | None = None
    displays: list[dict[str, Any]] = field(default_factory=list)
    error: dict[str, Any] | None = None
    timed_out: bool = False


class KernelProtocolError(RuntimeError):
    """Raised when the kernel process exits unexpectedly or breaks protocol."""


class KernelTimeoutInterruptError(KernelProtocolError):
    """Raised when a timed-out cell ignores interrupt and requires kernel shutdown."""


class KernelClient:
    """Manages one Prime `rlm.repl` subprocess over newline-delimited JSON."""

    def __init__(
        self,
        *,
        python_exe: str,
        vendor_dir: Path,
        compat_dir: Path,
        cwd: Path | None = None,
        extra_pythonpath: list[Path] | None = None,
        extra_env: Mapping[str, str] | None = None,
        pass_fds: tuple[int, ...] = (),
        startup_timeout_s: float = 30.0,
        max_frame_bytes: int = DEFAULT_MAX_FRAME_BYTES,
    ) -> None:
        self.python_exe = python_exe
        self.vendor_dir = vendor_dir
        self.compat_dir = compat_dir
        self.cwd = cwd or Path.cwd()
        self.extra_pythonpath = extra_pythonpath or []
        self.extra_env: dict[str, str] = dict(extra_env) if extra_env else {}
        self.pass_fds = pass_fds
        self.startup_timeout_s = startup_timeout_s
        self.max_frame_bytes = max_frame_bytes

        self._proc: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._cell_events: dict[str, list[dict[str, Any]]] = {}
        self._ready_future: asyncio.Future[dict[str, Any]] | None = None
        self._write_lock = asyncio.Lock()
        self._exec_lock = asyncio.Lock()
        self._shutdown_lock = asyncio.Lock()
        self._started = False
        self._active_user_exec_id: str | None = None
        self._background_tasks: set[asyncio.Task[None]] = set()
        self.python_version: str = ""
        self.alive = False
        self.on_display: Callable[[dict[str, Any]], None] | None = None

    async def start(self, *, extra_env: Mapping[str, str] | None = None) -> None:
        if extra_env:
            self.extra_env.update(extra_env)
        if self.alive:
            return
        self._started = True
        pp_parts = [str(self.vendor_dir), str(self.compat_dir), *(str(p) for p in self.extra_pythonpath)]
        existing_pp = os.environ.get("PYTHONPATH")
        if existing_pp:
            pp_parts.append(existing_pp)

        env = os.environ.copy()
        if self.extra_env:
            env.update(self.extra_env)
        env["PYTHONPATH"] = os.pathsep.join(pp_parts)
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHON_REPL_OWNS_GROUP"] = "1"

        self._proc = await asyncio.create_subprocess_exec(
            self.python_exe,
            "-u",
            "-m",
            "rlm.repl",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(self.cwd),
            env=env,
            start_new_session=True,
            pass_fds=self.pass_fds,
            limit=self.max_frame_bytes,
        )
        self._ready_future = asyncio.get_running_loop().create_future()
        self._reader_task = asyncio.create_task(self._read_loop())

        try:
            ready = await asyncio.wait_for(self._ready_future, timeout=self.startup_timeout_s)
        except Exception as exc:
            stderr_tail = await self._drain_startup_stderr()
            await self.shutdown()
            detail = f"{exc} ({stderr_tail})" if stderr_tail else str(exc)
            raise KernelProtocolError(f"Kernel failed to start: {detail}") from exc

        if ready.get("protocol") != PROTOCOL_VERSION:
            await self.shutdown()
            raise KernelProtocolError(f"Unsupported kernel protocol: {ready.get('protocol')}")
        self.python_version = str(ready.get("python", ""))
        self.alive = True

    async def _drain_startup_stderr(self) -> str:
        """Capture trailing stderr from a crashed kernel before shutdown closes pipes."""
        proc = self._proc
        if proc is None or proc.stderr is None:
            return ""
        if proc.returncode is None:
            try:
                await asyncio.wait_for(proc.wait(), timeout=0.2)
            except asyncio.TimeoutError:
                return ""
        try:
            raw = await asyncio.wait_for(proc.stderr.read(1024), timeout=0.2)
        except (asyncio.TimeoutError, OSError):
            return ""
        lines = [line.strip() for line in raw.decode("utf-8", errors="replace").splitlines() if line.strip()]
        return " | ".join(lines[-3:])[:400]

    async def _read_loop(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        try:
            while True:
                line_bytes = await self._proc.stdout.readline()
                if not line_bytes:
                    break
                line = line_bytes.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    frame = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(frame, dict):
                    continue
                self._dispatch_frame(frame)
        except Exception as exc:
            self._fail_all(KernelProtocolError(f"Kernel reader error: {exc}"))
        finally:
            self.alive = False
            self._fail_all(KernelProtocolError("Kernel process exited"))

    def _dispatch_frame(self, frame: dict[str, Any]) -> None:
        event = frame.get("event")
        if event == "ready":
            if self._ready_future and not self._ready_future.done():
                self._ready_future.set_result(frame)
            return

        req_id = frame.get("id")
        if not isinstance(req_id, str):
            if req_id is None:
                if event == "display" and self.on_display is not None and isinstance(data := frame.get("data"), dict):
                    try:
                        self.on_display(data)
                    except (Exception, asyncio.CancelledError) as exc:
                        asyncio.get_running_loop().call_exception_handler(
                            {"message": "Kernel display observer failed", "exception": exc}
                        )
                active_id = self._active_user_exec_id
                if active_id is not None and event in {"stdout", "stderr", "display"}:
                    bucket = self._cell_events.get(active_id)
                    if bucket is not None:
                        bucket.append(frame)
            return

        if event == "display" and self.on_display is not None and isinstance(data := frame.get("data"), dict):
            # This kernel can emit after its originating cell was cancelled or finished.
            try:
                self.on_display(data)
            except (Exception, asyncio.CancelledError) as exc:
                asyncio.get_running_loop().call_exception_handler({"message": "Kernel display observer failed", "exception": exc})

        if event == "host_request":
            # This host does not bridge host tool calls; reply with a clear error.
            task = asyncio.create_task(self._send_host_reply_error(req_id))
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)
            return

        if event in {"stdout", "stderr", "result", "display", "error"}:
            bucket = self._cell_events.get(req_id)
            if bucket is not None:
                bucket.append(frame)
            return

        if event == "done":
            fut = self._pending.pop(req_id, None)
            if fut and not fut.done():
                fut.set_result(frame)

    def _fail_all(self, exc: BaseException) -> None:
        if self._ready_future and not self._ready_future.done():
            self._ready_future.set_exception(exc)
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(exc)
        self._pending.clear()

    async def _send(self, payload: dict[str, Any], *, done: asyncio.Future[dict[str, Any]] | None = None) -> None:
        if not self._proc or not self._proc.stdin:
            raise KernelProtocolError("Kernel stdin is closed")
        raw = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        async with self._write_lock:
            self._proc.stdin.write(raw)
            if done is not None:
                self._pending[payload["id"]] = done
            await self._proc.stdin.drain()

    async def _send_host_reply_error(self, req_id: str) -> None:
        try:
            await self._send(
                {
                    "type": "host_reply",
                    "id": req_id,
                    "data": {"status": "error", "error": "host_request is not supported in this host"},
                }
            )
        except (OSError, KernelProtocolError):
            pass

    async def _request(self, req_type: str, timeout_s: float = 30.0, **fields: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        async with self._exec_lock:
            if not self.alive:
                raise KernelProtocolError("Kernel is not running")
            req_id = uuid.uuid4().hex
            loop = asyncio.get_running_loop()
            fut: asyncio.Future[dict[str, Any]] = loop.create_future()
            self._cell_events[req_id] = []
            try:
                await self._send({"type": req_type, "id": req_id, **fields}, done=fut)
                done_frame = await asyncio.wait_for(fut, timeout=timeout_s)
                events = self._cell_events.pop(req_id, [])
                return done_frame, events
            except BaseException:
                self._pending.pop(req_id, None)
                self._cell_events.pop(req_id, None)
                raise

    async def execute(self, code: str, *, timeout_s: float = 60.0, runtime_bootstrap: bool = False) -> CellResult:
        # AnyIO may cancel a request at every await. Give its lock and interrupt
        # acknowledgement to a task that receives the caller's cancellation once.
        process = self._proc if self.alive else None
        cell = asyncio.create_task(self._execute(code, timeout_s, process, runtime_bootstrap=runtime_bootstrap))
        try:
            return await asyncio.shield(cell)
        except asyncio.CancelledError:
            cell.add_done_callback(lambda task: None if task.cancelled() else task.exception())
            cell.cancel()
            raise

    async def _execute(
        self,
        code: str,
        timeout_s: float,
        queued_process: asyncio.subprocess.Process | None,
        *,
        runtime_bootstrap: bool = False,
    ) -> CellResult:
        async with self._exec_lock:
            if queued_process is not None and (queued_process is not self._proc or not self.alive):
                raise KernelProtocolError("Kernel stopped before the queued cell could run")
            if not self.alive:
                if self._started:
                    raise KernelProtocolError("Kernel is not running")
                await self.start()
            req_id = uuid.uuid4().hex
            loop = asyncio.get_running_loop()
            fut: asyncio.Future[dict[str, Any]] = loop.create_future()
            self._cell_events[req_id] = []
            timed_out = False
            try:
                if not runtime_bootstrap:
                    self._active_user_exec_id = req_id
                payload: dict[str, Any] = {"type": "execute", "id": req_id, "code": code}
                if runtime_bootstrap:
                    payload["runtime_bootstrap"] = True
                await self._send(payload, done=fut)
                try:
                    done_frame = await asyncio.wait_for(asyncio.shield(fut), timeout=timeout_s)
                except asyncio.TimeoutError:
                    timed_out = True
                    await self.interrupt(req_id)
                    try:
                        done_frame = await asyncio.wait_for(asyncio.shield(fut), timeout=5.0)
                    except asyncio.TimeoutError:
                        fut.cancel()
                        await self.shutdown()
                        raise KernelTimeoutInterruptError(f"Cell timed out after {timeout_s}s and failed to interrupt")
            except asyncio.CancelledError:
                if req_id in self._pending:
                    try:
                        async with asyncio.timeout(5.0):
                            await self._send({"type": "interrupt", "id": req_id})
                            await fut
                    except (OSError, KernelProtocolError, TimeoutError):
                        fut.cancel()
                        await self.shutdown()
                raise
            finally:
                if self._active_user_exec_id == req_id:
                    self._active_user_exec_id = None
                self._pending.pop(req_id, None)
                events = self._cell_events.pop(req_id, [])

            stdout_parts: list[str] = []
            stderr_parts: list[str] = []
            result_text: str | None = None
            displays: list[dict[str, Any]] = []
            error_info: dict[str, Any] | None = None

            for ev in events:
                kind = ev.get("event")
                if kind == "stdout":
                    stdout_parts.append(str(ev.get("text", "")))
                elif kind == "stderr":
                    stderr_parts.append(str(ev.get("text", "")))
                elif kind == "result":
                    result_text = str(ev.get("text", ""))
                elif kind == "display":
                    displays.append(dict(ev.get("data", {})))
                elif kind == "error":
                    error_info = {
                        "ename": ev.get("ename", "Error"),
                        "evalue": ev.get("evalue", ""),
                        "traceback": ev.get("traceback", []),
                    }

            return CellResult(
                cell_id=req_id,
                status=str(done_frame.get("status") or "unknown"),
                stdout="".join(stdout_parts),
                stderr="".join(stderr_parts),
                result=result_text,
                displays=displays,
                error=error_info,
                timed_out=timed_out,
            )

    async def interrupt(self, cell_id: str | None = None) -> None:
        if self._proc and self._proc.returncode is None:
            payload: dict[str, Any] = {"type": "interrupt"}
            if cell_id is not None:
                payload["id"] = cell_id
            try:
                await self._send(payload)
            except Exception:
                pass
            try:
                os.killpg(self._proc.pid, signal.SIGINT)
            except OSError:
                pass

    async def list_names(self) -> dict[str, Any]:
        done, _ = await self._request("list_names", timeout_s=10.0)
        return done

    async def snapshot(self, path: Path, manifest_path: Path) -> dict[str, Any]:
        path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        done, _ = await self._request("snapshot", timeout_s=30.0, path=str(path), manifest_path=str(manifest_path))
        return done

    async def restore(self, path: Path) -> dict[str, Any]:
        done, _ = await self._request("restore", timeout_s=30.0, path=str(path))
        return done

    async def restore_if_present(self, path: Path, manifest_path: Path | None = None) -> dict[str, Any] | None:
        """Restore an existing snapshot. The manifest describes what was saved.

        The kernel reply identifies the names actually restored and any failures.
        """
        try:
            if not stat.S_ISDIR(path.parent.stat().st_mode):
                return None
        except (FileNotFoundError, NotADirectoryError):
            return None
        done = await self.restore(path)
        if done.get("reason") == "snapshot not found":
            return None
        manifest = done.get("snapshot_manifest", {})
        # Bare Prime clients have ordinary files and no manifest in their protocol reply.
        if ("snapshot_manifest" not in done and done.get("status") == "ok" and not done.get("reason")
                and manifest_path is not None and not path.is_symlink()):
            try:
                loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    manifest = loaded
            except (OSError, ValueError):
                pass
        failed = done.get("failed", [])
        reason = done.get("reason")
        if done.get("status") != "ok" or reason:
            status = "error"
        elif failed:
            status = "partial"
        else:
            status = "ok"
        return {
            "restored": status == "ok",
            "status": status,
            "snapshot_path": str(path),
            "saved_names": manifest.get("savedNames", []),
            "restored_names": done.get("restored", []),
            "failed": failed,
            **({"copy_scope_warning": done["copy_scope_warning"]} if done.get("copy_scope_warning") else {}),
            "skipped": manifest.get("skipped", []),
            "timestamp": manifest.get("timestamp"),
            **({"reason": reason} if reason else {}),
        }

    async def shutdown(self) -> None:
        # A caller replacing a stopped kernel must also wait for an ongoing shutdown.
        async with self._shutdown_lock:
            await self._shutdown()

    async def _shutdown(self) -> None:
        self.alive = False
        proc = self._proc
        self._proc = None
        if proc and proc.returncode is None:
            try:
                if proc.stdin:
                    async with asyncio.timeout(1.0), self._write_lock:
                        proc.stdin.write((json.dumps({"type": "shutdown", "id": uuid.uuid4().hex}) + "\n").encode("utf-8"))
                        await proc.stdin.drain()
                await asyncio.wait_for(proc.wait(), timeout=3.0)
            except Exception:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except OSError:
                    pass
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except Exception:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except OSError:
                        pass
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=2.0)
                    except asyncio.TimeoutError as exc:
                        self._proc = proc
                        raise KernelProtocolError("Kernel did not exit after SIGKILL") from exc
        if self._reader_task and not self._reader_task.done():
            self._reader_task.cancel()
        self._fail_all(KernelProtocolError("Kernel shut down"))
