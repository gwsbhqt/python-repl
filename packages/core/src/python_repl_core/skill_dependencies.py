"""Prepare a selected skill's declared runtime requirements in the host's kernel venv."""
from __future__ import annotations

import asyncio
from importlib import metadata
from pathlib import Path
import platform
import stat
import sys
import tomllib
from typing import TYPE_CHECKING

from . import packages

if TYPE_CHECKING:
    from packaging.requirements import Requirement

PREPARE_TIMEOUT_SECONDS = 900


def _requirements(directory: Path) -> list[Requirement]:
    manifest = directory / "pyproject.toml"
    try:
        mode = manifest.stat().st_mode
    except FileNotFoundError:
        if manifest.is_symlink():
            raise ValueError("pyproject.toml is a broken link") from None
        return []
    if not stat.S_ISREG(mode):
        raise ValueError("pyproject.toml must be a regular file")
    with manifest.open("rb") as source:
        config = tomllib.load(source)
    project = config.get("project", {})
    if not isinstance(project, dict):
        raise ValueError("[project] must be a table")
    if "dependencies" in project.get("dynamic", ()):
        raise ValueError("Declare static project.dependencies for in-kernel preparation; dependency metadata is dynamic")
    specs = project.get("dependencies", [])
    if not isinstance(specs, list) or not all(isinstance(spec, str) for spec in specs):
        raise ValueError("project.dependencies must be an array of requirement strings")
    python = project.get("requires-python")
    if not specs and python is None:
        return []

    from packaging.requirements import Requirement
    from packaging.specifiers import SpecifierSet
    from packaging.utils import canonicalize_name

    if python is not None and not SpecifierSet(python).contains(platform.python_version(), prereleases=True):
        raise ValueError(f"Skill requires Python {python}; this kernel runs Python {platform.python_version()}")
    sources = config.get("tool", {}).get("uv", {}).get("sources", {})
    overridden = {canonicalize_name(name) for name in sources}
    active = []
    for spec in specs:
        requirement = Requirement(spec)
        if requirement.marker and not requirement.marker.evaluate():
            continue
        if requirement.url or canonicalize_name(requirement.name) in overridden:
            raise ValueError(f"{requirement.name} selects a custom source; automatic preparation requires an index requirement")
        active.append(requirement)
    return active


def _check_installed(requirements: list[Requirement]) -> tuple[set[str], set[str]]:
    """Check the selected extras and their active dependency graph, including missing transitive packages."""
    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name

    pending = list(requirements)
    visited = set()
    missing: set[str] = set()
    distributions = {}
    while pending:
        requirement = pending.pop()
        name = canonicalize_name(requirement.name)
        if requirement.url:
            raise ValueError(f"{name} requires an explicit source; automatic preparation uses the host's package sources")
        if name not in distributions:
            try:
                distributions[name] = metadata.distribution(name)
                packages.observe_installed_version(name, distributions[name])
            except metadata.PackageNotFoundError:
                distributions[name] = None
        dist = distributions[name]
        if dist is None:
            missing.add(name)
            continue
        if not requirement.specifier.contains(dist.version, prereleases=True):
            raise ValueError(f"{name} {dist.version} is installed; the skill requires {requirement}. Keeping the installed version.")
        key = (name, frozenset(requirement.extras))
        if key in visited:
            continue
        visited.add(key)
        for spec in dist.requires or ():
            child = Requirement(spec)
            if child.marker is None or any(child.marker.evaluate({"extra": extra}) for extra in requirement.extras | {""}):
                pending.append(child)
    return missing, set(distributions)


async def prepare_skill_dependencies(
    directory: str | Path, *, environment: str | Path | None, constraints: str | None = None,
) -> dict:
    """Check a trusted skill without importing it. Only its authorized kernel venv may receive new packages."""
    result = {"status": "ready", "changed": [], "stale": []}
    try:
        requirements = _requirements(Path(directory))
        if not requirements:
            return result
        missing, selected = _check_installed(requirements)
        if missing:
            if environment is None or sys.prefix == sys.base_prefix or Path(environment).resolve() != Path(sys.prefix).resolve():
                raise ValueError(f"Missing {', '.join(sorted(missing))}; package installation requires the host's kernel venv")
            async with asyncio.timeout(PREPARE_TIMEOUT_SECONDS), packages.installation_lock():
                # A different kernel may have finished installing while we waited for the lock.
                missing, selected = _check_installed(requirements)
                if missing:
                    protected = "\n".join([constraints or "", *packages.installed_version_constraints()]) + "\n"
                    receipt = await packages.install_locked(
                        [str(req) for req in requirements], constraints=protected, timeout=None,
                    )
                    result["changed"] = receipt["changed"]
                    missing, selected = _check_installed(requirements)
                    if missing:
                        raise RuntimeError(f"uv finished but the kernel still lacks {', '.join(sorted(missing))}")
        result["stale"] = packages.stale_modules(selected)
        if result["stale"]:
            result.update(status="restart_required", reason="Restart this kernel to load updated modules: " + ", ".join(result["stale"]))
    except TimeoutError:
        result.update(status="failed", reason=f"Preparing skill dependencies timed out after {PREPARE_TIMEOUT_SECONDS} s; check the environment before retrying")
    except Exception as exc:
        result.update(status="failed", reason=f"{type(exc).__name__}: {exc}")
    return result
