"""Kernel-side bootstrap executed once per Python REPL kernel."""

from __future__ import annotations

import ast
import asyncio
from collections import Counter, OrderedDict, defaultdict, deque
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
import difflib
import inspect
import json
import linecache
import os
import re
import sys
import types
from pathlib import Path, PosixPath, PurePosixPath, PureWindowsPath, WindowsPath
from typing import Any
from uuid import UUID

from python_repl_core import _prime_seam, prelude, recovery_copies
from python_repl_core.packages import InstallResult as _InstallResult
# Saved AGY objects can still refer to these original module names.
from python_repl_core.recovery_copies import ReadCopyResult as _ReadCopyResult, SaveCopyResult as _SaveCopyResult
from python_repl_core.introspect import (
    SAFE_SCALAR_EXACT as _SAFE_SCALAR_EXACT,
    SAFE_SIZED_EXACT as _SAFE_SIZED_EXACT,
    _RE_PATTERN_TYPE,
    _SAFE_MAP_EXACT,
    _SAFE_PATH_EXACT,
    _SAFE_STDLIB_EXACT,
    format_signature as _format_signature,
    measure_size as _measure_size,
    safe_type_name as _safe_type_name,
)
from python_repl_core.preview import preview as _preview
from python_repl_core.skill_dependencies import prepare_skill_dependencies
from python_repl_core.skill_listing import SkillDoc as _SkillDoc
from python_repl_core.skills_runtime import _SkillsNamespace, install_skills_import_guard

from python_repl.workbench.builtin_tools import (
    BUILTIN_TOOL_NAMES, FileStampTracker, _NestedList, _RESULT_DICT_TYPES, _ReadLineList, _SEARCH_DICT_TYPES,
    _SearchList, _ToolResult, create_builtin_tools, edit_many_impl as _edit_many_impl,
    require_complete_stream,
)
from python_repl.workbench.inspect_tools import (
    INSPECT_RESULT_DICT_TYPES,
    outline as _outline_impl,
    profile as _profile_impl,
    read_many as _read_many_impl,
    read_symbol as _read_symbol_impl,
)

SKILL_RETRY_MIME = "application/vnd.python-repl.skill-retry+json"
REUSE_HINT_MIME = "application/vnd.python-repl.reuse-hint+json"
IMPORT_HINT_MIME = "application/vnd.python-repl.import-hint+json"
SUBPROCESS_HINT_MIME = "application/vnd.python-repl.subprocess-hint+json"
REREAD_HINT_MIME = "application/vnd.python-repl.reread-hint+json"
_IMPORT_MISSING = object()
_SUBPROCESS_SHELL_CALLS = frozenset({"run", "Popen", "check_output", "check_call", "call"})
SNAPSHOT_BUILTINS = BUILTIN_TOOL_NAMES | {"asyncio", "ToolCallError"}
_PATH_TYPE = type(Path())
_ORIGINAL_BINDINGS: dict[str, Any] = {}

_DEFAULT_PREVIEW_CHARS = 4000
_DEFAULT_PREVIEW_MAX_BYTES = 8 * 1024 - 512
_AGY_DISPLAY_BUDGET_CHARS = 7_500


def _reused_path(code: str, namespace: dict[str, Any], reported: set[str]) -> str | None:
    if "Path" not in code or namespace.get("Path") is not Path:
        return None
    rebound: set[str] = set()
    for node in ast.parse(code).body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                if alias.name == "*":
                    return None
                if (isinstance(node, ast.ImportFrom) and node.level == 0 and node.module == "pathlib"
                        and alias.name == "Path" and alias.asname is None):
                    continue
                rebound.add(alias.asname or alias.name.split(".")[0])
            continue
        match node:
            case ast.Assign(targets=[ast.Name(id=name)], value=ast.Call(
                func=ast.Name(id="Path"), args=[ast.Constant(value=str() as path)], keywords=[]
            )) if "Path" not in rebound:
                current = namespace.get(name)
                if (name not in rebound and name not in reported
                        and type(current) is _PATH_TYPE and current == Path(path)):
                    return name
                rebound.add(name)
            case _:
                break
    return None


def _skill_cli_name(import_name: str, skills_ns: Any) -> str:
    entries = getattr(skills_ns, "_entries", None)
    if isinstance(entries, dict):
        entry = entries.get(import_name)
        if isinstance(entry, dict) and isinstance(entry.get("name"), str) and entry["name"]:
            return entry["name"]
    return import_name.replace("_", "-")


def _skill_public_exports(mod: Any, root_key: str) -> list[str]:
    prefix = f"{root_key}."
    owned: list[str] = []
    fallback: list[str] = []
    for name in dir(mod):
        if name.startswith("_"):
            continue
        try:
            val = inspect.getattr_static(mod, name)
        except AttributeError:
            continue
        if not callable(val):
            continue
        val_mod = getattr(val, "__module__", "")
        if val_mod == root_key or val_mod.startswith(prefix):
            owned.append(name)
        elif val_mod not in ("typing", "pathlib", "builtins"):
            fallback.append(name)
    return sorted(owned or fallback)


def _safe_resolve_call(node: ast.AST, ns_locals: dict[str, Any], ns_globals: dict[str, Any], skills_ns: Any) -> Any:
    if isinstance(node, ast.Name):
        if node.id in ns_locals:
            return ns_locals[node.id]
        return ns_globals.get(node.id)
    if isinstance(node, ast.Attribute):
        parent = _safe_resolve_call(node.value, ns_locals, ns_globals, skills_ns)
        if parent is None:
            return None
        if parent is skills_ns:
            loaded = getattr(skills_ns, "_loaded", None)
            return loaded.get(node.attr) if isinstance(loaded, dict) else None
        if isinstance(parent, types.ModuleType):
            return parent.__dict__.get(node.attr)
        try:
            return inspect.getattr_static(parent, node.attr)
        except AttributeError:
            return None
    return None


def _skill_or_builtin_owner(fn: Any, skills_ns: Any, bindings: dict[str, Any]) -> tuple[str, str | None] | None:
    fn_name = getattr(fn, "__name__", None) or "call"
    loaded = getattr(skills_ns, "_loaded", None)
    fn_mod = getattr(fn, "__module__", "")
    if isinstance(loaded, dict) and fn_mod:
        for key in loaded:
            if fn_mod == key or fn_mod.startswith(f"{key}."):
                return (f"{key}.{fn_name}", _skill_cli_name(key, skills_ns))
    fn_func = getattr(fn, "__func__", None)
    for b_name, b_val in bindings.items():
        if fn is b_val:
            return (fn_name, None)
        if fn_func is not None and fn_func is getattr(b_val, "__func__", None):
            return (fn_name, None)
        if b_name == "repl" and fn_func is not None and inspect.getattr_static(type(b_val), fn_name, None) is fn_func:
            return (f"repl.{fn_name}", None)
    return None


def _type_error_signature_hint(exc: TypeError, evalue: str, skills_ns: Any, bindings: dict[str, Any]) -> str | None:
    if not re.search(r"got an unexpected keyword argument|missing \d+ required .*argument|takes \d+ positional argument", evalue):
        return None
    m_fn = re.match(r"^(?:\w+\.)?([A-Za-z_][A-Za-z0-9_]*)\(\)\s+", evalue)
    if not m_fn:
        return None
    fn_name = m_fn.group(1)
    tb = exc.__traceback__
    cell_tb = None
    last_tb = None
    while tb is not None:
        last_tb = tb
        if tb.tb_frame.f_code.co_filename.startswith("<cell-"):
            cell_tb = tb
        tb = tb.tb_next
    if cell_tb is None:
        return None
    direct_call = cell_tb.tb_next is None
    frame = cell_tb.tb_frame
    source = "".join(linecache.getlines(frame.f_code.co_filename))
    if not source:
        return None
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    lineno = cell_tb.tb_lineno
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if not (node.lineno <= lineno <= (getattr(node, "end_lineno", None) or node.lineno)):
            continue
        fn = _safe_resolve_call(node.func, frame.f_locals, frame.f_globals, skills_ns)
        if fn is None or not callable(fn) or getattr(fn, "__name__", None) != fn_name:
            continue
        owner = _skill_or_builtin_owner(fn, skills_ns, bindings)
        if owner is None:
            continue
        if not direct_call:
            # Allow wrapped skill/builtin helpers (e.g. functools.wraps forwarding) while ignoring deep internal errors.
            inner_code = last_tb.tb_frame.f_code if last_tb is not None else None
            wrapped = getattr(fn, "__wrapped__", None)
            if inner_code is not getattr(fn, "__code__", None) and inner_code is not getattr(wrapped, "__code__", None):
                continue
        display_name, cli_name = owner
        sig = _format_signature(display_name, fn)
        if not sig:
            continue
        suffix = f" — await skills.describe({cli_name!r}) for docs." if cli_name else ""
        return f"Signature: {sig}{suffix}"
    return None


def _attr_error_exports_hint(evalue: str, skills_ns: Any) -> str | None:
    m = re.match(r"^module '([^']+)' has no attribute '([^']+)'", evalue)
    if not m:
        return None
    mod_name, missing = m.group(1), m.group(2)
    loaded = getattr(skills_ns, "_loaded", None)
    if not isinstance(loaded, dict):
        return None
    root_key = next((k for k in loaded if mod_name == k or mod_name.startswith(f"{k}.")), None)
    if root_key is None:
        return None
    mod = sys.modules.get(mod_name) or loaded.get(root_key)
    if mod is None:
        return None
    exports = _skill_public_exports(mod, root_key)
    if not exports:
        return None
    close = difflib.get_close_matches(missing, exports, n=5, cutoff=0.35)
    cli_name = _skill_cli_name(root_key, skills_ns)
    shown = ", ".join(exports[:16]) + (f", +{len(exports) - 16} more" if len(exports) > 16 else "")
    prefix = f"Did you mean: {', '.join(close)}? " if close else ""
    return f"{prefix}Skill {cli_name!r} exports: {shown} (await skills.describe({cli_name!r}) for docs)."


def _shadowed_builtin_in_call(exc: BaseException) -> tuple[str, Any] | None:
    tb = exc.__traceback__
    cell_tb = None
    while tb is not None:
        if tb.tb_frame.f_code.co_filename.startswith("<cell-"):
            cell_tb = tb
        tb = tb.tb_next
    if cell_tb is None or cell_tb.tb_next is not None:
        return None
    frame = cell_tb.tb_frame
    source = "".join(linecache.getlines(frame.f_code.co_filename))
    if not source:
        return None
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    lineno = cell_tb.tb_lineno
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if not (node.lineno <= lineno <= (getattr(node, "end_lineno", None) or node.lineno)):
            continue
        target = node.func.value if isinstance(node.func, ast.Attribute) else node.func
        if not isinstance(target, ast.Name):
            continue
        name = target.id
        if name not in SNAPSHOT_BUILTINS and name != "repl":
            continue
        orig = _ORIGINAL_BINDINGS.get(name)
        if orig is None:
            continue
        val = frame.f_locals.get(name) if name in frame.f_locals else frame.f_globals.get(name)
        if val is not orig:
            return name, val
    return None


def _path_or_shadow_hint(exc: BaseException, evalue: str) -> str | None:
    if isinstance(exc, FileNotFoundError):
        filename = str(getattr(exc, "filename", "") or "")
        text = f"{filename}\n{evalue}"
        if "[REDACTED:" in text:
            return (
                "Path contains a host privacy placeholder ([REDACTED:...]); "
                "pass '~/...' to await read('~/...') or use Path('~/...').expanduser() instead."
            )
        if filename.startswith("~") or "'~/" in evalue:
            return "Path('~/...') does not expand '~' automatically; use await read('~/...') or Path('~/...').expanduser()."
    if isinstance(exc, (TypeError, AttributeError)):
        m_mod = re.search(r"module '([A-Za-z_][A-Za-z0-9_]*)'", evalue)
        if m_mod and m_mod.group(1) in SNAPSHOT_BUILTINS:
            name = m_mod.group(1)
            return (
                f"Built-in helper '{name}' appears shadowed by `import {name}`; "
                f"restore it with await repl.restore_binding({name!r}) or import the stdlib module under an alias."
            )
        if "not callable" in evalue or isinstance(exc, AttributeError):
            hit = _shadowed_builtin_in_call(exc)
            if hit is not None:
                name, val = hit
                if isinstance(val, types.ModuleType):
                    mod_name = getattr(val, "__name__", name)
                    return (
                        f"Built-in helper '{name}' was shadowed by module '{mod_name}'; "
                        f"restore it with await repl.restore_binding({name!r}) "
                        f"(use an alias like `import {mod_name} as _{mod_name}`)."
                    )
                return (
                    f"Built-in helper '{name}' was overwritten by a {type(val).__name__}; "
                    f"restore it with await repl.restore_binding({name!r})."
                )
    return None


def _install_skill_error_hint(skills_ns: Any, bindings: dict[str, Any]) -> None:
    def make_wrapper(orig_error_event: Any) -> Any:
        def error_event_with_hint(cell_id: str, exc: BaseException) -> dict[str, Any]:
            event = orig_error_event(cell_id, exc)
            try:
                evalue = str(event.get("evalue") or "")
                hint: str | None = None
                if isinstance(exc, TypeError):
                    hint = _type_error_signature_hint(exc, evalue, skills_ns, bindings)
                elif isinstance(exc, AttributeError):
                    hint = _attr_error_exports_hint(evalue, skills_ns)
                if not hint:
                    hint = _path_or_shadow_hint(exc, evalue)
                if hint:
                    tb_lines = event.get("traceback")
                    if isinstance(tb_lines, list):
                        tb_lines.append(hint + "\n")
            except Exception:
                pass
            return event

        return error_event_with_hint

    _prime_seam.wrap_error_event(make_wrapper, marker_attr="_agy_skill_error_hint")


def _walk_attr(obj: Any, parts: list[str]) -> Any:
    cur = obj
    for part in parts:
        cur = getattr(cur, part, _IMPORT_MISSING)
        if cur is _IMPORT_MISSING:
            return _IMPORT_MISSING
    return cur


def _top_level_rebound(node: ast.stmt) -> set[str]:
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return {node.name}
    names: set[str] = set()
    if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.Delete)):
        targets = node.targets if isinstance(node, (ast.Assign, ast.Delete)) else [node.target]
        for target in targets:
            for sub in ast.walk(target):
                if isinstance(sub, ast.Name) and isinstance(sub.ctx, (ast.Store, ast.Del)):
                    names.add(sub.id)
    return names


def _redundant_imports(code: str, namespace: dict[str, Any]) -> tuple[list[str], bool]:
    if "import" not in code:
        return [], False
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return [], False
    redundant: list[str] = []
    seen: set[str] = set()
    has_new = False
    rebound: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    bound = alias.asname
                    label = bound
                    mod = sys.modules.get(alias.name)
                    cur = namespace.get(bound, _IMPORT_MISSING)
                    is_dup = bound not in rebound and cur is not _IMPORT_MISSING and (
                        (mod is not None and cur is mod)
                        or prelude.is_preloaded(alias.name, cur)
                        or (alias.name in _ORIGINAL_BINDINGS and cur is _ORIGINAL_BINDINGS[alias.name])
                    )
                    rebound.add(bound)
                else:
                    parts = alias.name.split(".")
                    top = parts[0]
                    label = alias.name
                    top_val = namespace.get(top, _IMPORT_MISSING)
                    if len(parts) == 1:
                        mod = sys.modules.get(top)
                        is_dup = top not in rebound and top_val is not _IMPORT_MISSING and (
                            (mod is not None and top_val is mod)
                            or prelude.is_preloaded(top, top_val)
                            or (top in _ORIGINAL_BINDINGS and top_val is _ORIGINAL_BINDINGS[top])
                        )
                    else:
                        top_mod = sys.modules.get(top)
                        sub_mod = sys.modules.get(alias.name)
                        is_dup = (
                            top not in rebound
                            and top_mod is not None
                            and top_val is top_mod
                            and sub_mod is not None
                            and _walk_attr(top_val, parts[1:]) is sub_mod
                        )
                    rebound.add(top)
                if is_dup:
                    if label not in seen:
                        seen.add(label)
                        redundant.append(label)
                else:
                    has_new = True
        elif isinstance(node, ast.ImportFrom):
            if node.level != 0 or not node.module or node.module == "__future__":
                continue
            mod = sys.modules.get(node.module)
            for alias in node.names:
                if alias.name == "*":
                    has_new = True
                    continue
                bound = alias.asname or alias.name
                cur = namespace.get(bound, _IMPORT_MISSING)
                is_dup = bound not in rebound and cur is not _IMPORT_MISSING and (
                    (mod is not None and getattr(mod, alias.name, _IMPORT_MISSING) is cur)
                    or (prelude.NAMES.get(alias.name) == (node.module, alias.name) and prelude.is_preloaded(alias.name, cur))
                    or (alias.name == "ToolCallError" and node.module.endswith("builtin_results") and cur is _ORIGINAL_BINDINGS.get("ToolCallError"))
                )
                rebound.add(bound)
                if is_dup:
                    if bound not in seen:
                        seen.add(bound)
                        redundant.append(bound)
                else:
                    has_new = True
        else:
            rebound.update(_top_level_rebound(node))
    return redundant, has_new


def _install_import_hint(prime: Any, namespace: dict[str, Any]) -> None:
    def make_wrapper(compile_cell: Any) -> Any:
        def compile_cell_with_import_hint(code: str, filename: str) -> tuple[list[types.CodeType], bool]:
            compiled = compile_cell(code, filename)
            redundant, has_new = _redundant_imports(code, namespace)
            if redundant:
                prime.emit({IMPORT_HINT_MIME: {"names": redundant, "mixed": has_new}})
            return compiled

        return compile_cell_with_import_hint

    _prime_seam.wrap_compile_cell(make_wrapper, marker_attr="_agy_import_hint")


def _uses_subprocess_shell(code: str, namespace: dict[str, Any]) -> bool:
    if "subprocess" not in code and not any(n in code for n in _SUBPROCESS_SHELL_CALLS):
        return False
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return False
    sub_mod = sys.modules.get("subprocess")
    sub_aliases: set[str] = set()
    fn_aliases: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "subprocess":
                    sub_aliases.add(alias.asname or alias.name)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module == "subprocess":
            for alias in node.names:
                if alias.name in _SUBPROCESS_SHELL_CALLS:
                    fn_aliases.add(alias.asname or alias.name)
    if sub_mod is not None:
        for name, val in namespace.items():
            if val is sub_mod:
                sub_aliases.add(name)
            elif any(val is getattr(sub_mod, fn, _IMPORT_MISSING) for fn in _SUBPROCESS_SHELL_CALLS):
                fn_aliases.add(name)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr in _SUBPROCESS_SHELL_CALLS:
            if isinstance(func.value, ast.Name) and func.value.id in sub_aliases:
                return True
        elif isinstance(func, ast.Name) and func.id in fn_aliases:
            return True
    return False


def _install_subprocess_hint(prime: Any, namespace: dict[str, Any]) -> None:
    def make_wrapper(compile_cell: Any) -> Any:
        def compile_cell_with_subprocess_hint(code: str, filename: str) -> tuple[list[types.CodeType], bool]:
            compiled = compile_cell(code, filename)
            if _uses_subprocess_shell(code, namespace):
                prime.emit({SUBPROCESS_HINT_MIME: True})
            return compiled

        return compile_cell_with_subprocess_hint

    _prime_seam.wrap_compile_cell(make_wrapper, marker_attr="_agy_subprocess_hint")


def _file_stamp(path: Path) -> tuple[int, int, int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size, st.st_ino)


def _check_or_record_read(
    cache: dict[tuple[str, int | None, int | None], tuple[int, int, int]],
    raw_path: str,
    offset: int | None,
    limit: int | None,
) -> str | None:
    try:
        resolved = Path(raw_path).expanduser().resolve()
    except (OSError, ValueError):
        return None
    stamp = _file_stamp(resolved)
    if stamp is None:
        return None
    key = (str(resolved), offset, limit)
    prev = cache.get(key)
    if prev == stamp:
        return resolved.name
    cache[key] = stamp
    return None


def _literal_reread_name(
    code: str,
    cache: dict[tuple[str, int | None, int | None], tuple[int, int, int]],
) -> str | None:
    if "read_text" not in code and "read_bytes" not in code:
        return None
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return None
    repeated: str | None = None
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        for node in ast.walk(stmt):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in {"read_text", "read_bytes"}
                and isinstance(node.func.value, ast.Call)
                and isinstance(node.func.value.func, ast.Name) and node.func.value.func.id == "Path"
                and len(node.func.value.args) == 1
                and isinstance(node.func.value.args[0], ast.Constant)
                and isinstance(node.func.value.args[0].value, str)
            ):
                hit = _check_or_record_read(cache, node.func.value.args[0].value, None, None)
                if hit and repeated is None:
                    repeated = hit
    return repeated


def _install_reread_hint(prime: Any, cache: dict[tuple[str, int | None, int | None], tuple[int, int, int]]) -> None:
    def make_wrapper(compile_cell: Any) -> Any:
        def compile_cell_with_reread_hint(code: str, filename: str) -> tuple[list[types.CodeType], bool]:
            compiled = compile_cell(code, filename)
            name = _literal_reread_name(code, cache)
            if name is not None:
                prime.emit({REREAD_HINT_MIME: {"name": name}})
            return compiled

        return compile_cell_with_reread_hint

    _prime_seam.wrap_compile_cell(make_wrapper, marker_attr="_agy_reread_hint")


class _ReadHintProxy:
    def __init__(
        self,
        tool: Any,
        prime: Any,
        cache: dict[tuple[str, int | None, int | None], tuple[int, int, int]],
    ) -> None:
        self._tool = tool
        self._prime = prime
        self._cache = cache

    def __getattr__(self, name: str) -> Any:
        return getattr(self._tool, name)

    async def __call__(self, *args: Any, **kwargs: Any) -> Any:
        from python_repl.workbench.builtin_tools import _fold_arguments
        result = await self._tool(*args, **kwargs)
        try:
            payload = _fold_arguments("read", args, kwargs)
            raw_path = payload.get("file_path")
            if isinstance(raw_path, (str, Path)):
                offset = payload.get("offset", 1)
                limit = payload.get("limit", 2000)
                name = _check_or_record_read(self._cache, str(raw_path), offset, limit)
                if name is not None:
                    self._prime.emit({REREAD_HINT_MIME: {"name": name}})
        except Exception:
            pass
        return result


def _install_reuse_hint(prime: Any, namespace: dict[str, Any]) -> None:
    counts: dict[str, int] = {}

    def make_wrapper(compile_cell: Any) -> Any:
        def compile_cell_with_hint(code: str, filename: str) -> tuple[list[types.CodeType], bool]:
            compiled = compile_cell(code, filename)
            name = _reused_path(code, namespace, set())
            if name is not None:
                count = counts.get(name, 0) + 1
                counts[name] = count
                if count == 1 or (count - 1) % 5 == 0:
                    prime.emit({REUSE_HINT_MIME: f"`{name[:80]}` already held that path at cell entry. Use it directly in later cells."})
            return compiled

        return compile_cell_with_hint

    _prime_seam.wrap_compile_cell(make_wrapper, marker_attr="_agy_reuse_hint")


class _SnapshotSkipNames(set[str]):
    """Prime asks for names. Prelude and unmodified system bindings stay out of snapshots."""

    def __init__(self, fixed_names: set[str], namespace: dict[str, Any]) -> None:
        super().__init__(fixed_names)
        self.namespace = namespace

    def __contains__(self, name: object) -> bool:
        if super().__contains__(name) or prelude.is_preloaded(name, self.namespace.get(name)):
            return True
        return (
            isinstance(name, str)
            and name not in ("skills", "repl")
            and name in _ORIGINAL_BINDINGS
            and self.namespace.get(name) is _ORIGINAL_BINDINGS[name]
        )


class _PreviewResult(_ToolResult):
    __slots__ = ()

    def __await__(self):
        async def _identity() -> _PreviewResult:
            return self

        return _identity().__await__()

    def _render(self) -> str:
        state = "whole in-memory value"
        if self["truncated"]:
            state = f"in-memory preview limited by {', '.join(self['reasons'])}"
        if self.get("upstream_completeness") == "incomplete":
            state = f"{state} · incomplete search" if self["truncated"] else "all retained items · incomplete search"
        return f"── preview of {self['type']} · {state} (view of a dict) ──\n{self['text']}"


def _preview_wire_bytes(rendered: str) -> int:
    """Measure the exact display and JSON receipt UTF-8 byte footprint for a bare result."""
    # The serialized receipt includes the displayed text and its JSON escaping.
    frame = json.dumps({"status": "ok", "result": rendered}, ensure_ascii=False, indent=2)
    return len(frame.encode("utf-8", errors="replace"))


def _bound_preview_bytes(raw: dict[str, Any], *, max_bytes: int = _DEFAULT_PREVIEW_MAX_BYTES) -> _PreviewResult:
    result = _PreviewResult(raw)
    if _preview_wire_bytes(result._render()) <= max_bytes:
        return result
    text = result["text"]
    reasons = list(result["reasons"])
    if "bytes_limit" not in reasons:
        reasons.append("bytes_limit")
    result["reasons"] = reasons
    result["truncated"] = True

    result["text"] = "…"
    if _preview_wire_bytes(result._render()) > max_bytes:
        result["text"] = ""
        return result

    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        result["text"] = text[:mid] + "…"
        if _preview_wire_bytes(result._render()) <= max_bytes:
            lo = mid
        else:
            hi = mid - 1
    result["text"] = text[:lo] + "…"
    return result


class _HelperList(list[dict[str, str]]):
    def __await__(self):
        async def _identity() -> _HelperList:
            return self

        return _identity().__await__()

    def __repr__(self) -> str:
        if not self:
            return "User helper list (0) — use repl.helpers('_') for _private helpers or define functions with def."
        lines = [f"User helper list ({len(self)})"]
        for item in self[:20]:
            line = item["signature"]
            if item["doc"]:
                line += f"  {item['doc']}"
            lines.append(line if len(line) <= 240 else line[:239] + "…")
        if len(self) > 20:
            lines.append(f"{len(self) - 20} more. Filter with repl.helpers('name') (prefix '_' for private).")
        return "\n".join(lines)


class _VarList(list[str]):
    """User variable names list that keeps short lists plain and bounds count, length, and bytes on display."""

    __slots__ = ()
    _MAX_ITEMS = 20
    _MAX_NAME_CHARS = 80
    _MAX_DISPLAY_BYTES = 1536

    def __await__(self):
        async def _identity() -> _VarList:
            return self

        return _identity().__await__()

    def __repr__(self) -> str:
        total = list.__len__(self)
        if total == 0:
            return "[]"
        if total <= self._MAX_ITEMS and all(len(name) <= self._MAX_NAME_CHARS for name in self):
            raw = list.__repr__(self)
            if len(raw.encode("utf-8", errors="replace")) <= self._MAX_DISPLAY_BYTES:
                return raw

        shown: list[str] = []
        clipped = False
        used_bytes = 0
        for name in list.__getitem__(self, slice(self._MAX_ITEMS)):
            if len(name) > self._MAX_NAME_CHARS:
                token = repr(f"{name[: self._MAX_NAME_CHARS - 1]}…")
                clipped = True
            else:
                token = repr(name)
            step_bytes = len(token.encode("utf-8", errors="replace")) + (2 if shown else 0)
            if shown and used_bytes + step_bytes > self._MAX_DISPLAY_BYTES:
                break
            shown.append(token)
            used_bytes += step_bytes

        omitted = total - len(shown)
        if omitted == 0:
            return f"[{', '.join(shown)}] (long name(s) clipped; full names kept; filter with repl.vars('name'))"
        notes = [f"+{omitted} more"]
        if clipped:
            notes.append("long name(s) clipped; full names kept")
        notes.append("filter with repl.vars('name')")
        return f"[{', '.join(shown)}, … ({'; '.join(notes)})]"


class _SizeStr(str):
    """Size summary string supporting both sync return and `await repl.size(x)`."""

    __slots__ = ()

    def __await__(self):
        async def _identity() -> _SizeStr:
            return self

        return _identity().__await__()


class _SizeDict(dict):
    """Size details dict supporting both sync return and `await repl.size(x, details=True)`."""

    __slots__ = ()

    def __await__(self):
        async def _identity() -> _SizeDict:
            return self

        return _identity().__await__()


class _PruneResult(_ToolResult):
    """Prune summary supporting both sync return and `await repl.prune(...)`."""

    __slots__ = ()

    def __await__(self):
        async def _identity() -> _PruneResult:
            return self

        return _identity().__await__()

    def _render(self) -> str:
        removed = self["removed"]
        kept = self["kept"]
        missing = self.get("missing") or []
        if self.get("dry_run"):
            preview = ", ".join(removed[:10])
            if len(removed) > 10:
                preview += f" (+{len(removed) - 10} more)"
            line = f"would prune {len(removed)} vars" + (f": {preview}" if preview else "") + f" (remaining: {kept})"
        else:
            line = f"pruned {len(removed)} vars (remaining: {kept})"
        if missing:
            missing_preview = ", ".join(missing[:10])
            if len(missing) > 10:
                missing_preview += f" (+{len(missing) - 10} more)"
            line += f" · missing: {missing_preview}"
        return line


_LIST_TYPES: tuple[type[list], ...] = (_ReadLineList, _NestedList, _VarList, _HelperList)
_TOOL_DICT_TYPES: tuple[type[dict], ...] = (*_RESULT_DICT_TYPES, *INSPECT_RESULT_DICT_TYPES, _PreviewResult, _PruneResult)
_PREVIEW_DICT_TYPES: tuple[type[dict], ...] = (*_TOOL_DICT_TYPES, _InstallResult, _ReadCopyResult, _SaveCopyResult, _SizeDict, _SkillDoc)


class _HelpText(str):
    """Help string supporting both sync display and `await repl.help(...)`."""

    __slots__ = ()

    def __await__(self):
        async def _identity() -> _HelpText:
            return self

        return _identity().__await__()


_HELP_TOPICS: dict[str, str] = {
    "tools": (
        "Prebound async tools:\n"
        "  await read(path, offset=1, limit=2000) -> .lines, .text, .totalLines\n"
        "  await write(path, content) -> .path, .operation, .bytes, .lines\n"
        "  await edit(path, old_string, new_string, replace_all=False) or edits=[{'old_string': ..., 'new_string': ...}] -> .diff, .results\n"
        "  await bash(cmd, description=None, *, workdir=None, timeoutMs=None, env=None) -> .ok, .summary(), .errors(), .tail(), .exitCode, .stdout.text, .stderr.text\n"
        "  await glob(pattern, path=None, *, scope='normal', limit=1000) -> .paths, .iter_paths()\n"
        "  await grep(pattern, path=None, *, include=None, scope='normal', limit=250) -> .matches, .paths"
    ),
    "inspect": (
        "Inspection & high-density primitives:\n"
        "  repl.vars(query='') / repl.helpers(query='') / repl.preview(v) / repl.size(v, details=False)\n"
        "  repl.prune(*names, keep=None, prefix=None, dry_run=False) -> drop scratch or unlisted user variables\n"
        "  await repl.outline(target, include_private=False, max_files=100) -> AST/symbol/heading/key outline\n"
        "  await repl.read_symbol(path, name, include_private=True, max_lines=200) -> locate & read symbol body\n"
        "  await repl.read_many(paths_or_slices, offset=1, limit=200, concurrency=16) -> .files, .errors (paths, glob/grep, or {path: (start, end) | [(start, end), ...]})\n"
        "  await repl.edit_many(edits, best_effort=False) -> atomic multi-file pre-flight edit (.files, .errors, .diff)\n"
        "  repl.profile(value, max_cols=30, top_k=5) -> schema, nulls, min/median/max, top values"
    ),
    "recovery": (
        "Snapshot & recovery:\n"
        "  kernel_state actions: list, vars, history, snapshot, restore, restart, reset\n"
        "  Partial restore protects the prior snapshot; pass live names to await repl.save_copy('x', 'y'),\n"
        "  then await repl.list_copies() and await repl.read_copy(copy_id) (cp.value('x')).\n"
        "  Restore shadowed built-ins with await repl.restore_binding('name')."
    ),
    "skills": (
        "Python skills:\n"
        "  await skills.list() -> discovered skills and status\n"
        "  await skills.describe('name') -> skill documentation\n"
        "  await skills.ensure('name') / await skills.retry('name') -> recheck dependencies and bind\n"
        "  await skills.reload('name') -> reload edited skill source without restarting the kernel\n"
        "  If ensure reports restart_required, call kernel_state(action='restart')."
    ),
    "install": (
        "Packages & bash verification:\n"
        "  await repl.install('pkg1', 'pkg2') -> install persistently into plugin venv (call kernel_state(action='restart') if stale is non-empty)\n"
        "  await repl.require_complete(bash_res, stream='stdout', check_exit=True) -> verified complete stream"
    ),
}


def _launcher_environment() -> tuple[Path | None, str | None]:
    data = os.environ.get("PLUGIN_DATA")
    constraints = (os.environ.get("PYTHON_REPL_CONSTRAINTS") or os.environ.get("AGY_PYTHON_REPL_CONSTRAINTS"))
    if (data and constraints and constraints.strip() and sys.prefix != sys.base_prefix
            and Path(sys.prefix).resolve() == (Path(data) / "venv").resolve()):
        return Path(sys.prefix), constraints
    return None, None


def _restart_step(kernel: str | None = None) -> dict[str, Any]:
    arguments = {"action": "restart"}
    if kernel is not None:
        arguments["kernel"] = kernel
    return {
        "tool": "kernel_state", "arguments": arguments,
        "instruction": 'Use the kernel_state tool with action="restart" for this kernel to load the updated modules.',
    }


class _ReplHelper:
    """Kernel inspection, helper listing, package installation and recovery copies.

    Sync or await: vars, preview, helpers, size, help, profile, prune.
    Async (use await): read_many, read_symbol, edit_many, outline, require_complete, install, restore_binding,
    save_copy, list_copies, read_copy.
    """

    def __init__(
        self,
        *,
        kernel: str,
        copy_session: str | None = None,
        file_guard: FileStampTracker | None = None,
    ) -> None:
        self._kernel = kernel
        self._copy_session = copy_session
        self._file_guard = file_guard

    def __repr__(self) -> str:
        return (
            "<repl: sync/await vars(query='') preview(value) helpers(query='') size(value, details=False) "
            "help(topic='') profile(value) prune(*names, keep=None, prefix=None); "
            "await read_many(paths) read_symbol(path, name) edit_many(edits) outline(target) require_complete(receipt) "
            "install(*specs) restore_binding(name) save_copy(*variable_names) list_copies() read_copy(copy_id)>"
        )

    async def save_copy(self, *variable_names: str) -> dict:
        """Save named live variables in a separate copy. Pass existing variable names and read copy_id from the receipt."""
        return recovery_copies.save(self._copy_session, variable_names)

    async def list_copies(self) -> list[str]:
        """List the IDs of completed copies for this kernel."""
        return recovery_copies.list_copies(self._copy_session)

    async def read_copy(self, copy_id: str) -> dict:
        """Read a copy. cp.value(name) retrieves one saved variable. cp['values'], cp['failed'] and cp['skipped'] describe the full result."""
        return recovery_copies.read(self._copy_session, copy_id)

    def preview(self, value: Any, *, chars: int = 4000, items: int = 20, depth: int = 8) -> dict[str, Any]:
        """Sync or await: return a bounded preview dict ({text, truncated, reasons, ...}) without expanding large values."""
        raw = _preview(
            value, chars=chars, items=items, depth=depth,
            _list_view=(_SearchList, _SearchList._incomplete),
            _list_types=_LIST_TYPES,
            _dict_types=_PREVIEW_DICT_TYPES,
            _search_dict_types=_SEARCH_DICT_TYPES,
        )
        if chars <= _DEFAULT_PREVIEW_CHARS:
            return _bound_preview_bytes(raw)
        return _PreviewResult(raw)

    async def require_complete(self, receipt: Any, stream: str = "stdout", *, check_exit: bool = True) -> str:
        """Return verified complete output for a bash receipt stream, reading verified spill captures when truncated."""
        return await require_complete_stream(receipt, stream, check_exit=check_exit)

    def helpers(self, query: str = "") -> list[dict[str, str]]:
        """Sync or await: list user functions and classes in __main__ by name. Start query with '_' to include private helpers."""
        ns = sys.modules["__main__"].__dict__
        items = _HelperList()
        needle = query.lower()
        for name in sorted(ns):
            if needle not in name.lower() or name.startswith("__") or (name.startswith("_") and not query.startswith("_")):
                continue
            value = ns[name]
            if value is _ORIGINAL_BINDINGS.get(name) or prelude.is_preloaded(name, value):
                continue
            if type(value) is not types.FunctionType and not issubclass(type(value), type):
                continue
            if getattr(value, "__module__", "__main__") != "__main__":
                continue
            signature = _format_signature(name, value, default_mode="ellipsis") or f"{name}(...)"
            doc = (inspect.getdoc(value) or "").partition("\n")[0]
            items.append({"name": name, "signature": signature, "doc": doc})
        return items

    def size(
        self,
        value: Any,
        *,
        budget: int = _AGY_DISPLAY_BUDGET_CHARS,
        details: bool = False,
    ) -> str | dict[str, Any]:
        """Sync or await: describe type and container length in O(1) without running hooks.

        Pass `details=True` for bounded display character count and budget status
        (`type`, `length`, `chars`, `over_budget`, `budget`, `status`, `advice`).
        """
        if details:
            return _SizeDict(_measure_size(
                value,
                budget,
                list_view=(_SearchList, _SearchList._incomplete),
                list_types=_LIST_TYPES,
                dict_types=_TOOL_DICT_TYPES,
            ))
        cls = type(value)
        type_name = _safe_type_name(value)
        if cls is _SearchList:
            suffix = " (retained items, incomplete search)" if value._incomplete is True else ""
            return _SizeStr(f"{type_name}, len={list.__len__(value)}{suffix}")
        if any(cls is candidate for candidate in _LIST_TYPES):
            return _SizeStr(f"{type_name}, len={list.__len__(value)}")
        if any(cls is candidate for candidate in _PREVIEW_DICT_TYPES):
            return _SizeStr(f"{type_name}, len={dict.__len__(value)}")
        if any(cls is candidate for candidate in _SAFE_MAP_EXACT):
            return _SizeStr(f"{type_name}, len={dict.__len__(value)}")
        if cls is deque:
            return _SizeStr(f"{type_name}, len={deque.__len__(value)}")
        if any(cls is candidate for candidate in _SAFE_SIZED_EXACT):
            return _SizeStr(f"{type_name}, len={len(value)}")
        if any(cls is candidate for candidate in _SAFE_SCALAR_EXACT):
            if cls is int and value.bit_length() > 4096:
                return _SizeStr(f"{type_name} (size unknown)")
            rendered = repr(value)
            return _SizeStr(f"{type_name}={rendered}" if len(rendered) <= 80 else f"{type_name} ({len(rendered)} chars)")
        if any(cls is candidate for candidate in _SAFE_PATH_EXACT):
            rendered = cls.__repr__(value)
            return _SizeStr(rendered if len(rendered) <= 80 else f"{type_name} ({len(cls.__str__(value))} chars)")
        if any(cls is candidate for candidate in _SAFE_STDLIB_EXACT):
            rendered = cls.__repr__(value)
            return _SizeStr(rendered if len(rendered) <= 80 else f"{type_name} ({len(rendered)} chars)")
        if cls is _RE_PATTERN_TYPE:
            rendered = cls.__repr__(value)
            return _SizeStr(rendered if len(rendered) <= 80 else f"{type_name} ({len(value.pattern)} chars)")
        np_mod = sys.modules.get("numpy")
        if np_mod is not None and cls is getattr(np_mod, "ndarray", None):
            return _SizeStr(f"ndarray, shape={cls.shape.__get__(value)}, dtype={cls.dtype.__get__(value)}")
        pd_mod = sys.modules.get("pandas")
        if pd_mod is not None:
            if cls is getattr(pd_mod, "DataFrame", None):
                return _SizeStr(f"DataFrame, shape={value.shape}")
            if cls is getattr(pd_mod, "Series", None):
                return _SizeStr(f"Series, len={len(value)}, dtype={value.dtype}")
        return _SizeStr(type_name)

    async def restore_binding(self, name: str) -> dict[str, Any]:
        """Restore a shadowed built-in helper or capability namespace."""
        if name not in _ORIGINAL_BINDINGS:
            raise KeyError(f"Unknown built-in binding: {name!r}")
        sys.modules["__main__"].__dict__[name] = _ORIGINAL_BINDINGS[name]
        return {"restored": name}

    async def install(self, *specs: str, upgrade: bool = False, timeout: float | None = 900) -> _InstallResult:
        """Install analysis libraries in the plugin environment and refresh the running kernel."""
        from python_repl_core import packages

        environment, constraints = _launcher_environment()
        if environment is None:
            raise RuntimeError("repl.install requires the workbench launcher and its PLUGIN_DATA/venv environment")
        result = await packages.install(list(specs), upgrade=upgrade, timeout=timeout, constraints=constraints)
        if result["stale"]:
            result["next_step"] = _restart_step(self._kernel)
        return result

    def vars(self, query: str = "") -> list[str]:
        """Synchronous (no await): find user-defined names containing query without displaying values (await also works)."""
        return _VarList(name for name in _prime_seam.list_user_names(vars(sys.modules["__main__"])) if query in name)

    def prune(
        self,
        *names: str,
        keep: Any = None,
        prefix: str | None = None,
        dry_run: bool = False,
    ) -> _PruneResult:
        """Sync or await: drop scratch (`_` prefix by default), prefixed, explicit, or unlisted user variables."""
        for name in names:
            if not isinstance(name, str):
                raise TypeError(f"prune variable names must be strings, got {type(name).__name__}")
        if prefix is not None and not isinstance(prefix, str):
            raise TypeError(f"prefix must be str or None, got {type(prefix).__name__}")
        if keep is None:
            keep_set: set[str] = set()
        elif isinstance(keep, str):
            keep_set = {keep}
        else:
            keep_list = list(keep)
            for item in keep_list:
                if not isinstance(item, str):
                    raise TypeError(f"keep names must be strings, got {type(item).__name__}")
            keep_set = set(keep_list)

        ns = vars(sys.modules["__main__"])
        user_names = _prime_seam.list_user_names(ns)
        user_set = set(user_names)

        if names:
            ordered = list(dict.fromkeys(names))
            removed = [n for n in ordered if n in user_set and n not in keep_set]
            missing = [n for n in ordered if n not in user_set]
        elif prefix is not None:
            removed = [
                n for n in user_names
                if n.startswith(prefix) and n != "_" and n not in keep_set and n not in BUILTIN_TOOL_NAMES
            ]
            missing = []
        elif keep is not None:
            removed = [
                n for n in user_names
                if n != "_" and n not in keep_set and n not in BUILTIN_TOOL_NAMES
            ]
            missing = []
        else:
            removed = [
                n for n in user_names
                if n.startswith("_") and not n.startswith("__") and n != "_" and n not in BUILTIN_TOOL_NAMES
            ]
            missing = []

        if not dry_run:
            for name in removed:
                ns.pop(name, None)

        return _PruneResult({
            "removed": removed,
            "kept": len(user_names) - len(removed),
            "missing": missing,
            "dry_run": bool(dry_run),
        })

    async def read_many(
        self,
        paths: Any,
        *,
        offset: int = 1,
        limit: int = 200,
        concurrency: int = 16,
        max_files: int = 200,
    ) -> dict[str, Any]:
        """Async (await): read multiple files concurrently; returns .files dict ({path: result}). Accepts paths, glob/grep result, or {path: (start, end)} with inclusive line numbers."""
        return await _read_many_impl(
            paths,
            offset=offset,
            limit=limit,
            concurrency=concurrency,
            max_files=max_files,
            file_guard=self._file_guard,
        )

    async def edit_many(
        self,
        edits: Any,
        *,
        best_effort: bool = False,
        force: bool = False,
    ) -> dict[str, Any]:
        """Async (await): validate and apply multi-file edits atomically (all-or-nothing unless best_effort=True)."""
        return await _edit_many_impl(
            edits,
            best_effort=best_effort,
            force=force,
            file_guard=self._file_guard,
        )

    async def outline(
        self,
        target: Any,
        *,
        include_private: bool = False,
        max_files: int = 100,
    ) -> dict[str, Any]:
        """Async (await): extract compact AST/symbol/heading/key outlines for a file, directory, or glob/grep result."""
        return await _outline_impl(target, include_private=include_private, max_files=max_files)

    async def read_symbol(
        self,
        path: Any,
        name: str,
        *,
        include_private: bool = True,
        max_lines: int = 200,
    ) -> dict[str, Any]:
        """Async (await): locate a symbol via outline and read its body slice."""
        return await _read_symbol_impl(
            path,
            name,
            include_private=include_private,
            max_lines=max_lines,
            file_guard=self._file_guard,
        )

    def profile(
        self,
        value: Any,
        *,
        max_cols: int = 30,
        top_k: int = 5,
    ) -> dict[str, Any]:
        """Sync or await: summarize schema, nulls, types, numeric range, and top values."""
        return _profile_impl(value, max_cols=max_cols, top_k=top_k)

    def help(self, topic: str = "") -> _HelpText:
        """Sync or await: show concise usage notes for topics ('tools', 'inspect', 'recovery', 'skills', 'install')."""
        key = topic.strip().lower()
        if not key:
            return _HelpText(
                "repl.help(topic) topics: tools, inspect, recovery, skills, install.\n"
                + "\n\n".join(_HELP_TOPICS[name] for name in ("tools", "inspect"))
            )
        if key not in _HELP_TOPICS:
            raise KeyError(f"Unknown help topic {topic!r}; choose from {', '.join(_HELP_TOPICS)}")
        return _HelpText(_HELP_TOPICS[key])


def _report_skill_retry(name: str, error: str | None) -> None:
    from rlm import repl as prime

    prime.emit({SKILL_RETRY_MIME: {"import_name": name, "error": error[:1024] if error else None}})


def install_antigravity_surface(
    skill_entries: list[dict[str, Any]], *, kernel: str, copy_session: str | None = None,
    capture_dir: str | None = None,
) -> int:
    """Bind the cell surface and return the number of selected skills to prepare."""
    import dill._dill as dill_impl
    from rlm import repl as prime
    from python_repl_core.snapshot_names import install_snapshot_names

    install_snapshot_names(dill_impl, legacy_underscore_aliases=False, copy_session=copy_session)
    ns = sys.modules["__main__"].__dict__
    environment, constraints = _launcher_environment()

    async def prepare_skill(directory: Path) -> dict[str, Any]:
        result = await prepare_skill_dependencies(directory, environment=environment, constraints=constraints)
        if result["status"] == "restart_required":
            step = _restart_step(kernel)
            result["next_step"] = step
            result["reason"] += " " + step["instruction"]
        elif result["status"] == "failed" and environment is None:
            result["reason"] += " Automatic installation requires the Python REPL launcher and its PLUGIN_DATA/venv."
        return result

    skills_ns = _SkillsNamespace(on_retry=_report_skill_retry, prepare_dependencies=prepare_skill)
    selected = skills_ns._register_all(skill_entries)
    install_skills_import_guard(ns, skills_ns)

    file_guard = FileStampTracker()
    tools_surface = create_builtin_tools(
        capture_dir=Path(capture_dir) if capture_dir else None,
        skills_ns=skills_ns,
        file_guard=file_guard,
    )
    bindings: dict[str, Any] = {
        "skills": skills_ns,
        "repl": _ReplHelper(kernel=kernel, copy_session=copy_session, file_guard=file_guard),
        "asyncio": asyncio,
        **tools_surface,
    }
    read_cache: dict[tuple[str, int | None, int | None], tuple[int, int, int]] = {}
    if "read" in bindings:
        bindings["read"] = _ReadHintProxy(bindings["read"], prime, read_cache)
    _ORIGINAL_BINDINGS.clear()
    _ORIGINAL_BINDINGS.update(bindings)
    ns.update(bindings)
    prelude.install(ns)
    _install_reuse_hint(prime, ns)
    _install_import_hint(prime, ns)
    _install_subprocess_hint(prime, ns)
    _install_reread_hint(prime, read_cache)
    _install_skill_error_hint(skills_ns, bindings)
    fixed_names = _prime_seam.get_always_skip().difference(SNAPSHOT_BUILTINS) | {"skills", "repl"}
    _prime_seam.set_always_skip(_SnapshotSkipNames(fixed_names, ns))
    # Old snapshots may contain user functions with names that later became built-ins.
    _prime_seam.update_restore_skip({"skills", "repl"})

    return selected
