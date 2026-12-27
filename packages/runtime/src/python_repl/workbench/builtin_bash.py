"""Foreground bash execution and stream spill/verification helpers."""

from __future__ import annotations

import asyncio
import atexit
import hashlib
import math
import os
import shutil
import signal
import sys
import tempfile
from contextlib import ExitStack
from pathlib import Path
from typing import Any, BinaryIO

from .builtin_fs import _resolve_path
from .builtin_results import (
    ToolCallError,
    _BASH_MAX_BYTES,
    _BashResult,
    _NestedResult,
    _bt_attr,
)
import threading
from python_repl.guards.shell import check_all_command_guards

_ACTIVE_BASH_PGIDS: set[int] = set()
_BASH_CLEANUP_REGISTERED = False


def _cleanup_active_bash_pgids() -> None:
    for pgid in list(_ACTIVE_BASH_PGIDS):
        try:
            os.killpg(pgid, signal.SIGKILL)
        except OSError:
            pass
        _ACTIVE_BASH_PGIDS.discard(pgid)


def _register_bash_cleanup() -> None:
    global _BASH_CLEANUP_REGISTERED
    if _BASH_CLEANUP_REGISTERED:
        return
    _BASH_CLEANUP_REGISTERED = True
    atexit.register(_cleanup_active_bash_pgids)
    if threading.current_thread() is threading.main_thread():
        prev_handler = signal.getsignal(signal.SIGTERM)
        if prev_handler is not signal.SIG_IGN:
            def _sigterm_cleanup(signum: int, frame: Any) -> None:
                _cleanup_active_bash_pgids()
                if callable(prev_handler):
                    prev_handler(signum, frame)
                else:
                    signal.signal(signal.SIGTERM, signal.SIG_DFL)
                    os.kill(os.getpid(), signal.SIGTERM)
            signal.signal(signal.SIGTERM, _sigterm_cleanup)


def _ensure_default_tool_path(env: dict[str, str]) -> None:
    """Append missing user/Homebrew tool directories so child shells inherit mise and local CLIs."""
    home = Path(env.get("HOME") or str(Path.home()))
    mise_dir = env.get("MISE_DATA_DIR") or (
        str(Path(env["XDG_DATA_HOME"]) / "mise") if env.get("XDG_DATA_HOME") else str(home / ".local/share/mise")
    )
    local_bin = Path(env["XDG_BIN_HOME"]) if env.get("XDG_BIN_HOME") else home / ".local/bin"
    candidates = [str(local_bin), str(Path(mise_dir) / "shims")]
    if sys.platform == "darwin":
        candidates.extend(["/opt/homebrew/bin", "/usr/local/bin"])
    parts = [p for p in env.get("PATH", "").split(os.pathsep) if p]
    seen = set(parts)
    for d in candidates:
        if d not in seen and Path(d).is_dir():
            parts.append(d)
            seen.add(d)
    if parts:
        env["PATH"] = os.pathsep.join(parts)


async def _bash_stream(source: BinaryIO, label: str, capture_dir: Path | None) -> _NestedResult:
    max_bytes = _bt_attr("_BASH_MAX_BYTES", _BASH_MAX_BYTES)
    source.seek(0)
    first = source.read(max_bytes + 1)
    truncated = len(first) > max_bytes
    kept_bytes = min(len(first), max_bytes)
    result = _NestedResult(
        text=first[:max_bytes].decode("utf-8", errors="replace"),
        truncated=truncated,
        keptBytes=kept_bytes,
    )
    if not truncated:
        result["totalBytes"] = len(first)
        return result
    if capture_dir is None:
        result["totalBytes"] = source.seek(0, os.SEEK_END)
        result["spillError"] = "no capture directory was configured"
        return result

    target = None
    digest = hashlib.sha256()
    total_bytes = 0
    try:
        capture_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        with _bt_attr("tempfile", tempfile).NamedTemporaryFile(mode="wb", dir=capture_dir, prefix=f"bash-{label}-",
                                         suffix=".bin", delete=False) as sink:
            target = Path(sink.name)
            chunk = first
            while chunk:
                sink.write(chunk)
                digest.update(chunk)
                total_bytes += len(chunk)
                # A large capture must let other foreground commands time out or be cancelled.
                await asyncio.sleep(0)
                chunk = source.read(256 * 1024)
    except OSError as exc:
        result["totalBytes"] = source.seek(0, os.SEEK_END)
        result["spillError"] = f"could not save full {label} in {capture_dir}: {exc}"
    else:
        result["totalBytes"] = total_bytes
        result["spillPath"] = str(target)
        result["spillSha256"] = digest.hexdigest()
    finally:
        if target is not None and "spillPath" not in result:
            try:
                target.unlink(missing_ok=True)
            except OSError as cleanup_error:
                reason = result.get("spillError", "capture cancelled")
                result["spillError"] = f"{reason}; could not remove partial file {target}: {cleanup_error}"
    return result


def _read_verified_spill(
    spill_path: str,
    stream: str,
    expected_total: int,
    expected_sha: str,
    expected_kept: int | None,
    expected_prefix: str,
) -> str:
    path = Path(spill_path)
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ValueError(f"could not read full {stream} capture at {spill_path}: {exc}") from exc
    if len(raw) != expected_total:
        raise ValueError(
            f"capture size mismatch for {spill_path}: expected {expected_total} bytes, got {len(raw)} bytes"
        )
    actual_sha = hashlib.sha256(raw).hexdigest()
    if actual_sha != expected_sha:
        raise ValueError(
            f"capture checksum mismatch for {spill_path}: expected {expected_sha}, got {actual_sha}"
        )
    if type(expected_kept) is int and raw[:expected_kept].decode("utf-8", errors="replace") != expected_prefix:
        raise ValueError(
            f"capture prefix mismatch for {spill_path}: file head does not match in-memory {stream}.text"
        )
    return raw.decode("utf-8", errors="replace")


async def require_complete_stream(receipt: Any, stream: str = "stdout", *, check_exit: bool = True) -> str:
    """Return the complete UTF-8 output for ``receipt[stream]``, verifying completeness and capture integrity."""
    if stream not in ("stdout", "stderr"):
        raise ValueError(f"stream must be 'stdout' or 'stderr', got {stream!r}")
    if not isinstance(receipt, dict):
        raise ValueError(f"receipt must be a bash result dict, got {type(receipt).__name__}")
    if receipt.get("kind") != "foreground":
        raise ValueError(f"command did not complete as a foreground run (kind={receipt.get('kind')!r})")
    if receipt.get("timedOut"):
        raise ValueError(f"command timed out after {receipt.get('timeoutMs')}ms; output may be incomplete")
    if receipt.get("signal"):
        raise ValueError(f"command exited with signal {receipt.get('signal')}; output may be incomplete")
    if receipt.get("stopped") or receipt.get("aborted"):
        raise ValueError("command was stopped or aborted; output may be incomplete")
    exit_code = receipt.get("exitCode")
    if type(exit_code) is not int:
        raise ValueError(f"command has invalid exitCode {exit_code!r}; output completeness cannot be verified")
    if check_exit and exit_code != 0:
        raise ValueError(
            f"command exited with exitCode={exit_code}; inspect r.stderr or pass check_exit=False if non-zero exit is expected"
        )

    output = receipt.get(stream)
    if not isinstance(output, dict) or not isinstance(output.get("text"), str):
        raise ValueError(f"receipt[{stream!r}] is missing or has no string 'text'")
    truncated = output.get("truncated")
    if type(truncated) is not bool:
        raise ValueError(f"receipt[{stream!r}]['truncated'] must be a bool, got {truncated!r}")

    if not truncated:
        total_bytes = output.get("totalBytes")
        kept_bytes = output.get("keptBytes")
        if total_bytes is not None and kept_bytes is not None and total_bytes != kept_bytes:
            raise ValueError(
                f"receipt[{stream!r}] claims truncated=False but totalBytes={total_bytes} != keptBytes={kept_bytes}"
            )
        return output["text"]

    spill_path = output.get("spillPath")
    if not isinstance(spill_path, str) or not spill_path:
        detail = output.get("spillError") or "no spillPath was recorded"
        raise ValueError(f"{stream} was truncated and cannot be verified complete ({detail})")

    expected_total = output.get("totalBytes")
    expected_sha = output.get("spillSha256")
    expected_kept = output.get("keptBytes")
    if type(expected_total) is not int or not isinstance(expected_sha, str) or not expected_sha:
        location = (
            f"existing unverified capture is at {spill_path}"
            if Path(spill_path).is_file()
            else f"referenced capture {spill_path} is missing"
        )
        raise ValueError(
            f"{stream} was truncated without integrity metadata (totalBytes/spillSha256), "
            f"so completeness cannot be verified; {location}"
        )

    return await asyncio.to_thread(
        _read_verified_spill,
        spill_path,
        stream,
        expected_total,
        expected_sha,
        expected_kept,
        output["text"],
    )


def _pyskill_commands_from_ns(skills_ns: Any) -> dict[str, str]:
    entries = getattr(skills_ns, "_entries", None)
    if not isinstance(entries, dict):
        return {}
    out: dict[str, str] = {}
    for key, entry in entries.items():
        if not isinstance(entry, dict):
            continue
        doc_path = str(entry.get("doc_path") or "")
        if Path(doc_path).name not in ("SKILL.md", "PYSKILL.md"):
            continue
        name = entry.get("name")
        if isinstance(name, str) and name:
            out[name] = str(key)
    return out


def _pyskill_exports_hint(skills_ns: Any, import_name: str) -> str:
    loaded = getattr(skills_ns, "_loaded", None)
    if not isinstance(loaded, dict):
        return ""
    mod = loaded.get(import_name)
    if mod is None:
        return ""
    mod_prefix = f"{import_name}."
    names = []
    for n in dir(mod):
        if n.startswith("_"):
            continue
        val = getattr(mod, n, None)
        if not callable(val):
            continue
        val_mod = getattr(val, "__module__", "")
        if val_mod == import_name or val_mod.startswith(mod_prefix):
            names.append(n)
    if not names:
        return ""
    shown = ", ".join(names[:12])
    more = f", +{len(names) - 12} more" if len(names) > 12 else ""
    return f" Exports: {shown}{more}."


async def _bash_impl(
    payload: dict[str, Any],
    *,
    capture_dir: Path | None = None,
    skills_ns: Any = None,
) -> _BashResult:
    command = payload.get("command")
    if not isinstance(command, str):
        raise ToolCallError("bash", f"command must be a non-empty string (got {type(command).__name__})")
    if not command.strip():
        raise ToolCallError("bash", "command must be a non-empty string")
    allow_skill_cli = payload.get("allow_skill_cli", False)
    if type(allow_skill_cli) is not bool:
        raise ToolCallError("bash", "allow_skill_cli must be a bool")
    if type(payload.get("run_in_background", False)) is not bool:
        raise ToolCallError("bash", "run_in_background must be a bool")
    if payload.get("run_in_background"):
        raise ToolCallError("bash", "run_in_background requires a host job queue; this helper runs in the foreground")
    if not allow_skill_cli and skills_ns is not None:
        from python_repl.guards.skills import detect_pyskill_cli_invocation

        sync_project_cwd = getattr(skills_ns, "_sync_project_cwd", None)
        if callable(sync_project_cwd):
            await sync_project_cwd()
        sync_skill_roots = getattr(skills_ns, "_sync_skill_roots", None)
        if callable(sync_skill_roots):
            await sync_skill_roots()
        hit = detect_pyskill_cli_invocation(command, _pyskill_commands_from_ns(skills_ns))
        if hit is not None:
            cli_name, import_name = hit
            hint = _pyskill_exports_hint(skills_ns, import_name)
            raise ToolCallError(
                "bash",
                f"{cli_name!r} is available as Python skill skills.{import_name}. "
                f"Read docs first with await skills.describe({cli_name!r}) before calling "
                f"skills.{import_name} (use await skills.reload({cli_name!r}) after editing source).{hint} "
                "Pass allow_skill_cli=True only when explicitly testing the CLI executable.",
            )
    raw_dir = payload.get("workdir")
    work_dir = _resolve_path(raw_dir, "bash") if raw_dir is not None else Path.cwd()
    if not work_dir.is_dir():
        raise ToolCallError("bash", f"workdir is not a directory: {work_dir}")
    stdin_text = payload.get("stdin")
    if stdin_text is not None and not isinstance(stdin_text, str):
        raise ToolCallError("bash", "stdin must be a string")
    timeout_ms = payload.get("timeoutMs")
    if timeout_ms is not None and (type(timeout_ms) not in (int, float) or not math.isfinite(timeout_ms) or timeout_ms <= 0):
        raise ToolCallError("bash", "timeoutMs must be a finite positive number")

    env = os.environ.copy()
    extra_env = payload.get("env")
    caller_set_path = False
    if extra_env is not None:
        if not isinstance(extra_env, dict):
            raise ToolCallError("bash", "env must be a dict of environment overrides")
        for k, v in extra_env.items():
            key = str(k)
            if key == "PATH":
                caller_set_path = True
            if v is None:
                env.pop(key, None)
            else:
                env[key] = str(v)
    if not caller_set_path:
        _ensure_default_tool_path(env)

    guard_err = check_all_command_guards(command, cwd=work_dir, env=env)
    if guard_err:
        raise ToolCallError("bash", guard_err)

    shell = _bt_attr("shutil", shutil).which("bash")
    if not shell:
        raise ToolCallError("bash", "Bash executable not found on PATH")
    timed_out = False
    # Capture both streams independently even if the timeout interrupts communicate().
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        try:
            stdin_bytes = stdin_text.encode("utf-8") if stdin_text is not None else None
            _register_bash_cleanup()
            proc = await asyncio.create_subprocess_exec(
                shell, "-c", command, cwd=work_dir, env=env, start_new_session=True,
                stdin=asyncio.subprocess.PIPE if stdin_bytes is not None else asyncio.subprocess.DEVNULL,
                stdout=stdout, stderr=stderr,
            )
            _ACTIVE_BASH_PGIDS.add(proc.pid)
        except (OSError, ValueError) as exc:
            raise ToolCallError("bash", f"Cannot start bash: {exc}") from None
        try:
            await asyncio.wait_for(proc.communicate(stdin_bytes), None if timeout_ms is None else timeout_ms / 1000)
        except asyncio.TimeoutError:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            await proc.wait()
            timed_out = True
        except BaseException:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except BaseException:
                pass
            raise
        finally:
            _ACTIVE_BASH_PGIDS.discard(proc.pid)
        streams = {}
        with ExitStack() as unfinished:
            for label, source in (("stdout", stdout), ("stderr", stderr)):
                stream = streams[label] = await _bash_stream(source, label, capture_dir)
                if "spillPath" in stream:
                    unfinished.callback(Path(stream.spillPath).unlink, missing_ok=True)
            unfinished.pop_all()
    rc = proc.returncode
    sig = signal.Signals(-rc).name if rc is not None and rc < 0 else None
    return _BashResult(
        kind="foreground", cwd=str(work_dir), command=command, description=payload.get("description"),
        exitCode=None if sig else rc, signal=sig, timedOut=timed_out, timeoutMs=timeout_ms,
        **streams,
    )
