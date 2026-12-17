"""Code/document outlining and symbol-level reading for Python REPL cells."""

from __future__ import annotations

import ast
import asyncio
import json
import os
from pathlib import Path
import re
import tomllib
from typing import Any

from .builtin_search import _is_ignored_grep_file
from .builtin_tools import (
    ToolCallError,
    _MAX_READ_LIMIT,
    _glob_impl,
    _resolve_path,
    _wrap_nested,
)
from .file_guard import FileStampTracker
from .inspect_read import read_many
from .inspect_results import (
    _OutlineResult,
    _ReadSymbolResult,
    _coerce_paths,
    _display_path,
    _short_text,
    _short_val,
)

_MAX_OUTLINE_FILE_BYTES = 1024 * 1024
_OUTLINE_BINARY_EXTS = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp", ".tiff", ".svgz",
    ".pdf", ".zip", ".tar", ".gz", ".bz2", ".xz", ".7z", ".whl", ".jar",
    ".pyc", ".pyo", ".so", ".dylib", ".dll", ".exe", ".o", ".a",
    ".sqlite", ".sqlite3", ".db", ".bin", ".dat", ".wasm",
    ".woff", ".woff2", ".ttf", ".otf", ".eot",
    ".mp4", ".mov", ".avi", ".mkv", ".mp3", ".wav", ".flac", ".ogg",
})
_JS_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^(?:export\s+(?:default\s+)?)?(?:abstract\s+)?class\s+([A-Za-z_$][\w$]*)(?:\s+extends\s+([^\s{]+))?"),
    re.compile(r"^(?:export\s+(?:default\s+)?)?(?:async\s+)?function\*?\s+([A-Za-z_$][\w$]*\([^)]*\))"),
    re.compile(r"^(?:export\s+)?interface\s+([A-Za-z_$][\w$]*)"),
    re.compile(r"^(?:export\s+)?type\s+([A-Za-z_$][\w$]*)\s*="),
    re.compile(r"^(?:export\s+)?(?:const\s+)?enum\s+([A-Za-z_$][\w$]*)"),
    re.compile(
        r"^(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::[^=]+)?=\s*"
        r"(?:async\s+)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*(?::[^={]+?)?=>"
    ),
    re.compile(
        r"^(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::[^=]+)?=\s*(?:async\s+)?function\*?\s*\("
    ),
)
_SHELL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^(?:function\s+)?([A-Za-z_][\w-]*)\s*\(\)\s*\{"),
    re.compile(r"^function\s+([A-Za-z_][\w-]*)\s*\{"),
)
_CODE_PATTERNS: dict[str, tuple[re.Pattern[str], ...]] = {
    "js": _JS_PATTERNS,
    "vue": (
        re.compile(r"^<(template|script|style)(?:\s[^>]*)?>"),
        *_JS_PATTERNS,
    ),
    "go": (
        re.compile(r"^type\s+([A-Za-z_]\w*\s+(?:struct|interface))\b"),
        re.compile(r"^func\s+((?:\([^)]+\)\s*)?[A-Za-z_]\w*\([^)]*\))"),
    ),
    "rs": (
        re.compile(r"^(?:pub(?:\([^)]+\))?\s+)?(?:struct|enum|trait)\s+([A-Za-z_]\w*)"),
        re.compile(r"^impl(?:<[^>]+>)?\s+([A-Za-z_]\w*(?:\s+for\s+[A-Za-z_]\w*)?)"),
        re.compile(r"^(?:pub(?:\([^)]+\))?\s+)?(?:async\s+)?fn\s+([A-Za-z_]\w*\([^)]*\))"),
    ),
    "sh": _SHELL_PATTERNS,
    "fish": (
        re.compile(r"^function\s+([A-Za-z_][\w.-]*)"),
    ),
    "yaml": (
        re.compile(r"^([A-Za-z0-9_.-]+)\s*:"),
    ),
    "css": (
        re.compile(r"^(@(?:media|keyframes|layer|mixin|function|supports|container)\s+[^{;]+)"),
        re.compile(r"^((?:[.#:\[]|[a-zA-Z])[^{;/@]*?)\s*\{"),
    ),
    "jvm": (
        re.compile(
            r"^(?:(?:public|private|protected|internal|abstract|final|sealed|open|data|enum|static)\s+)*"
            r"(?:class|interface|enum|record|object)\s+([A-Za-z_]\w*)"
        ),
        re.compile(
            r"^(?:(?:public|private|internal|inline|suspend|override)\s+)*"
            r"fun\s+(?:<[^>]+>\s+)?([A-Za-z_][\w.]*\([^)]*\))"
        ),
    ),
    "swift": (
        re.compile(
            r"^(?:(?:public|private|fileprivate|internal|open|final)\s+)*"
            r"(?:class|struct|enum|protocol|actor|extension)\s+([A-Za-z_]\w*)"
        ),
        re.compile(
            r"^(?:(?:public|private|fileprivate|internal|open|static|class|async)\s+)*"
            r"func\s+([A-Za-z_]\w*\([^)]*\))"
        ),
    ),
}
_EXT_TO_LANG: dict[str, str] = {
    ".ts": "js", ".tsx": "js", ".js": "js", ".jsx": "js", ".mjs": "js", ".cjs": "js",
    ".vue": "vue",
    ".go": "go",
    ".rs": "rs",
    ".sh": "sh", ".bash": "sh", ".zsh": "sh",
    ".fish": "fish",
    ".yml": "yaml", ".yaml": "yaml",
    ".css": "css", ".scss": "css", ".less": "css",
    ".java": "jvm", ".kt": "jvm", ".kts": "jvm",
    ".swift": "swift",
}


def _py_arg_text(arg: ast.arg, default: ast.expr | None = None) -> str:
    if default is None:
        return arg.arg
    try:
        rendered = ast.unparse(default)
    except Exception:
        rendered = "..."
    if len(rendered) > 20 or "\n" in rendered:
        rendered = "..."
    return f"{arg.arg}={rendered}"


def _py_signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    args = node.args
    parts: list[str] = []
    pos_all = [*args.posonlyargs, *args.args]
    pad = len(pos_all) - len(args.defaults)
    for idx, arg in enumerate(pos_all):
        default = args.defaults[idx - pad] if idx >= pad else None
        parts.append(_py_arg_text(arg, default))
        if args.posonlyargs and idx == len(args.posonlyargs) - 1:
            parts.append("/")
    if args.vararg:
        parts.append(f"*{args.vararg.arg}")
    elif args.kwonlyargs:
        parts.append("*")
    for arg, default in zip(args.kwonlyargs, args.kw_defaults):
        parts.append(_py_arg_text(arg, default))
    if args.kwarg:
        parts.append(f"**{args.kwarg.arg}")
    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
    return f"{prefix} {node.name}({', '.join(parts)})"


def _py_start_line(node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    if node.decorator_list:
        return min(node.lineno, *(d.lineno for d in node.decorator_list))
    return node.lineno


def _outline_python(text: str, include_private: bool) -> list[dict[str, Any]]:
    tree = ast.parse(text)
    items: list[dict[str, Any]] = []
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            if not include_private and node.name.startswith("_"):
                continue
            bases = ", ".join(_short_text(ast.unparse(b), 32) for b in node.bases)
            sig = f"{node.name}({bases})" if bases else node.name
            doc = _short_text(ast.get_docstring(node) or "", 72)
            children: list[dict[str, Any]] = []
            for child in node.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if not include_private and child.name.startswith("_"):
                        continue
                    cdoc = _short_text(ast.get_docstring(child) or "", 64)
                    cstart = _py_start_line(child)
                    children.append({
                        "kind": "method",
                        "name": child.name,
                        "signature": _py_signature(child),
                        "line": cstart,
                        "endLine": child.end_lineno or child.lineno,
                        **({"doc": cdoc} if cdoc else {}),
                    })
            start = _py_start_line(node)
            items.append({
                "kind": "class",
                "name": node.name,
                "signature": sig,
                "line": start,
                "endLine": node.end_lineno or node.lineno,
                **({"doc": doc} if doc else {}),
                **({"children": children} if children else {}),
            })
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if not include_private and node.name.startswith("_"):
                continue
            doc = _short_text(ast.get_docstring(node) or "", 72)
            start = _py_start_line(node)
            items.append({
                "kind": "func",
                "name": node.name,
                "signature": _py_signature(node),
                "line": start,
                "endLine": node.end_lineno or node.lineno,
                **({"doc": doc} if doc else {}),
            })
    return items


def _outline_markdown(text: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    in_fence = False
    for lineno, line in enumerate(text.splitlines(), 1):
        stripped = line.lstrip()
        if stripped.startswith(("```", "~~~")):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        match = re.match(r"^(#{1,3})\s+(.+?)\s*#*$", line)
        if match:
            items.append({
                "kind": f"h{len(match[1])}",
                "name": _short_text(match[2], 80),
                "signature": f"{match[1]} {_short_text(match[2], 72)}",
                "line": lineno,
            })
    return items


def _json_key_spans(text: str) -> dict[str, tuple[int, int]]:
    dec = json.JSONDecoder()
    spans: dict[str, tuple[int, int]] = {}
    i, n = 0, len(text)
    line_no, counted_to = 1, 0
    while i < n and text[i].isspace():
        i += 1
    if i >= n or text[i] != "{":
        return spans
    i += 1
    while i < n:
        while i < n and (text[i].isspace() or text[i] == ","):
            i += 1
        if i >= n or text[i] == "}":
            break
        key_pos = i
        key, i = dec.raw_decode(text, i)
        while i < n and text[i].isspace():
            i += 1
        if i < n and text[i] == ":":
            i += 1
        while i < n and text[i].isspace():
            i += 1
        _, end = dec.raw_decode(text, i)
        line_no += text.count("\n", counted_to, key_pos)
        start_line = line_no
        line_no += text.count("\n", key_pos, end)
        counted_to = end
        if isinstance(key, str):
            spans[key] = (start_line, line_no)
        i = end
    return spans


def _advance_toml_state(line: str, ml: str | None, depth: int) -> tuple[str | None, int]:
    i, n, q = 0, len(line), None
    while i < n:
        ch = line[i]
        if ml is not None:
            if line.startswith(ml, i):
                ml = None
                i += 3
                continue
            if ml == '"""' and ch == "\\":
                i += 2
                continue
        elif q is not None:
            if ch == q:
                q = None
            elif q == '"' and ch == "\\":
                i += 2
                continue
        else:
            if ch == "#":
                break
            if line.startswith(('"""', "'''"), i):
                ml = line[i : i + 3]
                i += 3
                continue
            if ch in ('"', "'"):
                q = ch
            elif ch in ("[", "{"):
                depth += 1
            elif ch in ("]", "}") and depth > 0:
                depth -= 1
        i += 1
    return ml, depth


def _toml_key_lines(text: str) -> dict[str, int]:
    lines: dict[str, int] = {}
    in_table, ml, depth = False, None, 0
    for lineno, raw in enumerate(text.splitlines(), 1):
        if ml is None and depth == 0:
            s = raw.strip()
            if s and not s.startswith("#"):
                if m := re.match(r'^\[+\s*(?:"([^"]+)"|\'([^\']+)\'|([A-Za-z0-9_-]+))', s):
                    in_table = True
                    lines.setdefault(m[1] or m[2] or m[3], lineno)
                elif not in_table and (m := re.match(r'^(?:"([^"]+)"|\'([^\']+)\'|([A-Za-z0-9_-]+))\s*=', s)):
                    lines.setdefault(m[1] or m[2] or m[3], lineno)
        ml, depth = _advance_toml_state(raw, ml, depth)
    return lines


def _outline_structured(text: str, suffix: str) -> list[dict[str, Any]]:
    data = json.loads(text) if suffix == ".json" else tomllib.loads(text)
    if isinstance(data, dict):
        json_spans = _json_key_spans(text) if suffix == ".json" else {}
        toml_lines = _toml_key_lines(text) if suffix == ".toml" else {}
        items: list[dict[str, Any]] = []
        for key, val in data.items():
            tname = type(val).__name__
            detail = f"{tname}({len(val)})" if isinstance(val, (dict, list, tuple, str)) else _short_val(val, 24)
            if suffix == ".json":
                line, end_line = json_spans.get(str(key), (1, 1))
                items.append({"kind": "key", "name": str(key), "signature": f"{key}: {detail}", "line": line, "endLine": end_line})
            else:
                line = toml_lines.get(str(key), 1)
                items.append({"kind": "key", "name": str(key), "signature": f"{key}: {detail}", "line": line})
        return items
    if isinstance(data, list):
        return [{"kind": "root", "name": "root", "signature": f"list({len(data)})", "line": 1, "endLine": 1}]
    return [{"kind": "root", "name": "root", "signature": type(data).__name__, "line": 1, "endLine": 1}]


def _outline_regex(text: str, patterns: tuple[re.Pattern[str], ...], include_private: bool) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        if not line or line[0].isspace():
            continue
        for pat in patterns:
            match = pat.match(line)
            if match:
                sig = _short_text(match[1], 72)
                parts = sig.split("(", 1)[0].split()
                name = parts[-1] if parts else sig
                if not include_private and name.startswith("_"):
                    break
                items.append({"kind": "decl", "name": name, "signature": sig, "line": lineno})
                break
    return items


def _extract_outline_file(path: Path, include_private: bool) -> list[dict[str, Any]]:
    info = path.stat()
    if info.st_size > _MAX_OUTLINE_FILE_BYTES:
        raise ValueError(f"File exceeds outline limit ({_MAX_OUTLINE_FILE_BYTES} bytes)")
    raw = path.read_bytes()
    if b"\x00" in raw[:8192]:
        raise ValueError("Cannot outline binary file")
    text = raw.decode("utf-8")
    suffix = path.suffix.lower()
    if suffix in (".py", ".pyi"):
        return _outline_python(text, include_private)
    if suffix in (".md", ".markdown"):
        return _outline_markdown(text)
    if suffix in (".json", ".toml"):
        return _outline_structured(text, suffix)
    lang = _EXT_TO_LANG.get(suffix)
    if lang is not None:
        return _outline_regex(text, _CODE_PATTERNS[lang], include_private)
    return _outline_regex(text, (*_CODE_PATTERNS["js"], *_CODE_PATTERNS["sh"]), include_private)


def _is_skippable_outline_file(raw_path: str) -> bool:
    p = Path(raw_path)
    if p.suffix.lower() in _OUTLINE_BINARY_EXTS or _is_ignored_grep_file(p.name):
        return True
    try:
        if p.stat().st_size > _MAX_OUTLINE_FILE_BYTES:
            return True
        with p.open("rb") as src:
            if b"\x00" in src.read(512):
                return True
    except OSError:
        return False
    return False


async def outline(
    target: Any,
    *,
    include_private: bool = False,
    max_files: int = 100,
) -> _OutlineResult:
    """Extract compact AST/symbol/heading/key outlines for a file, directory, or glob/grep result."""
    if type(max_files) is not int or max_files < 1:
        raise ToolCallError("outline", "max_files must be a positive integer")
    root: str | None = None
    truncated = False
    if isinstance(target, (str, os.PathLike)):
        candidate = Path(os.fspath(target)).expanduser()
        if not candidate.exists():
            raise ToolCallError("outline", f"Path does not exist: {candidate}")
        if candidate.is_dir():
            glob_limit = max(max_files * 4, 400)
            globbed = await _glob_impl({"pattern": "**/*", "path": os.fspath(candidate), "limit": glob_limit})
            raw_paths = list(globbed["paths"])
            filtered = await asyncio.to_thread(lambda: [p for p in raw_paths if not _is_skippable_outline_file(p)])
            paths = filtered[:max_files]
            root = globbed.get("searchPath") or str(candidate)
            truncated = len(filtered) > max_files or bool(globbed.get("truncated"))
        else:
            paths = [os.fspath(candidate)]
    else:
        paths, root = _coerce_paths(target, "outline")
        if len(paths) > max_files:
            paths = paths[:max_files]
            truncated = True

    def _run() -> _OutlineResult:
        files: dict[str, list[dict[str, Any]]] = {}
        errors: dict[str, str] = {}
        total_symbols = 0
        for raw_path in paths:
            label = _display_path(raw_path, root)
            try:
                syms = _extract_outline_file(Path(raw_path), include_private)
            except Exception as exc:
                errors[label] = str(exc)
            else:
                files[label] = syms
                total_symbols += len(syms) + sum(len(s.get("children", ())) for s in syms)
        return _OutlineResult(
            files=_wrap_nested(files),
            errors=_wrap_nested(errors),
            totalFiles=len(files),
            totalSymbols=total_symbols,
            truncated=truncated,
        )

    return await asyncio.to_thread(_run)


def _flatten_outline(items: list[dict[str, Any]]) -> list[tuple[dict[str, Any], str | None]]:
    flat: list[tuple[dict[str, Any], str | None]] = []
    for sym in items:
        flat.append((sym, None))
        for child in sym.get("children", ()):
            flat.append((child, sym["name"]))
    return flat


async def read_symbol(
    path: Any,
    name: str,
    *,
    include_private: bool = True,
    max_lines: int = 200,
    file_guard: FileStampTracker | None = None,
) -> _ReadSymbolResult:
    """Outline a file, locate a symbol by name (or Class.method), and read its body slice."""
    if not isinstance(name, str) or not name.strip():
        raise ToolCallError("read_symbol", "name must be a non-empty string")
    if type(max_lines) is not int or max_lines < 1:
        raise ToolCallError("read_symbol", "max_lines must be a positive integer")
    capped_max = min(max_lines, _MAX_READ_LIMIT)
    raw_path = os.fspath(path) if isinstance(path, os.PathLike) else path
    target = _resolve_path(raw_path, "read_symbol", absolute=False)
    if not target.is_file():
        raise ToolCallError("read_symbol", f"Not a file: {target}")
    try:
        items = await asyncio.to_thread(_extract_outline_file, target, include_private)
    except (OSError, ValueError) as exc:
        raise ToolCallError("read_symbol", str(exc)) from None

    flat = _flatten_outline(items)
    exact: list[tuple[int, dict[str, Any], str | None]] = []
    suffix: list[tuple[int, dict[str, Any], str | None]] = []
    available: list[str] = []
    for idx, (sym, parent) in enumerate(flat):
        full = f"{parent}.{sym['name']}" if parent else sym["name"]
        available.append(full)
        if full == name or (parent is None and sym["name"] == name):
            exact.append((idx, sym, parent))
        elif parent is not None and sym["name"] == name:
            suffix.append((idx, sym, parent))

    matched = exact or suffix
    if not matched:
        preview = ", ".join(available[:15])
        more = f" (+{len(available) - 15} more)" if len(available) > 15 else ""
        raise ToolCallError(
            "read_symbol",
            f"Symbol {name!r} not found in {target}; available: {preview or '(none)'}{more}",
        )

    ranges: list[tuple[int, int]] = []
    matched_meta: list[dict[str, Any]] = []
    for idx, sym, parent in matched:
        start = sym["line"]
        end = sym.get("endLine")
        if end is None:
            next_line = None
            for next_sym, _ in flat[idx + 1:]:
                if next_sym["line"] > start:
                    next_line = next_sym["line"]
                    break
            end = (next_line - 1) if next_line is not None else (start + capped_max - 1)
        end = max(start, min(end, start + capped_max - 1))
        ranges.append((start, end))
        meta = dict(sym)
        meta.pop("children", None)
        if parent:
            meta["parent"] = parent
        meta["endLine"] = end
        matched_meta.append(meta)

    rm = await read_many({str(target): ranges}, file_guard=file_guard)
    if rm["errors"]:
        raise ToolCallError("read_symbol", next(iter(rm["errors"].values())))
    page = rm["files"][str(target)]
    return _ReadSymbolResult(
        path=str(target),
        symbol=name,
        symbols=_wrap_nested(matched_meta),
        lines=page["lines"],
        text=page["text"],
        totalLines=page["totalLines"],
    )
