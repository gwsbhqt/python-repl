"""Thin stdlib-only stdio MCP proxy with transparent worker hot-reload."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import importlib.util
import json
import os
import signal
import sys
import time
from contextlib import suppress
from pathlib import Path
from typing import Any

BUFFER_LIMIT = 64 * 1024 * 1024
_HANDSHAKE_ID = "__agy_proxy_init__"
_STDERR_TAIL_BYTES = 4096
_HEALTH_FILENAME = "server-health.json"
_PROXY_PID_FILENAME = "proxy.pid"
_PROXY_STATE_ENV = "AGY_REPL_PROXY_STATE"
_RECOVERABLE_ERROR_MARKERS = (
    "Kernel failed to start",
    "Kernel bootstrap",
    "Kernel exited while",
    "Preparing Python skill dependencies",
    "Importing Python skills",
    "repl server code changed on disk",
    "No module named",
    "FileNotFoundError",
    "Unsupported kernel protocol",
)


def _project_root() -> Path | None:
    env_root = (os.environ.get("PYTHON_REPL_PROJECT_ROOT", "") or os.environ.get("AGY_REPL_PROJECT_ROOT", "")).strip()
    if env_root:
        return Path(env_root).expanduser()
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "packages").is_dir() or (parent / "_bundled").is_dir():
            return parent
    return here.parents[2]


def _adapter_root() -> Path | None:
    env_root = (os.environ.get("PYTHON_REPL_ADAPTER_ROOT", "") or os.environ.get("AGY_REPL_PROJECT_ROOT", "")).strip()
    return Path(env_root).expanduser() if env_root else None


def _unique_roots(project_root: Path | None, adapter_root: Path | None = None) -> list[Path]:
    roots: list[Path] = []
    seen: set[str] = set()
    for root in (project_root, adapter_root):
        if root is None:
            continue
        try:
            key = str(root.resolve())
        except OSError:
            key = str(root)
        if key not in seen:
            seen.add(key)
            roots.append(root)
    return roots


def _build_worker_pythonpath(project_root: Path | None, adapter_root: Path | None, existing: str | None = None) -> str:
    candidates: list[Path] = []
    if adapter_root is not None:
        candidates.extend([adapter_root / "src", adapter_root / "_bundled"])
    if project_root is not None:
        candidates.extend([
            project_root / "packages" / "runtime" / "src",
            project_root / "packages" / "core" / "src",
            project_root / "src",
            project_root / "_bundled",
        ])
    for entry in (existing or "").split(os.pathsep):
        if entry.strip():
            candidates.append(Path(entry).expanduser())
    seen: set[Path] = set()
    resolved: list[Path] = []
    for cand in candidates:
        try:
            real = cand.resolve()
        except OSError:
            continue
        if real.is_dir() and real not in seen:
            seen.add(real)
            resolved.append(real)
    return os.pathsep.join(str(p) for p in resolved)


def _default_env_files(project_root: Path | None, adapter_root: Path | None = None) -> list[Path]:
    files: list[Path] = []
    seen: set[str] = set()
    for root in _unique_roots(project_root, adapter_root):
        for rel in (
            Path("pyproject.toml"),
            Path("uv.lock"),
            Path("mcp_config.json"),
            Path("scripts") / "start_mcp.sh",
        ):
            path = root / rel
            key = str(path)
            if key not in seen:
                seen.add(key)
                files.append(path)
    return files


def compute_env_fingerprint(env_files: list[Path], venv_python: Path | None) -> str:
    """Compute a deterministic fingerprint over dependency/config files and the venv python."""
    hasher = hashlib.sha256()
    targets: list[tuple[str, Path]] = [(str(p), p) for p in sorted(env_files, key=str)]
    if venv_python is not None:
        targets.append(("__venv_python__", venv_python))
    for label, path in targets:
        try:
            exists = path.exists()
            real = os.path.realpath(path) if exists else ""
            st = path.stat() if exists else None
            mtime_ns = st.st_mtime_ns if st is not None else 0
            size = st.st_size if st is not None else 0
        except OSError:
            exists = False
            real = ""
            mtime_ns = 0
            size = 0
        hasher.update(f"{label}:{int(exists)}:{real}:{mtime_ns}:{size}\n".encode("utf-8"))
    return hasher.hexdigest()


def _proxy_self_file() -> Path:
    explicit = (os.environ.get("PYTHON_REPL_PROXY_SELF_FILE", "") or os.environ.get("AGY_REPL_PROXY_SELF_FILE", "")).strip()
    if explicit:
        return Path(explicit).expanduser()
    return Path(__file__).resolve()


def compute_proxy_self_fingerprint(project_root: Path | None, adapter_root: Path | None = None) -> str:
    """Compute a deterministic fingerprint over proxy.py (or override) and start_mcp.sh."""
    targets = [_proxy_self_file()]
    for root in _unique_roots(project_root, adapter_root):
        targets.append(root / "scripts" / "start_mcp.sh")
    return compute_env_fingerprint(targets, None)


def is_recoverable_infra_error(msg: dict[str, Any]) -> bool:
    """Return True if a JSON-RPC response represents an infrastructure/startup failure."""
    err = msg.get("error")
    if isinstance(err, dict):
        if err.get("code") in (-32700, -32600, -32601, -32602):
            return False
        return True
    result = msg.get("result")
    if not isinstance(result, dict) or result.get("isError") is not True:
        return False
    content = result.get("content")
    if not isinstance(content, list):
        return False
    parts = [item.get("text", "") for item in content if isinstance(item, dict) and isinstance(item.get("text"), str)]
    text = "\n".join(parts)
    return any(marker in text for marker in _RECOVERABLE_ERROR_MARKERS)


def _default_watch_dirs() -> list[Path]:
    env_dirs = (os.environ.get("PYTHON_REPL_PROXY_WATCH_DIRS", "") or os.environ.get("AGY_REPL_PROXY_WATCH_DIRS", "")).strip()
    if env_dirs:
        return [Path(p).expanduser() for p in env_dirs.split(os.pathsep) if p.strip()]

    candidates: list[Path] = [Path(__file__).resolve().parents[1]]
    with suppress(Exception):
        spec = importlib.util.find_spec("python_repl_core")
        if spec and spec.submodule_search_locations:
            candidates.extend(Path(p) for p in spec.submodule_search_locations)
    pkg_root = Path(__file__).resolve().parents[3]
    candidates.append(pkg_root / "_bundled" / "python_repl_core")
    candidates.append(pkg_root / "_bundled" / "vendor" / "prime")
    if len(Path(__file__).resolve().parents) > 4:
        candidates.append(Path(__file__).resolve().parents[4] / "core" / "vendor" / "prime")
    proj_root = _project_root()
    if proj_root is not None:
        candidates.append(proj_root / "vendor" / "prime")
        candidates.append(proj_root / "packages" / "core" / "vendor" / "prime")
    adapter_root = _adapter_root()
    if adapter_root is not None:
        candidates.append(adapter_root / "src")

    seen: set[Path] = set()
    resolved: list[Path] = []
    for cand in candidates:
        try:
            real = cand.resolve()
        except OSError:
            continue
        if real.is_dir() and real not in seen:
            seen.add(real)
            resolved.append(real)
    return resolved


def compute_source_fingerprint(watch_dirs: list[Path]) -> str:
    """Compute a deterministic fingerprint over Python source files in watch_dirs."""
    hasher = hashlib.sha256()
    for base in sorted(watch_dirs):
        if not base.is_dir():
            continue
        entries: list[tuple[str, int, int]] = []
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(d for d in dirnames if d != "__pycache__")
            for name in sorted(filenames):
                if not name.endswith(".py"):
                    continue
                full = Path(dirpath) / name
                try:
                    st = full.stat()
                except OSError:
                    continue
                rel = str(full.relative_to(base))
                entries.append((rel, st.st_mtime_ns, st.st_size))
        entries.sort()
        hasher.update(str(base).encode("utf-8"))
        for rel, mtime_ns, size in entries:
            hasher.update(f"{rel}:{mtime_ns}:{size}\n".encode("utf-8"))
    return hasher.hexdigest()


class StdioMcpProxy:
    """Forwards stdio MCP JSON-RPC to a hot-reloadable worker subprocess."""

    def __init__(
        self,
        *,
        worker_args: list[str] | None = None,
        watch_dirs: list[Path] | None = None,
        check_interval_s: float | None = None,
        shutdown_timeout_s: float = 10.0,
        handshake_timeout_s: float = 30.0,
        worker_module: str | None = None,
    ) -> None:
        self.worker_args = list(worker_args or [])
        self.worker_module = worker_module or (os.environ.get("PYTHON_REPL_WORKER_MODULE", "") or os.environ.get("AGY_REPL_WORKER_MODULE", "")).strip() or "python_repl.protocol.mcp_server"
        self._explicit_watch_dirs = watch_dirs is not None
        self.watch_dirs = list(watch_dirs) if watch_dirs is not None else _default_watch_dirs()
        self._project_root = _project_root()
        self._adapter_root = _adapter_root()
        self._env_files = _default_env_files(self._project_root, self._adapter_root)
        if check_interval_s is None:
            raw_interval = (os.environ.get("PYTHON_REPL_PROXY_CHECK_INTERVAL_S", "") or os.environ.get("AGY_REPL_PROXY_CHECK_INTERVAL_S", "")).strip()
            try:
                self.check_interval_s = max(0.0, float(raw_interval)) if raw_interval else 0.5
            except ValueError:
                self.check_interval_s = 0.5
        else:
            self.check_interval_s = max(0.0, check_interval_s)
        self.shutdown_timeout_s = shutdown_timeout_s
        self.handshake_timeout_s = handshake_timeout_s

        self._worker: asyncio.subprocess.Process | None = None
        self._worker_reader_task: asyncio.Task[None] | None = None
        self._worker_stderr_task: asyncio.Task[None] | None = None
        self._worker_stderr_tail = bytearray()
        self._worker_fingerprint: str = ""
        self._env_fingerprint: str = compute_env_fingerprint(self._env_files, self._venv_python_path())
        self._proxy_self_fingerprint: str = compute_proxy_self_fingerprint(self._project_root, self._adapter_root)
        self._last_check_ts: float = 0.0
        self._last_self_check_ts: float = 0.0
        self._reload_pending: bool = False
        self._env_sync_needed: bool = False
        self._exec_reloading: bool = False
        self._worker_env_overrides: dict[str, str] = {}

        self._init_params: dict[str, Any] | None = None
        self._client_init_id: Any = None
        self._initialized_seen: bool = False
        self._tools_list_changed_supported: bool = False
        self._exec_generation: int = 0
        self._pending_stdin_bytes: bytes = b""

        raw_state = os.environ.pop(_PROXY_STATE_ENV, "").strip()
        if raw_state:
            with suppress(Exception):
                state = json.loads(raw_state)
                if isinstance(state, dict):
                    if isinstance(state.get("init_params"), dict):
                        self._init_params = state["init_params"]
                    if "client_init_id" in state:
                        self._client_init_id = state["client_init_id"]
                    self._initialized_seen = bool(state.get("initialized_seen"))
                    self._tools_list_changed_supported = bool(state.get("tools_list_changed_supported"))
                    self._exec_generation = int(state.get("generation", 0))
                    pending_b64 = state.get("pending_b64")
                    if isinstance(pending_b64, str) and pending_b64:
                        self._pending_stdin_bytes = base64.b64decode(pending_b64.encode("ascii"))

        self._in_flight: dict[Any, bytes] = {}
        self._retried_ids: set[Any] = set()
        self._recovery_tasks: set[asyncio.Task[None]] = set()
        self._handshake_future: asyncio.Future[dict[str, Any]] | None = None
        self._lifecycle_lock = asyncio.Lock()
        self._stdout_lock = asyncio.Lock()
        self._stopping = False

    def _venv_python_path(self) -> Path | None:
        venv = (os.environ.get("PYTHON_REPL_VENV", "") or os.environ.get("AGY_REPL_VENV", "")).strip()
        if not venv:
            return None
        return Path(venv).expanduser() / "bin" / "python"

    def _worker_python(self) -> str:
        venv_py = self._venv_python_path()
        if venv_py is not None and venv_py.is_file() and os.access(venv_py, os.X_OK):
            return str(venv_py)
        return sys.executable

    def _data_dir(self) -> Path | None:
        raw = (
            (os.environ.get("PYTHON_REPL_DATA_DIR", "") or os.environ.get("AGY_REPL_DATA_DIR", "")).strip()
            or os.environ.get("PLUGIN_DATA", "").strip()
            or os.environ.get("AGY_PYTHON_REPL_DATA", "").strip()
        )
        return Path(raw).expanduser() if raw else None

    def _proxy_pid_path(self) -> Path | None:
        data_dir = self._data_dir()
        return data_dir / _PROXY_PID_FILENAME if data_dir is not None else None

    def _write_json_atomic(self, target: Path | None, payload: dict[str, Any]) -> None:
        if target is None:
            return
        tmp = target.parent / f".{target.name}.tmp.{os.getpid()}"
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(payload), encoding="utf-8")
            os.replace(tmp, target)
        except OSError:
            with suppress(OSError):
                tmp.unlink(missing_ok=True)

    def _write_proxy_pid(self) -> None:
        self._write_json_atomic(
            self._proxy_pid_path(),
            {
                "pid": os.getpid(),
                "started_at": time.time(),
                "generation": self._exec_generation,
            },
        )

    def _write_proxy_error_health(self, message: str) -> None:
        data_dir = self._data_dir()
        if data_dir is None:
            return
        now = time.time()
        self._write_json_atomic(
            data_dir / _HEALTH_FILENAME,
            {
                "pid": os.getpid(),
                "started_at": now,
                "updated_at": now,
                "source_mtime": None,
                "status": "error",
                "error": message[:300] if message else "MCP worker error",
            },
        )

    def _remove_proxy_pid(self) -> None:
        target = self._proxy_pid_path()
        if target is None:
            return
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and raw.get("pid") == os.getpid():
                target.unlink(missing_ok=True)
        except (OSError, ValueError):
            pass

    def _proxy_self_changed(self) -> bool:
        now = time.monotonic()
        if now - self._last_self_check_ts < self.check_interval_s:
            return False
        self._last_self_check_ts = now
        return compute_proxy_self_fingerprint(self._project_root, self._adapter_root) != self._proxy_self_fingerprint

    async def _maybe_self_exec_upgrade(
        self,
        pending_line: bytes,
        reader: asyncio.StreamReader,
        transport: asyncio.BaseTransport,
    ) -> None:
        proxy_file = _proxy_self_file()
        try:
            source = proxy_file.read_text(encoding="utf-8")
            compile(source, str(proxy_file), "exec")
        except (OSError, SyntaxError, ValueError) as exc:
            sys.stderr.write(f"python-repl proxy: skipping self-upgrade due to invalid proxy source: {exc}\n")
            sys.stderr.flush()
            return

        async with self._lifecycle_lock:
            if self._stopping or self._in_flight or self._recovery_tasks:
                return
            await self._stop_worker()
            await self._sync_env_if_needed()
            with suppress(Exception):
                transport.pause_reading()
            buffered = bytes(getattr(reader, "_buffer", b""))
            pending = pending_line + buffered
            state = {
                "init_params": self._init_params,
                "client_init_id": self._client_init_id,
                "initialized_seen": self._initialized_seen,
                "tools_list_changed_supported": self._tools_list_changed_supported,
                "generation": self._exec_generation + 1,
                "pending_b64": base64.b64encode(pending).decode("ascii"),
            }
            exec_env = os.environ.copy()
            exec_env.update(self._worker_env_overrides)
            exec_env[_PROXY_STATE_ENV] = json.dumps(state)
            py_exe = self._worker_python()
            for fd in (0, 1, 2):
                with suppress(OSError):
                    os.set_blocking(fd, True)
                    os.set_inheritable(fd, True)
            self._exec_reloading = True
            try:
                os.execve(py_exe, [py_exe, "-m", "python_repl.protocol.proxy", *self.worker_args], exec_env)
            except OSError as exc:
                self._exec_reloading = False
                with suppress(OSError):
                    os.set_blocking(0, False)
                with suppress(Exception):
                    transport.resume_reading()
                sys.stderr.write(f"python-repl proxy: self-upgrade execve failed: {exc}\n")
                sys.stderr.flush()

    def _stderr_suffix(self) -> str:
        if not self._worker_stderr_tail:
            return ""
        text = self._worker_stderr_tail.decode("utf-8", errors="replace").strip()
        if not text:
            return ""
        tail = text[-500:]
        return f" (worker stderr: {tail})"

    def _worker_health_errored(self) -> bool:
        proc = self._worker
        data_dir = self._data_dir()
        if proc is None or data_dir is None:
            return False
        health_path = data_dir / _HEALTH_FILENAME
        try:
            raw = json.loads(health_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        return isinstance(raw, dict) and raw.get("pid") == proc.pid and raw.get("status") == "error"

    async def _sync_env_if_needed(self, *, force: bool = False) -> None:
        uv_bin = (os.environ.get("PYTHON_REPL_UV", "") or os.environ.get("AGY_REPL_UV", "")).strip()
        raw_root = (os.environ.get("PYTHON_REPL_PROJECT_ROOT", "") or os.environ.get("AGY_REPL_PROJECT_ROOT", "")).strip()
        raw_venv = (os.environ.get("PYTHON_REPL_VENV", "") or os.environ.get("AGY_REPL_VENV", "")).strip()
        if not (uv_bin and raw_root and raw_venv):
            return
        venv_py = Path(raw_venv).expanduser() / "bin" / "python"
        missing_py = not (venv_py.is_file() and os.access(venv_py, os.X_OK))
        if not (force or self._env_sync_needed or missing_py):
            return
        root = Path(raw_root).expanduser().resolve()
        adapter_root = self._adapter_root.resolve() if self._adapter_root is not None else None
        py_ver = (os.environ.get("PYTHON_REPL_PYTHON_VERSION") or os.environ.get("AGY_REPL_PYTHON_VERSION") or "3.14").strip() or "3.14"
        env = os.environ.copy()
        env["UV_PROJECT_ENVIRONMENT"] = str(Path(raw_venv).expanduser())
        has_lock = (root / "uv.lock").is_file()
        is_monorepo = (root / "packages").is_dir() and not (root / "_bundled").is_dir()
        sync_cmd = [uv_bin, "sync", "--quiet", "--no-dev"]
        if has_lock:
            sync_cmd.append("--frozen")
        if is_monorepo:
            sync_cmd.append("--all-packages")
        sync_cmd.extend(["--inexact", "--no-install-project", "--project", str(root), "--python", py_ver])
        try:
            proc = await asyncio.create_subprocess_exec(
                *sync_cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
            _, err = await asyncio.wait_for(proc.communicate(), timeout=60.0)
            if proc.returncode != 0:
                msg = err.decode("utf-8", errors="replace").strip()[-300:]
                sys.stderr.write(f"python-repl proxy: uv sync failed (rc={proc.returncode}): {msg}\n")
                sys.stderr.flush()
        except Exception as exc:
            sys.stderr.write(f"python-repl proxy: uv sync error: {exc}\n")
            sys.stderr.flush()
        export_cmd = [uv_bin, "export", "--quiet", "--no-dev"]
        if has_lock:
            export_cmd.append("--frozen")
        export_cmd.extend(["--offline", "--project", str(root), "--no-emit-workspace", "--no-hashes", "--no-header", "--no-annotate"])
        try:
            exp = await asyncio.create_subprocess_exec(
                *export_cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
            out, _ = await asyncio.wait_for(exp.communicate(), timeout=30.0)
            if exp.returncode == 0:
                constraints = out.decode("utf-8", errors="replace")
                self._worker_env_overrides["PYTHON_REPL_CONSTRAINTS"] = constraints
                self._worker_env_overrides["AGY_PYTHON_REPL_CONSTRAINTS"] = constraints
        except Exception:
            pass
        worker_pythonpath = _build_worker_pythonpath(root, adapter_root, os.environ.get("PYTHONPATH"))
        if worker_pythonpath:
            self._worker_env_overrides["PYTHONPATH"] = worker_pythonpath
        self._project_root = root
        self._env_files = _default_env_files(root, adapter_root)
        self._env_fingerprint = compute_env_fingerprint(self._env_files, self._venv_python_path())
        self._env_sync_needed = False

    async def _write_client_line(self, data: bytes) -> None:
        if not data.endswith(b"\n"):
            data += b"\n"
        async with self._stdout_lock:
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()

    async def _write_worker_line(self, proc: asyncio.subprocess.Process, data: bytes) -> None:
        if proc.stdin is None or proc.stdin.is_closing():
            raise BrokenPipeError("worker stdin is closed")
        if not data.endswith(b"\n"):
            data += b"\n"
        proc.stdin.write(data)
        await proc.stdin.drain()

    async def _read_worker_stderr(self, proc: asyncio.subprocess.Process) -> None:
        if proc.stderr is None:
            return
        while True:
            chunk = await proc.stderr.read(4096)
            if not chunk:
                break
            self._worker_stderr_tail.extend(chunk)
            if len(self._worker_stderr_tail) > _STDERR_TAIL_BYTES:
                del self._worker_stderr_tail[:-_STDERR_TAIL_BYTES]
            with suppress(OSError):
                sys.stderr.buffer.write(chunk)
                sys.stderr.buffer.flush()

    async def _start_worker(self) -> asyncio.subprocess.Process:
        await self._sync_env_if_needed()
        env = os.environ.copy()
        env.update(self._worker_env_overrides)
        env["AGY_REPL_PROXY_PID"] = str(os.getpid())
        self._worker_stderr_tail.clear()
        proc = await asyncio.create_subprocess_exec(
            self._worker_python(),
            "-m",
            self.worker_module,
            *self.worker_args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            limit=BUFFER_LIMIT,
        )
        self._worker = proc
        self._worker_fingerprint = compute_source_fingerprint(self.watch_dirs)
        self._env_fingerprint = compute_env_fingerprint(self._env_files, self._venv_python_path())
        self._last_check_ts = time.monotonic()
        self._reload_pending = False
        self._worker_reader_task = asyncio.create_task(self._read_worker_stdout(proc))
        self._worker_stderr_task = asyncio.create_task(self._read_worker_stderr(proc))
        return proc

    async def _stop_worker(self) -> None:
        proc = self._worker
        reader_task = self._worker_reader_task
        stderr_task = self._worker_stderr_task
        self._worker = None
        self._worker_reader_task = None
        self._worker_stderr_task = None
        if proc is None:
            return
        if proc.stdin is not None and not proc.stdin.is_closing():
            with suppress(OSError):
                proc.stdin.close()
                await proc.stdin.wait_closed()
        if proc.returncode is None:
            try:
                await asyncio.wait_for(proc.wait(), timeout=self.shutdown_timeout_s)
            except asyncio.TimeoutError:
                with suppress(ProcessLookupError):
                    proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=3.0)
                except asyncio.TimeoutError:
                    with suppress(ProcessLookupError):
                        proc.kill()
                    await proc.wait()
        for task in (reader_task, stderr_task):
            if task is not None and not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

    async def _replay_handshake(self, proc: asyncio.subprocess.Process) -> None:
        if self._init_params is None:
            return
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._handshake_future = fut
        try:
            init_msg = json.dumps({
                "jsonrpc": "2.0",
                "id": _HANDSHAKE_ID,
                "method": "initialize",
                "params": self._init_params,
            }).encode("utf-8")
            await self._write_worker_line(proc, init_msg)
            resp = await asyncio.wait_for(fut, timeout=self.handshake_timeout_s)
            if "error" in resp:
                raise RuntimeError(f"Worker handshake failed: {resp['error']}")
            if self._initialized_seen:
                notif = json.dumps({
                    "jsonrpc": "2.0",
                    "method": "notifications/initialized",
                }).encode("utf-8")
                await self._write_worker_line(proc, notif)
        finally:
            if self._handshake_future is fut:
                self._handshake_future = None

    async def _restart_worker(self, *, emit_tools_changed: bool) -> asyncio.subprocess.Process:
        await self._stop_worker()
        proc = await self._start_worker()
        await self._replay_handshake(proc)
        if emit_tools_changed and self._initialized_seen and self._tools_list_changed_supported:
            notif = json.dumps({
                "jsonrpc": "2.0",
                "method": "notifications/tools/list_changed",
            }).encode("utf-8")
            await self._write_client_line(notif)
        return proc

    def _source_changed(self) -> bool:
        now = time.monotonic()
        if now - self._last_check_ts < self.check_interval_s:
            return self._reload_pending
        self._last_check_ts = now
        if not self._explicit_watch_dirs and any(not d.is_dir() for d in self.watch_dirs):
            self.watch_dirs = _default_watch_dirs()
            self._reload_pending = True
            self._env_sync_needed = True
        if compute_source_fingerprint(self.watch_dirs) != self._worker_fingerprint:
            self._reload_pending = True
        if compute_env_fingerprint(self._env_files, self._venv_python_path()) != self._env_fingerprint:
            self._reload_pending = True
            self._env_sync_needed = True
        return self._reload_pending

    async def _send_error_response(self, req_id: Any, message: str) -> None:
        err = json.dumps({
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32603, "message": message},
        }).encode("utf-8")
        await self._write_client_line(err)

    async def _fail_in_flight(self, message: str) -> None:
        pending = list(self._in_flight.keys())
        self._in_flight.clear()
        for req_id in pending:
            self._retried_ids.discard(req_id)
            await self._send_error_response(req_id, message)

    def _take_in_flight(self) -> tuple[list[tuple[Any, bytes]], list[Any]]:
        """Atomically drain in-flight requests into (retryable, non_retryable)."""
        pending = list(self._in_flight.items())
        self._in_flight.clear()
        retryable: list[tuple[Any, bytes]] = []
        non_retryable: list[Any] = []
        for req_id, raw_req in pending:
            if req_id != self._client_init_id and req_id not in self._retried_ids:
                self._retried_ids.add(req_id)
                retryable.append((req_id, raw_req))
            else:
                self._retried_ids.discard(req_id)
                non_retryable.append(req_id)
        return retryable, non_retryable

    def _spawn_recovery(
        self,
        items: list[tuple[Any, bytes]],
        *,
        fallback_responses: dict[Any, bytes] | None = None,
        fallback_error: str | None = None,
        origin_worker: asyncio.subprocess.Process | None = None,
    ) -> None:
        task = asyncio.create_task(
            self._heal_and_replay(
                items,
                fallback_responses=fallback_responses,
                fallback_error=fallback_error,
                origin_worker=origin_worker,
            )
        )
        self._recovery_tasks.add(task)
        task.add_done_callback(self._recovery_tasks.discard)

    async def _heal_and_replay(
        self,
        items: list[tuple[Any, bytes]],
        *,
        fallback_responses: dict[Any, bytes] | None = None,
        fallback_error: str | None = None,
        origin_worker: asyncio.subprocess.Process | None = None,
    ) -> None:
        async def _deliver_fallback(req_id: Any, reason: str) -> None:
            self._retried_ids.discard(req_id)
            if fallback_responses and req_id in fallback_responses:
                await self._write_client_line(fallback_responses[req_id])
            else:
                await self._send_error_response(req_id, f"{fallback_error or reason}{self._stderr_suffix()}")

        async with self._lifecycle_lock:
            if self._stopping:
                for req_id, _ in items:
                    await _deliver_fallback(req_id, "Proxy shutting down")
                await self._fail_in_flight("Proxy shutting down")
                return
            worker_already_replaced = (
                origin_worker is not None
                and self._worker is not None
                and self._worker is not origin_worker
                and self._worker.returncode is None
            )
            if worker_already_replaced:
                proc = self._worker
                assert proc is not None
                replay_items = list(items)
            else:
                # Atomically drain concurrent in-flight requests before detaching the old worker.
                extra_retryable, non_retryable = self._take_in_flight()
                replay_items = [*items, *extra_retryable]
                try:
                    await self._stop_worker()
                    for req_id in non_retryable:
                        await self._send_error_response(
                            req_id,
                            f"MCP worker restarted during recovery{self._stderr_suffix()}",
                        )
                    await self._sync_env_if_needed(force=True)
                    proc = await self._restart_worker(emit_tools_changed=False)
                except Exception as exc:
                    await self._stop_worker()
                    self._write_proxy_error_health(f"MCP worker recovery failed: {exc}{self._stderr_suffix()}")
                    for req_id, _ in replay_items:
                        await _deliver_fallback(req_id, f"MCP worker recovery failed: {exc}")
                    return
            for req_id, raw_req in replay_items:
                self._in_flight[req_id] = raw_req
                try:
                    await self._write_worker_line(proc, raw_req)
                except Exception as exc:
                    self._in_flight.pop(req_id, None)
                    await _deliver_fallback(req_id, f"MCP worker replay write failed: {exc}")

    async def _read_worker_stdout(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stdout is not None
        try:
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                if proc is not self._worker:
                    continue
                stripped = line.rstrip(b"\r\n")
                if not stripped:
                    continue
                try:
                    msg = json.loads(stripped)
                except ValueError:
                    await self._write_client_line(stripped)
                    continue
                if not isinstance(msg, dict):
                    await self._write_client_line(stripped)
                    continue

                if msg.get("id") == _HANDSHAKE_ID and "method" not in msg:
                    fut = self._handshake_future
                    if fut is not None and not fut.done():
                        fut.set_result(msg)
                    continue

                if "id" in msg and "method" not in msg:
                    msg_id = msg["id"]
                    if msg_id == self._client_init_id and isinstance(msg.get("result"), dict):
                        caps = msg["result"].get("capabilities")
                        tools_cap = caps.get("tools") if isinstance(caps, dict) else None
                        if isinstance(tools_cap, dict):
                            self._tools_list_changed_supported = bool(tools_cap.get("listChanged"))
                    raw_req = self._in_flight.get(msg_id)
                    if (
                        raw_req is not None
                        and msg_id != self._client_init_id
                        and msg_id not in self._retried_ids
                        and is_recoverable_infra_error(msg)
                    ):
                        self._in_flight.pop(msg_id, None)
                        self._retried_ids.add(msg_id)
                        self._spawn_recovery(
                            [(msg_id, raw_req)],
                            fallback_responses={msg_id: stripped},
                            origin_worker=proc,
                        )
                        continue
                    self._in_flight.pop(msg_id, None)
                    self._retried_ids.discard(msg_id)

                await self._write_client_line(stripped)
        finally:
            if proc is self._worker and not self._stopping:
                fut = self._handshake_future
                if fut is not None and not fut.done():
                    fut.set_exception(RuntimeError(f"Worker exited during handshake{self._stderr_suffix()}"))
                if self._in_flight:
                    retryable, non_retryable = self._take_in_flight()
                    for req_id in non_retryable:
                        await self._send_error_response(req_id, f"MCP worker exited unexpectedly{self._stderr_suffix()}")
                    if retryable:
                        self._spawn_recovery(
                            retryable,
                            fallback_error="MCP worker exited unexpectedly",
                            origin_worker=proc,
                        )

    async def _ensure_worker_and_send(self, req_id: Any, stripped: bytes, *, emit_tools_changed: bool) -> None:
        reclaimed: list[tuple[Any, bytes]] = []
        for attempt in range(2):
            try:
                proc = self._worker
                dead = proc is None or proc.returncode is not None
                changed = self._source_changed()
                errored = not self._in_flight and self._worker_health_errored()
                if dead or errored:
                    if self._in_flight:
                        extra_retryable, non_retryable = self._take_in_flight()
                        reclaimed.extend(extra_retryable)
                        await self._stop_worker()
                        for other_id in non_retryable:
                            await self._send_error_response(
                                other_id,
                                f"MCP worker exited unexpectedly{self._stderr_suffix()}",
                            )
                    if attempt > 0:
                        await self._sync_env_if_needed(force=True)
                    proc = await self._restart_worker(emit_tools_changed=False)
                elif changed and not self._in_flight:
                    proc = await self._restart_worker(emit_tools_changed=emit_tools_changed)
                assert proc is not None
                pending_to_send = [*reclaimed, (req_id, stripped)]
                reclaimed = []
                for idx, (send_id, send_raw) in enumerate(pending_to_send):
                    self._in_flight[send_id] = send_raw
                    try:
                        await self._write_worker_line(proc, send_raw)
                    except BrokenPipeError:
                        self._in_flight.pop(send_id, None)
                        extra_retryable, non_retryable = self._take_in_flight()
                        await self._stop_worker()
                        for other_id in non_retryable:
                            await self._send_error_response(
                                other_id,
                                f"MCP worker exited unexpectedly{self._stderr_suffix()}",
                            )
                        proc = await self._restart_worker(emit_tools_changed=False)
                        retry_batch = [*extra_retryable, *pending_to_send[idx:]]
                        for r_id, r_raw in retry_batch:
                            self._in_flight[r_id] = r_raw
                            await self._write_worker_line(proc, r_raw)
                        return
                return
            except Exception as exc:
                self._in_flight.pop(req_id, None)
                extra_retryable, non_retryable = self._take_in_flight()
                reclaimed.extend(extra_retryable)
                await self._stop_worker()
                for other_id in non_retryable:
                    await self._send_error_response(
                        other_id,
                        f"MCP worker failed to start: {exc}{self._stderr_suffix()}",
                    )
                if attempt == 0:
                    await self._sync_env_if_needed(force=True)
                    continue
                err_msg = f"MCP worker failed to start: {exc}{self._stderr_suffix()}"
                self._write_proxy_error_health(err_msg)
                for other_id, _ in reclaimed:
                    self._retried_ids.discard(other_id)
                    await self._send_error_response(other_id, err_msg)
                await self._send_error_response(req_id, err_msg)
                return

    async def _handle_client_line(self, raw_line: bytes) -> None:
        stripped = raw_line.rstrip(b"\r\n")
        if not stripped:
            return
        try:
            msg = json.loads(stripped)
        except ValueError:
            async with self._lifecycle_lock:
                if self._worker is not None and self._worker.returncode is None:
                    with suppress(BrokenPipeError):
                        await self._write_worker_line(self._worker, stripped)
            return

        if not isinstance(msg, dict):
            async with self._lifecycle_lock:
                if self._worker is not None and self._worker.returncode is None:
                    with suppress(BrokenPipeError):
                        await self._write_worker_line(self._worker, stripped)
            return

        method = msg.get("method")
        has_id = "id" in msg
        if method == "initialize" and has_id:
            self._init_params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
            self._client_init_id = msg["id"]
            async with self._lifecycle_lock:
                try:
                    proc = self._worker
                    if proc is None or proc.returncode is not None:
                        proc = await self._start_worker()
                    self._in_flight[msg["id"]] = stripped
                    await self._write_worker_line(proc, stripped)
                except Exception as exc:
                    self._in_flight.pop(msg["id"], None)
                    await self._stop_worker()
                    err_msg = f"MCP worker failed to start: {exc}{self._stderr_suffix()}"
                    self._write_proxy_error_health(err_msg)
                    await self._send_error_response(msg["id"], err_msg)
            return

        if method == "notifications/initialized":
            self._initialized_seen = True
            async with self._lifecycle_lock:
                if self._worker is not None and self._worker.returncode is None:
                    with suppress(BrokenPipeError):
                        await self._write_worker_line(self._worker, stripped)
            return

        if has_id and method is not None:
            async with self._lifecycle_lock:
                await self._ensure_worker_and_send(msg["id"], stripped, emit_tools_changed=True)
            return

        async with self._lifecycle_lock:
            if self._worker is not None and self._worker.returncode is None:
                with suppress(BrokenPipeError):
                    await self._write_worker_line(self._worker, stripped)

    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        reader = asyncio.StreamReader(limit=BUFFER_LIMIT)
        protocol = asyncio.StreamReaderProtocol(reader)
        transport, _ = await loop.connect_read_pipe(lambda: protocol, sys.stdin.buffer)

        def _request_stop() -> None:
            self._stopping = True
            transport.close()

        for sig in (signal.SIGTERM, signal.SIGINT):
            with suppress(NotImplementedError, ValueError):
                loop.add_signal_handler(sig, _request_stop)

        self._write_proxy_pid()
        try:
            if self._pending_stdin_bytes:
                pending_lines = self._pending_stdin_bytes.splitlines(keepends=True)
                self._pending_stdin_bytes = b""
                for pending_line in pending_lines:
                    if self._stopping:
                        break
                    await self._handle_client_line(pending_line)
            while not self._stopping:
                line = await reader.readline()
                if not line:
                    break
                if not self._in_flight and not self._recovery_tasks and self._proxy_self_changed():
                    await self._maybe_self_exec_upgrade(line, reader, transport)
                await self._handle_client_line(line)
        finally:
            self._stopping = True
            with suppress(Exception):
                transport.close()
            for task in list(self._recovery_tasks):
                task.cancel()
            for task in list(self._recovery_tasks):
                with suppress(asyncio.CancelledError):
                    await task
            async with self._lifecycle_lock:
                await self._stop_worker()
            if not self._exec_reloading:
                self._remove_proxy_pid()


def main() -> None:
    proxy = StdioMcpProxy(worker_args=sys.argv[1:])
    with suppress(KeyboardInterrupt):
        asyncio.run(proxy.run())


if __name__ == "__main__":
    main()
