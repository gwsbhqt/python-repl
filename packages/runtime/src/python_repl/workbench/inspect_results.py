"""Result classes and path formatting helpers for inspection primitives."""

from __future__ import annotations

from collections.abc import Iterable
import os
from pathlib import Path
from typing import Any

from .builtin_tools import (
    ToolCallError,
    _GlobResult,
    _GrepResult,
    _LINE_SHOW,
    _NestedResult,
    _ToolResult,
    _clip_line,
)


def _short_text(text: str, limit: int = 80) -> str:
    clean = " ".join(text.split())
    return clean if len(clean) <= limit else clean[: limit - 1] + "…"


def _short_val(value: Any, limit: int = 40) -> str:
    try:
        rendered = repr(value)
    except Exception:
        rendered = f"<{type(value).__name__}>"
    return rendered if len(rendered) <= limit else rendered[: limit - 1] + "…"


def _coerce_paths(target: Any, tool_name: str) -> tuple[list[str], str | None]:
    if isinstance(target, (str, os.PathLike)):
        return [os.fspath(target)], None
    if isinstance(target, _GlobResult):
        return [os.fspath(p) for p in target["paths"]], target.get("searchPath") or target.get("root")
    if isinstance(target, _GrepResult):
        return [os.fspath(p) for p in target.paths], target.get("searchPath") or target.get("root")
    if isinstance(target, dict):
        if isinstance(target.get("paths"), list):
            return [os.fspath(p) for p in target["paths"]], target.get("searchPath") or target.get("root")
        if isinstance(target.get("matches"), list):
            seen = list(dict.fromkeys(m["path"] for m in target["matches"] if isinstance(m, dict) and "path" in m))
            return [os.fspath(p) for p in seen], target.get("searchPath") or target.get("root")
    if isinstance(target, Iterable) and not isinstance(target, (bytes, bytearray)):
        return [os.fspath(p) for p in target], None
    raise ToolCallError(tool_name, "Expected a path, glob/grep result, or iterable of paths")


def _display_path(raw: str, root: str | None) -> str:
    if root:
        try:
            rel = Path(raw).relative_to(root)
            if ".." not in rel.parts:
                return str(rel)
        except ValueError:
            try:
                rel = Path(raw).resolve().relative_to(Path(root).resolve())
                if ".." not in rel.parts:
                    return str(rel)
            except ValueError:
                pass
    return raw


class _ReadManyFiles(_NestedResult):
    __slots__ = ()

    def __getattr__(self, name: str) -> Any:
        if not name.startswith("_") and name not in self and name in ("lines", "text", "totalLines"):
            raise AttributeError(
                f"read_many().files is a {{path: read_result}} dict, not a single read result; "
                f"access r.files[path].{name} or iterate r.files.items()"
            )
        return super().__getattr__(name)


class _ReadManyResult(_ToolResult):
    __slots__ = ()

    def __missing__(self, key: Any) -> Any:
        if isinstance(key, str) and (key in self.get("files", {}) or key in self.get("errors", {}) or "/" in key):
            raise KeyError(
                f"{key!r} is not a top-level key of read_many(); access r.files[{key!r}] "
                "(top-level keys: 'files', 'errors', 'totalFiles', 'totalLines', 'totalBytes')"
            )
        return super().__missing__(key)

    def __getattr__(self, name: str) -> Any:
        if not name.startswith("_") and name not in self and name in ("lines", "text"):
            raise AttributeError(
                f"{name!r} is not a top-level attribute of read_many(); access r.files[path].{name}"
            )
        return super().__getattr__(name)

    def _render(self) -> str:
        files = self["files"]
        errors = self["errors"]
        total_bytes = self["totalBytes"]
        kb = total_bytes / 1024.0
        lines = [
            f"── read_many · {self['totalFiles']} files · {self['totalLines']} lines · "
            f"{kb:.1f} KB · {len(errors)} errors (view of a dict) ──"
        ]
        for index, (path, page) in enumerate(files.items()):
            if index >= 50:
                lines.append(f"  … {len(files) - 50} more in r.files")
                break
            lines.append(f"  {path}: {len(page['lines'])}/{page['totalLines']} lines ({len(page.text)} chars)")
        if total_bytes > 256 * 1024 or len(files) > 50:
            lines.append("  (large batch; prefer read_many({path: (start, end)}) or read_symbol(...) for targeted slices)")
        for index, (path, message) in enumerate(errors.items()):
            if index >= 10:
                lines.append(f"  … {len(errors) - 10} more in r.errors")
                break
            lines.append(f"  error {path}: {_short_text(message, 120)}")
        return "\n".join(lines)


class _ReadSymbolResult(_ToolResult):
    __slots__ = ()

    def _render(self) -> str:
        syms = self["symbols"]
        lines = self["lines"]
        header = (
            f"── read_symbol · {self['path']} · {len(syms)} match(es) · "
            f"{len(lines)}/{self['totalLines']} lines (view of a dict) ──"
        )
        out = [header]
        for entry in lines[:120]:
            out.append(f"  L{entry['number']}: {_clip_line(entry['text'])}")
        if len(lines) > 120:
            out.append(f"  … +{len(lines) - 120} more lines in r.text")
        return "\n".join(out)


class _OutlineResult(_ToolResult):
    __slots__ = ()

    def _render(self) -> str:
        files = self["files"]
        errors = self["errors"]
        trunc = " · truncated" if self.get("truncated") else ""
        lines = [
            f"── outline · {self['totalFiles']} files · {self['totalSymbols']} symbols{trunc} (view of a dict) ──"
        ]
        shown_lines = 0
        for file_idx, (path, symbols) in enumerate(files.items()):
            if file_idx >= 60 or shown_lines >= 220:
                lines.append(f"  … {len(files) - file_idx} more files in r.files")
                break
            if not symbols and len(files) > 1:
                continue
            lines.append(f"{path}:" if symbols else f"{path}: (no top-level symbols)")
            shown_lines += 1
            for sym in symbols:
                if shown_lines >= 220:
                    lines.append("  … output capped; inspect r.files for remaining symbols")
                    break
                span = f"L{sym['line']}-L{sym['endLine']}" if sym.get("endLine", sym["line"]) > sym["line"] else f"L{sym['line']}"
                doc = f"  # {_short_text(sym['doc'], 80)}" if sym.get("doc") else ""
                sig = _short_text(sym["signature"], _LINE_SHOW)
                lines.append(f"  {span} {sym['kind']} {sig}{doc}")
                shown_lines += 1
                for child in sym.get("children", ()):
                    if shown_lines >= 220:
                        break
                    cspan = f"L{child['line']}-L{child['endLine']}" if child.get("endLine", child["line"]) > child["line"] else f"L{child['line']}"
                    cdoc = f"  # {_short_text(child['doc'], 80)}" if child.get("doc") else ""
                    csig = _short_text(child["signature"], _LINE_SHOW)
                    lines.append(f"    {cspan} {csig}{cdoc}")
                    shown_lines += 1
        for index, (path, message) in enumerate(errors.items()):
            if index >= 10:
                lines.append(f"  … {len(errors) - 10} more in r.errors")
                break
            lines.append(f"  error {path}: {_short_text(message, 120)}")
        return "\n".join(lines)


class _ProfileResult(_ToolResult):
    __slots__ = ()

    def __await__(self):
        async def _identity() -> _ProfileResult:
            return self

        return _identity().__await__()

    def _render(self) -> str:
        kind = self["kind"]
        if kind in ("table", "dataframe"):
            shape_str = f"{self['rows']} rows × {self['totalColumns']} cols"
            if self.get("truncatedColumns"):
                shape_str += f" (showing {len(self['columns'])})"
            lines = [f"── profile · {kind} · {shape_str} (view of a dict) ──"]
            for col in self["columns"]:
                types = "/".join(f"{t}:{c}" for t, c in col["types"].items())
                parts = [f"  {col['name']} [{types}]", f"nulls={col['nulls']}", f"distinct={col['distinct']}"]
                if "min" in col:
                    parts.append(f"range=[{col['min']} .. {col['median']} .. {col['max']}]")
                elif col.get("top"):
                    top_str = ", ".join(f"{item['value']}({item['count']})" for item in col["top"][:3])
                    parts.append(f"top=[{top_str}]")
                lines.append(" · ".join(parts))
            return "\n".join(lines)

        if kind == "dict":
            lines = [f"── profile · dict · {self['count']} keys (view of a dict) ──"]
            if self.get("valueTypes"):
                lines.append("  value_types: " + ", ".join(f"{k}={v}" for k, v in self["valueTypes"].items()))
            for row in self.get("fields", ()):
                size = f" len={row['length']}" if row.get("length") is not None else ""
                lines.append(f"  {row['key']}: {row['type']}{size} = {row['sample']}")
            if self.get("truncatedFields"):
                lines.append(f"  … {self['count'] - len(self.get('fields', ()))} more keys")
            return "\n".join(lines)

        if kind in ("sequence", "series"):
            lines = [f"── profile · {self.get('type', kind)} · len={self['count']} (view of a dict) ──"]
            if self.get("nulls") is not None:
                lines.append(f"  nulls={self['nulls']} · distinct={self.get('distinct', '?')}")
            if self.get("types"):
                lines.append("  types: " + ", ".join(f"{k}={v}" for k, v in self["types"].items()))
            if "min" in self:
                lines.append(f"  numeric: min={self['min']} · median={self['median']} · max={self['max']}")
            if self.get("top"):
                lines.append("  top: " + ", ".join(f"{item['value']}({item['count']})" for item in self["top"]))
            return "\n".join(lines)

        return f"── profile · {self.get('type', kind)} · {self.get('sample', '')} ──"
