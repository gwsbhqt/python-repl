"""`repl.install`: add third-party packages to the running kernel.

Why this exists: a kernel without a library pushed the model into starting a
second interpreter per cell (`uv run --with pymupdf python -c ...`), which
throws away the whole point of a persistent kernel — nothing that process
builds can stay in this namespace.

The kernel runs in its own venv, built by the host like Prime's kernel-venv,
so packages go straight into it with `uv pip install --python sys.executable`
and stay for every later kernel. A kernel that is not in a venv refuses: the
installer would write into a Python the rest of the machine uses.

What is NOT done: `importlib.reload` of already-imported modules. Reloading a
package with submodules or C extensions leaves a mix of old and new code that
fails later and obscurely. Such modules are reported as stale, and the model
chooses `repl.restart()`.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import errno
import importlib
import importlib.metadata
import importlib.util
import os
import re
import shutil
import site
import sys
import sysconfig
import tomllib
from pathlib import Path
from typing import Any


def _site_packages() -> Path:
    return Path(sysconfig.get_paths()["purelib"])


def uv_install_args() -> list[str]:
    """Select the kernel's interpreter and the user's package sources, independently of the project."""
    args = ["pip", "install", "--python", sys.executable]
    explicit = os.environ.get("UV_CONFIG_FILE")
    if explicit:
        # uv interprets a relative config after changing directory. Keep the lexical path for relative sources.
        config = (Path(os.environ.get("UV_WORKING_DIR") or ".") / explicit).absolute()
    else:
        if os.environ.get("UV_NO_CONFIG", "").lower() in {"1", "true", "yes", "on"}:
            return [*args, "--no-config"]
        if os.name == "nt":
            directory = os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming"
        else:
            directory = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
        config = (Path(directory) / "uv" / "uv.toml").absolute()

    try:
        with config.open("rb") as stream:
            settings = tomllib.load(stream).get("pip", {})
    except (OSError, tomllib.TOMLDecodeError) as exc:
        if not explicit and isinstance(exc, FileNotFoundError):
            return [*args, "--no-config"]
        raise RuntimeError(f"Could not read uv configuration {config}: {exc}") from exc
    if not isinstance(settings, dict):
        raise RuntimeError(f"The pip setting in {config} must be a TOML table")
    if "target" in settings:
        raise RuntimeError(
            "The uv configuration sets [pip].target, which redirects packages outside the kernel's normal "
            "installation layout. Set UV_CONFIG_FILE to a configuration containing your package sources "
            "without that target."
        )
    args.extend(["--config-file", str(config)])
    if "prefix" in settings:
        args.extend(["--prefix", sys.prefix])
    return args


def _distributions(target: Path) -> dict[str, tuple[str, Path]]:
    """Installed distributions in `target`: normalized name -> (version, dist-info path)."""
    found: dict[str, tuple[str, Path]] = {}
    for info in target.glob("*.dist-info"):
        try:
            dist = importlib.metadata.Distribution.at(info)
            name = dist.metadata["Name"]
            version = dist.version
        except Exception:  # noqa: BLE001 - a broken dist-info is reported by the installer, not here
            continue
        if name:
            found[re.sub(r"[-_.]+", "-", name).lower()] = (version, info)
    return found


def installed_version_constraints() -> list[str]:
    paths = sysconfig.get_paths()
    versions = {}
    for directory in {paths["purelib"], paths["platlib"]}:
        versions.update(_distributions(Path(directory)))
    return [f"{name}=={version}" for name, (version, _) in sorted(versions.items())]


def _top_level_modules(dist: importlib.metadata.Distribution) -> list[str]:
    """Importable top-level names a distribution provides."""
    listed = dist.read_text("top_level.txt")
    if listed:
        names = [line.strip() for line in listed.splitlines()]
    else:
        names = []
        for file in dist.files or ():
            first = file.parts[0] if file.parts else ""
            if first.endswith((".dist-info", ".data")) or first in ("..", "bin", "__pycache__"):
                continue
            if len(file.parts) == 1:
                if first.endswith(".py"):
                    first = first[:-3]
                elif first.endswith((".so", ".pyd")):
                    first = first.split(".", 1)[0]
                else:
                    continue
            names.append(first)
    return sorted({n for n in names if n.isidentifier()})


def _tail(text: str, lines: int = 15) -> str:
    return "\n".join(text.strip().splitlines()[-lines:])


class InstallResult(dict):
    """`repl.install` result: an ordinary dict that displays as a short report."""

    def __repr__(self) -> str:
        out = ["── repl.install · ok (view of a dict) ──"]
        changed = [f"{c['name']} {c['version']}" + (f" (was {c['previous']})" if c.get("previous") else "")
                   for c in self["changed"]]
        out.append("installed: " + (", ".join(changed) if changed else "nothing changed — already installed"))
        out.append(f"environment: {self['environment']} (the kernel venv; every later kernel uses it)")
        if self["importable_now"]:
            out.append("importable now: " + ", ".join(self["importable_now"]))
        if self["stale"]:
            out.append(
                "stale: " + ", ".join(self["stale"]) + " were imported before this install and still run the OLD "
                "code. Use the kernel_state tool with action='restart' to start a fresh kernel after this cell "
                "(variables come back from the snapshot, installed packages stay)."
            )
        return "\n".join(out)

    __str__ = __repr__


@asynccontextmanager
async def installation_lock():
    """Serialize resolver decisions and writes across kernels that share this venv."""
    with (Path(sys.prefix) / ".python-repl-install.lock").open("a+b") as lock:
        if os.name == "nt":
            import msvcrt

            def acquire():
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            def acquire():
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

        while True:
            try:
                acquire()
                break
            except OSError as exc:
                if exc.errno not in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                    raise
                await asyncio.sleep(0.05)
        yield


# Loaded modules keep their old objects until this process restarts.
_stale_by_distribution: dict[str, set[str]] = {}
_observed_versions: dict[str, str] = {}


def observe_installed_version(name: str, dist: importlib.metadata.Distribution) -> None:
    """Notice a shared venv update made by a different kernel since this skill was prepared."""
    version = dist.version
    previous = _observed_versions.get(name)
    if previous is not None and previous != version:
        loaded = set(_top_level_modules(dist)).intersection(sys.modules)
        if loaded:
            _stale_by_distribution.setdefault(name, set()).update(loaded)
    _observed_versions[name] = version


def stale_modules(distributions: set[str]) -> list[str]:
    return sorted({module for name in distributions for module in _stale_by_distribution.get(name, ())})


async def install(
    specs: list[str], *, upgrade: bool = False, timeout: float | None = 900, constraints: str | None = None,
) -> InstallResult:
    """Install requirement specs into the kernel venv and make them importable now."""
    if not specs or not all(isinstance(s, str) and s.strip() for s in specs):
        raise ValueError('pass one or more requirement strings: await repl.install("pymupdf", "openpyxl>=3.1")')
    bad = [s for s in specs if s.lstrip().startswith("-")]
    if bad:
        raise ValueError(f"installer options are not accepted as requirements: {bad}; use upgrade=True for --upgrade")
    if sys.prefix == sys.base_prefix:
        raise RuntimeError(f"this kernel runs on {sys.executable}, not in its own venv, so repl.install is unavailable here")
    async with installation_lock():
        return await install_locked(specs, upgrade=upgrade, timeout=timeout, constraints=constraints)


async def install_locked(
    specs: list[str], *, upgrade: bool = False, timeout: float | None = 900, constraints: str | None = None,
) -> InstallResult:
    """Install after the caller has verified the venv and acquired its installation lock."""
    uv = shutil.which("uv")
    if uv is None:
        raise RuntimeError("repl.install needs `uv` on PATH, the installer the kernel venv was built with")
    target = _site_packages()
    before = _distributions(target)
    seen_pth = {p.name for p in target.glob("*.pth")}
    argv = [uv, *uv_install_args()]
    if constraints is not None:
        argv.extend(["--constraints", "-"])
    if upgrade:
        argv.append("--upgrade")
    argv.extend(s.strip() for s in specs)

    # The kernel's PYTHONPATH points at the bridge and vendored modules; the
    # installer has no business seeing them.
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    proc = await asyncio.create_subprocess_exec(
        *argv, stdin=asyncio.subprocess.PIPE if constraints is not None else None,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=env,
    )
    try:
        stdin = constraints.encode() if constraints is not None else None
        out, err = await asyncio.wait_for(proc.communicate(stdin), timeout)
    except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        await proc.communicate()
        _refresh(target, seen_pth)
        if isinstance(exc, asyncio.CancelledError):
            raise
        raise RuntimeError(f"uv did not finish within {timeout} s and was killed; "
                           "the kernel venv may hold a partial install") from None
    _refresh(target, seen_pth)
    if proc.returncode != 0:
        text = _tail(err.decode(errors="replace")) or _tail(out.decode(errors="replace"))
        raise RuntimeError(f"uv failed (exit {proc.returncode}):\n{text}")

    after = _distributions(target)
    changed = []
    for name, (version, info) in sorted(after.items()):
        previous = before.get(name)
        if previous is None or previous[0] != version:
            changed.append({"name": name, "version": version, "previous": previous[0] if previous else None,
                            "modules": _top_level_modules(importlib.metadata.Distribution.at(info))})
    modules = sorted({m for c in changed for m in c["modules"]})
    stale = [m for m in modules if m in sys.modules]
    for change in changed:
        loaded = [name for name in change["modules"] if name in sys.modules]
        if loaded:
            _stale_by_distribution.setdefault(change["name"], set()).update(loaded)
        _observed_versions[change["name"]] = change["version"]
    # find_spec on a TOP-LEVEL name locates it without executing it.
    importable = [m for m in modules if m not in sys.modules and importlib.util.find_spec(m) is not None]
    return InstallResult(environment=sys.prefix, changed=changed, importable_now=importable, stale=stale)


def _refresh(target: Path, seen_pth: set[str]) -> None:
    """Let the import system see files that appeared after the kernel started."""
    sys.path_importer_cache.pop(str(target), None)
    for pth in sorted(target.glob("*.pth")):
        if pth.name not in seen_pth:
            site.addpackage(str(target), pth.name, set(sys.path))
    importlib.invalidate_caches()


#: Set by `repl.restart()`, read once by the host at the end of the cell.
_RESTART: dict[str, str] = {}


def request_restart(reason: str | None = None) -> dict[str, Any]:
    """Ask the host to replace this kernel once the current cell ends."""
    _RESTART["reason"] = reason or "requested by the cell"
    return {
        "restart": "after this cell",
        "effect": "the next cell runs on a fresh kernel with this kernel's variables restored from a "
                  "snapshot taken at the end of this cell; files and installed packages stay",
    }


def take_restart() -> str | None:
    """The pending restart reason, cleared on read."""
    return _RESTART.pop("reason", None)


if __name__ == "__main__":
    # The host uses the new venv's interpreter before any of its packages are installed.
    try:
        args = uv_install_args()
    except RuntimeError as error:
        raise SystemExit(str(error)) from None
    os.execvp("uv", ["uv", *args, *sys.argv[1:]])
