"""Tests ensuring foreground bash process groups are reaped on cancel/exit."""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from python_repl.workbench import builtin_bash


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def test_cleanup_active_bash_pgids_kills_process_group(tmp_path: Path) -> None:
    pid_file = tmp_path / "child.pid"
    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            (
                "import pathlib, subprocess, sys, time; "
                f"c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
                f"pathlib.Path({str(pid_file)!r}).write_text(str(c.pid)); "
                "time.sleep(60)"
            ),
        ],
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 5.0
        while not pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert pid_file.exists()
        child_pid = int(pid_file.read_text().strip())
        builtin_bash._ACTIVE_BASH_PGIDS.add(proc.pid)
        builtin_bash._cleanup_active_bash_pgids()
        assert proc.pid not in builtin_bash._ACTIVE_BASH_PGIDS
        proc.wait(timeout=5)
        wait_child = time.monotonic() + 5.0
        while _pid_alive(child_pid) and time.monotonic() < wait_child:
            time.sleep(0.05)
        assert not _pid_alive(child_pid)
    finally:
        builtin_bash._ACTIVE_BASH_PGIDS.discard(proc.pid)
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass


def test_bash_cancel_kills_nested_child_and_untracks(tmp_path: Path) -> None:
    pid_file = tmp_path / "nested.pid"

    async def _run() -> None:
        task = asyncio.create_task(
            builtin_bash._bash_impl(
                {
                    "command": (
                        "sleep 60 & echo $! > "
                        + repr(str(pid_file))
                        + "; wait"
                    ),
                    "workdir": str(tmp_path),
                },
                capture_dir=tmp_path / "cap",
            )
        )
        deadline = time.monotonic() + 5.0
        while not pid_file.exists() and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        assert pid_file.exists()
        child_pid = int(pid_file.read_text().strip())
        assert len(builtin_bash._ACTIVE_BASH_PGIDS) >= 1
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        wait_child = time.monotonic() + 5.0
        while _pid_alive(child_pid) and time.monotonic() < wait_child:
            await asyncio.sleep(0.05)
        assert not _pid_alive(child_pid)
        assert not builtin_bash._ACTIVE_BASH_PGIDS

    asyncio.run(_run())
