"""Glob and grep search primitives with ignore-rule and ripgrep support."""

from __future__ import annotations

import asyncio
import base64
import fnmatch
import json
import os
import re
import shutil
import stat
from collections import defaultdict
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from .builtin_fs import _resolve_path
from .builtin_results import (
    ToolCallError,
    _GREP_MAX_BYTES,
    _GREP_SHOW,
    _GlobResult,
    _GrepMatch,
    _GrepResult,
    _LINE_SHOW,
    _NestedList,
    _SearchMatch,
    _bt_attr,
    _wrap_nested,
)

_IGNORED_DIRS = frozenset({
    ".git", "node_modules", ".venv", "site-packages", "__pycache__",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox",
    "build", "dist", "target", ".next", ".nuxt",
})
_IGNORED_GREP_GLOBS = (
    "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "uv.lock", "Cargo.lock",
    "poetry.lock", "composer.lock", "Gemfile.lock", "bun.lock", "bun.lockb",
    "*.min.js", "*.min.css", "*.min.mjs", "*.map",
)
_GREP_IGNORE_MARKERS = frozenset({".git", ".gitignore", ".ignore", ".rgignore"})
_GREP_NEEDS_RG = "Applying ignore files requires ripgrep (rg); use scope='all' to include ignored files"
_IGNORE_FILE_ORDER = (".gitignore", ".ignore", ".rgignore")


def _is_ignored_grep_file(name: str) -> bool:
    return any(fnmatch.fnmatchcase(name, pat) for pat in _IGNORED_GREP_GLOBS)


def _skipped_dirs(target: Path, pattern: str) -> set[str]:
    named = set(target.parts) | set(Path(pattern).parts)
    return {".git"} | (_IGNORED_DIRS - named)


def _skip_egg_info(target: Path, pattern: str) -> bool:
    return not any(part.endswith(".egg-info") for part in (*target.parts, *Path(pattern).parts))


def _has_ignore_markers(root: Path) -> bool:
    resolved = root.resolve()
    for directory in (resolved, *resolved.parents):
        if any((directory / marker).exists() for marker in _GREP_IGNORE_MARKERS):
            return True
    return False


def _path_matches(path: Path, pattern: str) -> bool:
    if "/" not in pattern:
        return fnmatch.fnmatchcase(path.name, pattern)
    if pattern.startswith("/"):
        return False
    names, parts = path.parts, Path(pattern).parts

    def match(i: int, j: int) -> bool:
        if j == len(parts):
            return i == len(names)
        if parts[j] == "**":
            return any(match(k, j + 1) for k in range(i, len(names) + 1))
        return i < len(names) and fnmatch.fnmatchcase(names[i], parts[j]) and match(i + 1, j + 1)

    return match(0, 0)


def _parse_ignore_file(path: Path, base: Path) -> list[tuple[Path, str, bool, bool, bool]]:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    rules: list[tuple[Path, str, bool, bool, bool]] = []
    for raw_line in text.splitlines():
        line = raw_line.rstrip("\r\n")
        while line.endswith(" ") and not line.endswith("\\ "):
            line = line[:-1]
        if not line or line.startswith("#"):
            continue
        if line.startswith(r"\#") or line.startswith(r"\!"):
            line = line[1:]
            negated = False
        elif line.startswith("!"):
            negated = True
            line = line[1:]
        else:
            negated = False
        if not line:
            continue
        dir_only = line.endswith("/")
        if dir_only:
            line = line.rstrip("/")
        if not line:
            continue
        anchored = line.startswith("/")
        if anchored:
            line = line.lstrip("/")
        if "/" in line:
            anchored = True
        rules.append((base, line, negated, dir_only, anchored))
    return rules


def _load_ignore_rules(directory: Path) -> list[tuple[Path, str, bool, bool, bool]]:
    rules: list[tuple[Path, str, bool, bool, bool]] = []
    for marker in _IGNORE_FILE_ORDER:
        candidate = directory / marker
        if candidate.is_file():
            rules.extend(_parse_ignore_file(candidate, directory))
    return rules


def _ancestor_ignore_rules(root: Path) -> list[tuple[Path, str, bool, bool, bool]]:
    ancestors: list[Path] = []
    for parent in root.parents:
        ancestors.append(parent)
        if (parent / ".git").exists():
            break
    rules: list[tuple[Path, str, bool, bool, bool]] = []
    for directory in reversed(ancestors):
        rules.extend(_load_ignore_rules(directory))
    return rules


def _is_ignored_by_rules(
    path: Path,
    *,
    is_dir: bool,
    rules: list[tuple[Path, str, bool, bool, bool]],
) -> bool:
    ignored = False
    for base, pattern, negated, dir_only, anchored in rules:
        if dir_only and not is_dir:
            continue
        try:
            rel = path.relative_to(base)
        except ValueError:
            continue
        matched = _path_matches(rel, pattern) if anchored else fnmatch.fnmatchcase(rel.name, pattern)
        if matched:
            ignored = not negated
    return ignored


def _walk_files(
    root: Path,
    skipped: set[str],
    errors: list[dict],
    *,
    normal_fallback: bool = False,
    skip_egg_info: bool = True,
    respect_ignore: bool = False,
):
    def record(exc: OSError) -> None:
        errors.append({"path": exc.filename or str(root), "error": str(exc)})

    root_resolved = root.resolve() if respect_ignore else None
    ancestor_rules = _ancestor_ignore_rules(root_resolved) if root_resolved is not None else []
    rules_by_dir: dict[Path, list[tuple[Path, str, bool, bool, bool]]] = {}

    for directory, subdirs, names in os.walk(root, onerror=record):
        if normal_fallback and (_GREP_IGNORE_MARKERS.intersection(names) or ".git" in subdirs):
            raise ToolCallError("grep", _GREP_NEEDS_RG)
        active_rules: list[tuple[Path, str, bool, bool, bool]] = []
        resolved_dir: Path | None = None
        if respect_ignore:
            resolved_dir = Path(directory).resolve()
            parent_rules = ancestor_rules if resolved_dir == root_resolved else rules_by_dir.get(resolved_dir.parent, ancestor_rules)
            local_rules = _load_ignore_rules(resolved_dir)
            active_rules = [*parent_rules, *local_rules] if local_rules else parent_rules
            rules_by_dir[resolved_dir] = active_rules
        subdirs[:] = sorted(
            d for d in subdirs
            if d not in skipped
            and not (skip_egg_info and d.endswith(".egg-info"))
            and not (normal_fallback and d.startswith("."))
            and not (active_rules and resolved_dir is not None
                     and _is_ignored_by_rules(resolved_dir / d, is_dir=True, rules=active_rules))
        )
        for name in sorted(names):
            if normal_fallback and name.startswith("."):
                continue
            if active_rules and resolved_dir is not None and _is_ignored_by_rules(resolved_dir / name, is_dir=False, rules=active_rules):
                continue
            yield Path(directory) / name


async def _glob_impl(payload: dict[str, Any]) -> _GlobResult:
    pattern = payload.get("pattern")
    if not isinstance(pattern, str) or not pattern.strip():
        raise ToolCallError("glob", "pattern must be a non-empty string")
    root = _resolve_path(payload.get("path") if payload.get("path") is not None else ".", "glob", absolute=False)
    if not root.is_dir():
        raise ToolCallError("glob", f"path is not a directory: {root}")
    scope = payload.get("scope", "normal")
    if scope not in ("normal", "all"):
        raise ToolCallError("glob", "scope must be 'normal' or 'all'")
    limit = payload.get("limit", 1000)
    if type(limit) is not int or limit < 1:
        raise ToolCallError("glob", "limit must be a positive integer")
    skipped = _skipped_dirs(root, pattern)
    skip_egg = _skip_egg_info(root, pattern)
    explicit_ignored = bool(_IGNORED_DIRS.intersection((*root.parts, *Path(pattern).parts))) or not skip_egg

    use_ignore = scope == "normal" and not explicit_ignored

    def _scan_walk() -> _GlobResult:
        matches = []
        errors = []
        for path in _walk_files(root, skipped, errors, skip_egg_info=skip_egg, respect_ignore=use_ignore):
            if not _path_matches(path.relative_to(root), pattern):
                continue
            try:
                info = path.stat()
            except OSError as exc:
                errors.append({"path": str(path), "error": str(exc)})
                continue
            if stat.S_ISREG(info.st_mode):
                matches.append((-info.st_mtime_ns, str(path)))
        matches.sort()
        return _GlobResult(root=str(root.absolute()), searchPath=str(root), pattern=pattern,
                           paths=[p for _, p in matches[:limit]], total=len(matches),
                           truncated=len(matches) > limit, unreadable=_wrap_nested(errors))

    rg = _bt_attr("shutil", shutil).which("rg") if use_ignore else None
    if rg and await asyncio.to_thread(_has_ignore_markers, root):
        cmd = [rg, "--no-config", "--no-require-git", "--files", "--hidden", "--null"]
        for directory in sorted(skipped):
            cmd.extend(["--glob", f"!**/{directory}"])
        if skip_egg:
            cmd.extend(["--glob", "!**/*.egg-info"])
        operand = "./-" if str(root) == "-" else str(root)
        cmd.extend(["--", operand])
        errors: list[dict] = []
        candidates: list[Path] = []
        resolved_root: Path | None = None
        async with _rg_output(cmd, errors, tool_name="glob") as names:
            while True:
                try:
                    entry = await names.readuntil(b"\0")
                except asyncio.IncompleteReadError as exc:
                    if exc.partial:
                        raise ToolCallError("glob", "ripgrep returned an incomplete file name") from exc
                    break
                raw_path = Path(os.fsdecode(entry[:-1]))
                if root == Path("."):
                    rel = raw_path
                else:
                    try:
                        rel = raw_path.relative_to(root)
                    except ValueError:
                        if resolved_root is None:
                            resolved_root = root.resolve()
                        rel = raw_path.resolve().relative_to(resolved_root)
                if _path_matches(rel, pattern):
                    candidates.append(root / rel)

        def _stat_candidates() -> _GlobResult:
            matches = []
            for path in candidates:
                try:
                    info = path.stat()
                except OSError as exc:
                    errors.append({"path": str(path), "error": str(exc)})
                    continue
                if stat.S_ISREG(info.st_mode):
                    matches.append((-info.st_mtime_ns, str(path)))
            matches.sort()
            return _GlobResult(root=str(root.absolute()), searchPath=str(root), pattern=pattern,
                               paths=[p for _, p in matches[:limit]], total=len(matches),
                               truncated=len(matches) > limit, unreadable=_wrap_nested(errors))

        return await asyncio.to_thread(_stat_candidates)

    return await asyncio.to_thread(_scan_walk)


def _rg_text(field: dict, *, path: bool = False) -> str:
    if "text" in field:
        return field["text"]
    raw = base64.b64decode(field["bytes"])
    return os.fsdecode(raw) if path else raw.decode("utf-8", errors="replace")


def _rg_match_span(lines_field: dict, submatches: Any, line_len: int) -> tuple[int, int] | None:
    if not isinstance(submatches, list) or not submatches or not isinstance(submatches[0], dict):
        return None
    b_start, b_end = submatches[0].get("start"), submatches[0].get("end")
    if type(b_start) is not int or type(b_end) is not int or b_start < 0 or b_end < b_start:
        return None
    if "text" in lines_field:
        raw = lines_field["text"].encode("utf-8")
    elif "bytes" in lines_field:
        raw = base64.b64decode(lines_field["bytes"])
    else:
        return None
    raw = raw.removesuffix(b"\n").removesuffix(b"\r")
    b_start = min(b_start, len(raw))
    b_end = min(max(b_end, b_start), len(raw))
    c_start = len(raw[:b_start].decode("utf-8", errors="replace"))
    c_end = c_start + len(raw[b_start:b_end].decode("utf-8", errors="replace"))
    return min(c_start, line_len), min(c_end, line_len)


@asynccontextmanager
async def _rg_output(command: list[str], errors: list[dict], *, tool_name: str = "grep"):
    import tempfile

    # Stderr must drain even when stdout is capped or the caller stops reading file names.
    with tempfile.TemporaryFile() as diagnostics:
        try:
            proc = await asyncio.create_subprocess_exec(
                *command,
                stdout=asyncio.subprocess.PIPE,
                stderr=diagnostics,
                limit=_bt_attr("_GREP_MAX_BYTES", _GREP_MAX_BYTES),
            )
        except (OSError, ValueError) as exc:
            raise ToolCallError(tool_name, f"Cannot start ripgrep: {exc}") from None
        try:
            yield proc.stdout
        finally:
            stopped_early = not proc.stdout.at_eof()
            if stopped_early and proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
            await proc.communicate()
        diagnostics.seek(0)
        message = diagnostics.read().decode("utf-8", errors="replace").strip()
    for line in message.splitlines():
        error = re.fullmatch(r"rg: (.+?): (.+\(os error \d+\).*)", line)
        if not error:
            if stopped_early:
                continue
            raise ToolCallError(tool_name, message)
        errors.append({"path": error[1], "error": error[2]})
    if not stopped_early and proc.returncode not in (0, 1) and not message:
        raise ToolCallError(tool_name, f"ripgrep exited with status {proc.returncode}")


async def _matching_file_batches(names: asyncio.StreamReader, root: Path, include: str):
    batch = []
    size = 0
    resolved_root: Path | None = None
    while True:
        try:
            entry = await names.readuntil(b"\0")
        except asyncio.IncompleteReadError as exc:
            if exc.partial:
                raise ToolCallError("grep", "ripgrep returned an incomplete file name") from exc
            # rg still validates the regex when there are no eligible files.
            yield batch or [os.devnull]
            return
        path = os.fsdecode(entry[:-1])
        raw_path = Path(path)
        try:
            rel = raw_path.relative_to(root)
        except ValueError:
            if resolved_root is None:
                resolved_root = root.resolve()
            try:
                rel = raw_path.resolve().relative_to(resolved_root)
            except ValueError:
                rel = raw_path
        if not _path_matches(rel, include):
            continue
        if batch and size + len(entry) > 32 * 1024:
            yield batch
            batch = []
            size = 0
        batch.append("./-" if path == "-" else path)
        size += len(entry)


async def _grep_impl(payload: dict[str, Any]) -> _GrepResult:
    pattern = payload.get("pattern")
    if not isinstance(pattern, str) or not pattern:
        raise ToolCallError("grep", "pattern must be a non-empty string")
    target = _resolve_path(payload.get("path") if payload.get("path") is not None else ".", "grep", absolute=False)
    include = payload.get("include")
    if include is not None and (not isinstance(include, str) or not include):
        raise ToolCallError("grep", "include must be a non-empty glob string")
    scope = payload.get("scope", "normal")
    if scope not in ("normal", "all"):
        raise ToolCallError("grep", "scope must be 'normal' or 'all'")
    case_sensitive = payload.get("case_sensitive", True)
    fixed = payload.get("fixed_strings", False)
    if type(case_sensitive) is not bool or type(fixed) is not bool:
        raise ToolCallError("grep", "case_sensitive and fixed_strings must be bools")
    limit = payload.get("limit", _bt_attr("_GREP_SHOW", _GREP_SHOW))
    if type(limit) is not int or limit < 1:
        raise ToolCallError("grep", "limit must be a positive integer")
    max_bytes = _bt_attr("_GREP_MAX_BYTES", _GREP_MAX_BYTES)
    is_directory = target.is_dir()
    skipped = _skipped_dirs(target, include or "")
    errors: list[dict] = []
    matches: list[dict] = []

    def add(path: str, number: int, text: str, span: tuple[int, int] | None = None) -> bool:
        if len(matches) == limit:
            return False
        entry = {"path": path, "lineNumber": number, "line": text}
        if len(text) > _LINE_SHOW:
            kept_span = span if span is not None and span[1] > _LINE_SHOW else None
            matches.append(_SearchMatch(entry, span=kept_span))
        else:
            matches.append(_GrepMatch(entry))
        return True

    def python_search() -> bool:
        try:
            rx = re.compile(re.escape(pattern) if fixed else pattern, 0 if case_sensitive else re.IGNORECASE)
        except re.error as exc:
            raise ToolCallError("grep", f"Invalid regex: {exc}") from None
        normal = scope == "normal" and is_directory
        if normal and any((parent / marker).exists() for parent in target.resolve().parents
                          for marker in _GREP_IGNORE_MARKERS):
            raise ToolCallError("grep", _GREP_NEEDS_RG)
        files = _walk_files(target, skipped, errors, normal_fallback=normal) if is_directory else [target]
        retained_bytes = 0
        filter_noise = is_directory and scope == "normal" and include is None
        for path in files:
            if is_directory:
                if path.is_symlink() or (include and not _path_matches(path.relative_to(target), include)):
                    continue
                if filter_noise and _is_ignored_grep_file(path.name):
                    continue
            try:
                if not stat.S_ISREG(path.stat().st_mode):
                    continue
                with path.open("rb") as source:
                    if b"\x00" in source.read(4096):
                        continue
                    source.seek(0)
                    for number, raw in enumerate(source, 1):
                        line = raw.removesuffix(b"\n").removesuffix(b"\r").decode("utf-8", errors="replace")
                        if match := rx.search(line):
                            retained_bytes += len(raw) + len(os.fsencode(path))
                            span = match.span() if len(line) > _LINE_SHOW else None
                            if retained_bytes > max_bytes or not add(str(path), number, line, span):
                                return True
            except OSError as exc:
                errors.append({"path": str(path), "error": str(exc)})
        return False

    rg = _bt_attr("shutil", shutil).which("rg")
    if not rg:
        capped = await asyncio.to_thread(python_search)
    else:
        traversal = [rg, "--no-config"]
        if scope == "all":
            traversal.extend(["--hidden", "--no-ignore"])
        for directory in sorted(skipped):
            traversal.extend(["--glob", f"!**/{directory}"])
        if is_directory and scope == "normal" and include is None:
            for glob_pat in _IGNORED_GREP_GLOBS:
                traversal.extend(["--glob", f"!{glob_pat}"])
        search = ["--json", "--max-count", str(limit + 1)]
        if not case_sensitive:
            search.append("--ignore-case")
        if fixed:
            search.append("--fixed-strings")
        search.extend(["--", pattern])
        size = 0

        async def search_paths(command: list[str], *, check_binary: bool = False) -> bool:
            nonlocal size
            pending = defaultdict(list)
            async with _rg_output(command, errors) as output:
                while True:
                    try:
                        raw = await output.readline()
                    except ValueError:  # A single event exceeded the stream limit.
                        return True
                    if not raw:
                        return False
                    size += len(raw)
                    if size > max_bytes:
                        return True
                    event = json.loads(raw)
                    data = event["data"]
                    if event["type"] == "match":
                        path = str(Path(_rg_text(data["path"], path=True)))
                        line = _rg_text(data["lines"]).removesuffix("\n").removesuffix("\r")
                        span = _rg_match_span(data["lines"], data.get("submatches"), len(line)) if len(line) > _LINE_SHOW else None
                        if check_binary:
                            pending[path].append((data["line_number"], line, span))
                        elif not add(path, data["line_number"], line, span):
                            return True
                    elif check_binary and event["type"] == "end":
                        # Explicit paths can emit matches before rg flags the file as binary.
                        path = str(Path(_rg_text(data["path"], path=True)))
                        rows = pending.pop(path, ())
                        if data.get("binary_offset") is None:
                            for number, line, span in rows:
                                if not add(path, number, line, span):
                                    return True

        operand = "./-" if str(target) == "-" else str(target)
        if include and is_directory:
            # A positive rg --glob overrides ignore files. Filter the eligible names instead.
            capped = False
            async with _rg_output([*traversal, "--files", "--null", "--", operand], errors) as names:
                async for batch in _matching_file_batches(names, target, include):
                    if await search_paths([rg, "--no-config", *search, *batch], check_binary=True):
                        capped = True
                        break
        else:
            capped = await search_paths([*traversal, *search, operand])
    root = target if is_directory else target.parent
    return _GrepResult(root=str(root.absolute()), searchPath=str(root), matches=_NestedList(matches), total=len(matches),
                       outputCapped=capped, scope=scope, unreadable=_wrap_nested(errors), skippedDirectories=sorted(skipped))
