"""Pure-stdlib Python skill discovery and CLI/read guard helpers for hooks and REPL tools."""

from __future__ import annotations

import keyword
import os
import re
from pathlib import Path
from typing import Sequence

from .shell import iter_shell_segments_recursive, unwrap_segment

_FRONTMATTER_RE = re.compile(r"^---\r?\n(.*?)\r?\n---(?:\r?\n|$)", re.DOTALL)
_NAME_FIELD_RE = re.compile(r'^name:\s*(["\']?)([A-Za-z0-9][A-Za-z0-9_-]*)\1\s*$', re.MULTILINE)
unwrap_shell_segment = unwrap_segment


def _read_skill_name(doc_path: Path, fallback: str) -> str:
    try:
        head = doc_path.read_text(encoding="utf-8-sig")[:4096]
    except (OSError, UnicodeError):
        return fallback
    fm = _FRONTMATTER_RE.match(head)
    if fm is None:
        return fallback
    match = _NAME_FIELD_RE.search(fm.group(1))
    return match.group(2) if match else fallback


def _has_python_package(skill_dir: Path, import_name: str) -> bool:
    src_dir = skill_dir / "src"
    if not src_dir.is_dir():
        return False
    return (src_dir / import_name / "__init__.py").is_file() or (src_dir / f"{import_name}.py").is_file()


def configured_skill_roots() -> list[Path]:
    """Return global skill search roots from environment variables or the default user directory."""
    env_roots = (
        os.environ.get("PYTHON_REPL_SKILL_ROOTS")
        or os.environ.get("AGY_PYTHON_REPL_SKILL_ROOTS")
        or ""
    ).strip()
    if env_roots:
        return [Path(p).expanduser() for p in env_roots.split(os.pathsep) if p.strip()]
    return [Path.home() / ".agents" / "skills"]


def _find_repo_root(start: Path) -> Path:
    try:
        cur = start.expanduser().resolve()
    except OSError:
        cur = start.expanduser()
    for parent in (cur, *cur.parents):
        if (parent / ".git").exists():
            return parent
    return cur


def default_skill_roots(workspace: str | Path | None = None) -> list[Path]:
    """Return default skill search roots matching KernelManager discovery."""
    roots = configured_skill_roots()
    if workspace:
        ws_skills = _find_repo_root(Path(workspace)) / ".agents" / "skills"
        if ws_skills not in roots:
            roots.append(ws_skills)
    return roots


def discover_pyskill_commands(
    workspace: str | Path | None = None,
    *,
    roots: Sequence[Path] | None = None,
) -> dict[str, str]:
    """Return {cli_name: import_name} for discovered skills that provide SKILL.md (or transitional PYSKILL.md) + Python src."""
    commands: dict[str, str] = {}
    search_roots = list(roots) if roots is not None else default_skill_roots(workspace)
    for root in search_roots:
        try:
            if not root.is_dir():
                continue
            entries = sorted(root.iterdir(), key=lambda p: p.name)
        except OSError:
            continue
        for entry in entries:
            if entry.name.startswith("."):
                continue
            try:
                if not entry.is_dir():
                    continue
                skill_doc = entry / "SKILL.md"
                legacy_doc = entry / "PYSKILL.md"
                doc = skill_doc if skill_doc.is_file() else (legacy_doc if legacy_doc.is_file() else None)
                if doc is None:
                    continue
            except OSError:
                continue
            skill_name = _read_skill_name(doc, entry.name)
            import_name = skill_name.replace("-", "_")
            if not import_name.isidentifier() or keyword.iskeyword(import_name):
                continue
            try:
                if not _has_python_package(entry, import_name):
                    continue
            except OSError:
                continue
            commands[skill_name] = import_name
    return commands


discover_skill_commands = discover_pyskill_commands


def find_pyskill_sibling(path_value: str | Path) -> tuple[Path, str] | None:
    """Single-document SKILL.md mode no longer intercepts or redirects SKILL.md reads to PYSKILL.md."""
    return None


def detect_pyskill_cli_invocation(command: str, skill_commands: dict[str, str]) -> tuple[str, str] | None:
    """Return (cli_name, import_name) if any shell segment invokes a discovered pyskill CLI."""
    if not command or not command.strip() or not skill_commands:
        return None
    for seg in iter_shell_segments_recursive(command):
        base, _args = unwrap_shell_segment(seg)
        if base and base in skill_commands:
            return base, skill_commands[base]
    return None
