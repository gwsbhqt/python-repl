"""Structured result containers and rendering helpers for built-in REPL tools."""

from __future__ import annotations

import copyreg
import difflib
import os
import re
import sys
from reprlib import recursive_repr
from typing import Any

from python_repl_core.preview import LINE_PREVIEW_CHARS as _LINE_SHOW, clip_line as _clip_line
from python_repl_core.search_results import GlobPaths, GrepLocation, restore_search_list, upgrade_match_rows

_GREP_SHOW = 250
_GREP_MAX_BYTES = 10 * 1024 * 1024
_GLOB_SHOW = 100
_READ_LINE_SHOW = 250
_MAX_READ_LIMIT = 2000
_READ_FAST_PATH_BYTES = 1024 * 1024
_EDIT_MAX_BYTES = 4 * 1024 * 1024
_BASH_MAX_BYTES = 4 * 1024 * 1024
_SEARCH_RENDER_CHAR_BUDGET = 12_000


def _bt_attr(name: str, default: Any) -> Any:
    """Resolve patchable constants/helpers through builtin_tools when loaded."""
    mod = sys.modules.get("python_repl.workbench.builtin_tools")
    return getattr(mod, name, default) if mod is not None else default


class ToolCallError(RuntimeError):
    """Raised when a built-in REPL tool call fails validation or execution."""

    __snapshot_exception_fields__ = {"toolName": str}

    def __init__(self, tool_name: str, message: str) -> None:
        super().__init__(message)
        self.toolName = tool_name

    def __reduce__(self):
        return copyreg.__newobj__, (type(self), *self.args), self.__dict__


class _ToolResult(dict):
    """Plain dict with attribute access and a compact human/model-readable view."""

    __slots__ = ()

    def __repr__(self) -> str:
        try:
            return self._render()
        except Exception:  # noqa: BLE001
            return dict.__repr__(self)

    __str__ = __repr__

    def __missing__(self, key: Any) -> Any:
        keys = ", ".join(repr(k) for k in self)
        if isinstance(key, slice):
            raise KeyError(f"this tool result is a dict, not text or a list, so it cannot be sliced; its keys are {keys}")
        raise KeyError(f"{key!r} is not a key of this tool result; its keys are {keys}")

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(exc.args[0] if exc.args else name) from None

    def _render(self) -> str:
        return dict.__repr__(self)


class _NestedResult(_ToolResult):
    """Nested dict with attribute access."""

    __slots__ = ()

    @recursive_repr("{...}")
    def _render(self) -> str:
        shown = dict.copy(self)
        for key in ("line", "text", "before", "after"):
            value = shown.get(key)
            if isinstance(value, str) and len(value) > _LINE_SHOW:
                if key in ("before", "after"):
                    shown[key] = f"… ({len(value)} chars in .{key})"
                else:
                    shown[key] = _clip_line(value)
        return repr(shown)


class _NestedList(list):
    """Nested list whose dict elements are wrapped recursively."""

    __slots__ = ()


def _wrap_nested(value: Any) -> Any:
    if type(value) is dict:
        wrapped = _NestedResult()
        for key, item in value.items():
            dict.__setitem__(wrapped, key, _wrap_nested(item))
        return wrapped
    if type(value) is list:
        return _NestedList(_wrap_nested(item) for item in value)
    return value


def _clip_match_item(item: Any) -> Any:
    if isinstance(item, dict) and isinstance(item.get("line"), str):
        return {**item, "line": _clip_line(item["line"], getattr(item, "_match_span", None))}
    return item


class _GrepMatch(_NestedResult, GrepLocation):
    __slots__ = ()

    def __getattr__(self, name: str) -> Any:
        if not name.startswith("_") and name not in self:
            if name == "text":
                raise AttributeError(
                    "'text' is not a key of grep().matches item; "
                    "use .line for line text and .lineNumber for line number (keys: 'path', 'lineNumber', 'line')"
                )
            if name in ("line_number", "lineno"):
                raise AttributeError(
                    f"{name!r} is not a key of grep().matches item; "
                    "use .lineNumber (keys: 'path', 'lineNumber', 'line')"
                )
            if hasattr(str, name):
                raise AttributeError(
                    f"{name!r} is not a key of grep().matches item (keys: 'path', 'lineNumber', 'line'); "
                    f"use item.line.{name}(...)"
                )
        return super().__getattr__(name)


class _SearchMatch(_GrepMatch):
    """Single grep match dict that previews long lines around the matched span."""

    __slots__ = ("_match_span",)

    def __init__(self, *args: Any, span: tuple[int, int] | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._match_span = span

    @recursive_repr("{...}")
    def _render(self) -> str:
        item = dict(self)
        if isinstance(item.get("line"), str):
            item["line"] = _clip_line(item["line"], getattr(self, "_match_span", None))
        return dict.__repr__(item)


def _clip_read_line(item: Any) -> Any:
    if isinstance(item, dict) and isinstance(item.get("text"), str):
        return {**item, "text": _clip_line(item["text"])}
    return item


class _ReadLine(_NestedResult):
    """Single read line dict that clips only displayed text while preserving full stored text."""

    __slots__ = ()

    def __getattr__(self, name: str) -> Any:
        if not name.startswith("_") and name not in self and hasattr(str, name):
            raise AttributeError(
                f"{name!r} is not a key of read().lines item (keys: 'number', 'text'); "
                f"use item.text.{name}(...) or page.text.splitlines()"
            )
        return super().__getattr__(name)

    @recursive_repr("{...}")
    def _render(self) -> str:
        return dict.__repr__(_clip_read_line(self))


_NESTED_DICT_TYPES = (_NestedResult, _ReadLine, _GrepMatch, _SearchMatch)


class _ReadLineList(_NestedList):
    """Read lines list that preserves full line dicts while clipping long text on display."""

    __slots__ = ()

    def __getitem__(self, index):
        value = super().__getitem__(index)
        if isinstance(index, slice):
            return _ReadLineList(value)
        return value

    @recursive_repr("[...]")
    def __repr__(self) -> str:
        limit = _bt_attr("_READ_LINE_SHOW", _READ_LINE_SHOW)
        shown = [_clip_read_line(item) for item in list.__getitem__(self, slice(limit))]
        if len(shown) < len(self):
            return f"(showing {len(shown)} of {len(self)} retained lines) " + repr(shown)
        return repr(shown)

    __str__ = __repr__


def _upgrade_read_lines(lines: Any) -> _ReadLineList:
    if type(lines) is _ReadLineList:
        return lines
    if type(lines) is _NestedList:
        lines.__class__ = _ReadLineList
    else:
        lines = _ReadLineList(_wrap_nested(lines) if type(lines) is list else lines)
    for index, item in enumerate(lines):
        if type(item) is _NestedResult:
            item.__class__ = _ReadLine
        elif type(item) is dict:
            lines[index] = _ReadLine(_wrap_nested(item))
    return lines


class _ReadResult(_ToolResult):
    __slots__ = ()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if "lines" in self:
            self._line_list()

    def _line_list(self) -> _ReadLineList:
        raw = dict.__getitem__(self, "lines")
        upgraded = _upgrade_read_lines(raw)
        if upgraded is not raw:
            dict.__setitem__(self, "lines", upgraded)
        return upgraded

    def __getitem__(self, key: Any) -> Any:
        # Restored snapshots may hold plain lists or _NestedList; upgrade on access.
        if key == "lines":
            return self._line_list()
        return super().__getitem__(key)

    @property
    def text(self) -> str:
        """This window's lines joined with newlines, without line numbers."""
        return "\n".join(line["text"] for line in self["lines"])

    def __missing__(self, key: Any) -> Any:
        if key == "text":
            return self.text
        return super().__missing__(key)

    def _render(self) -> str:
        lines = self["lines"]
        total = self["totalLines"]
        if lines:
            span = f"lines {lines[0]['number']}-{lines[-1]['number']} of {total}"
        else:
            span = f"no lines at offset {self.get('offset')} of {total}"
        out = [f"── read {self['path']} · {span} (view of a dict) ──"]
        out += [f"{line['number']}: {_clip_line(line['text'])}" for line in lines]
        if lines and lines[-1]["number"] < total:
            out.append(f"── more below: offset={lines[-1]['number'] + 1} ──")
        elif lines or total == 0:
            out.append(f"── end of file ({total} lines) ──")
        return "\n".join(out)


class _WriteResult(_ToolResult):
    __slots__ = ()

    def _render(self) -> str:
        return f"── write {self['path']} · operation={self['operation']} · {self['bytes']} UTF-8 bytes ──"


class _EditResult(_ToolResult):
    __slots__ = ()

    @property
    def diff(self) -> str:
        """Unified diff from the initial file text to the final edited text."""
        results = self["results"]
        if not results:
            return ""
        before = results[0]["before"].splitlines(keepends=True)
        after = results[-1]["after"].splitlines(keepends=True)
        path = results[0]["path"]
        return "".join(difflib.unified_diff(before, after, fromfile=f"a/{path}", tofile=f"b/{path}", n=3))

    def __missing__(self, key: Any) -> Any:
        if key == "diff":
            return self.diff
        return super().__missing__(key)

    def _render(self) -> str:
        results = self["results"]
        replacements = sum(step["replacements"] for step in results)
        return f"── edit {results[0]['path']} · applied={len(results)} · {replacements} replacements ──"


class _EditManyResult(_ToolResult):
    __slots__ = ()

    @property
    def diff(self) -> str:
        """Concatenated unified diffs across all edited files."""
        return "".join(res.diff for res in self["files"].values() if isinstance(res, _EditResult))

    def __missing__(self, key: Any) -> Any:
        if key == "diff":
            return self.diff
        return super().__missing__(key)

    def _render(self) -> str:
        files = self["files"]
        errors = self["errors"]
        lines = [
            f"── edit_many · {self['totalFiles']} files · {self['applied']} hunks · "
            f"{self['totalReplacements']} replacements · {len(errors)} errors (view of a dict) ──"
        ]
        for index, (path, res) in enumerate(files.items()):
            if index >= 50:
                lines.append(f"  … {len(files) - 50} more in r.files")
                break
            reps = sum(step["replacements"] for step in res["results"])
            lines.append(f"  {path}: applied={res['applied']} · {reps} replacements")
        for index, (path, message) in enumerate(errors.items()):
            if index >= 10:
                lines.append(f"  … {len(errors) - 10} more in r.errors")
                break
            lines.append(f"  error {path}: {_clip_line(message)}")
        return "\n".join(lines)


_UNITTEST_FAIL_RE = re.compile(r"^={20,}\n(?:FAIL|ERROR):", re.M)
_PYTEST_FAIL_RE = re.compile(r"^={3,}\s*(?:FAILURES|ERRORS|short test summary info)\s*={3,}", re.M)
_PYTEST_SUMMARY_RE = re.compile(r"^={3,}\s*short test summary info\s*={3,}", re.M)
_DIAGNOSTIC_LINE_RE = re.compile(
    r"(?:^|\s)(?:FAIL(?:ED)?|ERROR|ERR!|✖|not ok|error TS\d+|error\[E\d+\]|--- FAIL:|panicked at|"
    r"AssertionError|TypeError|ValueError|SyntaxError|ReferenceError|RuntimeError|ImportError|ModuleNotFoundError)[:\s\b]"
)


def _cap_error_text(text: str, max_chars: int) -> str:
    text = text.strip()
    limit = max(64, int(max_chars))
    if len(text) <= limit:
        return text
    # Keep the end where exception messages and summary counts live.
    return "…\n" + text[-(limit - 2) :].lstrip("\n")


def _extract_bash_errors(stdout: str, stderr: str, max_chars: int = 1500) -> str:
    """Extract only precise failure blocks or diagnostic error lines from command output."""
    combined = "\n".join(part for part in (stdout, stderr) if part).strip()
    if not combined:
        return ""

    m_unit = _UNITTEST_FAIL_RE.search(combined)
    if m_unit:
        return _cap_error_text(combined[m_unit.start() :], max_chars)

    m_pytest = _PYTEST_FAIL_RE.search(combined)
    if m_pytest:
        block = combined[m_pytest.start() :]
        if len(block) > max_chars:
            m_sum = _PYTEST_SUMMARY_RE.search(block)
            if m_sum:
                block = block[m_sum.start() :]
        return _cap_error_text(block, max_chars)

    for stream in (stderr, stdout):
        idx = stream.rfind("Traceback (most recent call last):")
        if idx != -1:
            return _cap_error_text(stream[idx:], max_chars)

    lines = combined.splitlines()
    picked: list[str] = []
    seen_idx: set[int] = set()
    for i, line in enumerate(lines):
        if _DIAGNOSTIC_LINE_RE.search(line):
            for j in (i, i + 1):
                if j < len(lines) and j not in seen_idx and lines[j].strip():
                    seen_idx.add(j)
                    picked.append(lines[j])
    if picked:
        return _cap_error_text("\n".join(picked), max_chars)

    tail_src = stderr if stderr.strip() else stdout
    tail_lines = [ln for ln in tail_src.splitlines() if ln.strip()][-20:]
    return _cap_error_text("\n".join(tail_lines), max_chars)


class _BashResult(_ToolResult):
    __slots__ = ()

    @property
    def ok(self) -> bool:
        return self.get("exitCode") == 0 and not self.get("timedOut") and not self.get("signal")

    def tail(self, lines: int = 40, stream: str = "stdout") -> str:
        """Return the last `lines` lines from 'stdout', 'stderr', or 'both'."""
        count = max(0, int(lines))
        if stream not in ("stdout", "stderr", "both"):
            raise ValueError(f"stream must be 'stdout', 'stderr', or 'both', got {stream!r}")
        if count == 0:
            return ""
        if stream != "both":
            raw = (self.get(stream) or {}).get("text", "")
            return "\n".join(raw.splitlines()[-count:]) if raw else ""

        parts: list[tuple[str, str]] = []
        for label in ("stdout", "stderr"):
            raw = (self.get(label) or {}).get("text", "")
            if raw:
                parts.append((label, "\n".join(raw.splitlines()[-count:])))
        if not parts:
            return ""
        if len(parts) == 1:
            return parts[0][1]
        return "\n".join(f"[{label}]\n{chunk}" for label, chunk in parts)

    def errors(self, max_chars: int = 1500) -> str:
        """Return only precise failure diagnostics when non-ok, else empty string."""
        if self.ok:
            return ""
        return _extract_bash_errors(
            (self.get("stdout") or {}).get("text", ""),
            (self.get("stderr") or {}).get("text", ""),
            max_chars=max_chars,
        )

    def summary(self, max_chars: int = 1500) -> str:
        """Return 'ok' on success or compact status + precise error block on failure."""
        if self.ok:
            return "ok"
        status = [f"exit={self.get('exitCode')}"]
        if self.get("signal"):
            status.append(f"signal={self['signal']}")
        if self.get("timedOut"):
            status.append(f"TIMED OUT after {self.get('timeoutMs')}ms")
        header = " ".join(status)
        err = self.errors(max_chars=max_chars)
        return f"{header}\n{err}" if err else header

    def _render(self) -> str:
        status = [f"exitCode={self['exitCode']}"]
        if self.get("signal"):
            status.append(f"signal={self['signal']}")
        if self.get("timedOut"):
            status.append(f"TIMED OUT after {self.get('timeoutMs')}ms")
        body: list[str] = []
        notices: list[str] = []
        streams: list[tuple[str, dict[str, Any]]] = [
            (label, stream)
            for label in ("stdout", "stderr")
            if isinstance((stream := self.get(label)), dict)
        ]
        total_untruncated_len = sum(len(s["text"]) for _label, s in streams if not s["truncated"])
        any_truncated = any(s["truncated"] for _label, s in streams)

        for label, stream in streams:
            truncated = stream["truncated"]
            if truncated:
                kept = stream.get("keptBytes", _BASH_MAX_BYTES)
                total = stream.get("totalBytes")
                prefix = (f"in-memory text holds prefix {kept} of {total} bytes" if isinstance(total, int)
                          else f"in-memory text holds prefix capped at {_BASH_MAX_BYTES} bytes")
                capture = stream.get("spillPath")
                detail = (f"capture: {capture}" if capture else
                          f"full output unavailable: {stream.get('spillError', 'no capture was recorded')}")
                notices.append(f"[{label} truncated · {prefix} · {detail}]")
                if capture and stream.get("spillSha256") and not (self.get("timedOut") or self.get("signal")):
                    stream_arg = "" if label == "stdout" else ', "stderr"'
                    exit_arg = ", check_exit=False" if self["exitCode"] else ""
                    notices.append(f"After returning this result, read complete {label} with "
                                   f"await repl.require_complete(_{stream_arg}{exit_arg})")
            text = stream["text"]
            if text:
                if truncated:
                    limit = _LINE_SHOW
                    excerpt = text[:limit].removesuffix("\n")
                    if len(text) > limit:
                        excerpt += "…"
                    body.extend([f"[{label}]", excerpt])
                    if len(text) > limit:
                        body.append(f"[… {len(text) - limit} more prefix characters in .{label}.text]")
                elif len(text) <= 600 and (any_truncated or total_untruncated_len <= 600):
                    body.extend([f"[{label}]", text.removesuffix("\n")])
                elif self.ok:
                    non_empty = [ln for ln in text.splitlines() if ln.strip()]
                    tail_lines = non_empty[-5:]
                    tail_chunk = "\n".join(tail_lines)
                    if len(tail_chunk) > 360:
                        tail_chunk = "…\n" + tail_chunk[-358:].lstrip("\n")
                    line_count = len(text.splitlines())
                    body.extend([
                        f"[{label}]",
                        tail_chunk,
                        f"[ok · {line_count} lines ({len(text)} chars) in .{label}.text — inspect in Python only if needed]",
                    ])
        if not self.ok and (any_truncated or total_untruncated_len > 600):
            err = self.errors(max_chars=1500)
            if err:
                body.extend(["[errors]", err, "[full output in .stdout.text / .stderr.text]"])
        if not body and not notices:
            body.append("(no output on stdout or stderr)")
        return "\n".join([f"── bash · {' · '.join(status)} (view of a dict) ──", *notices, *body])


def _relative_search_path(path: str, root: str | None) -> str | None:
    if not root:
        return None
    try:
        rel = os.path.relpath(path, root)
    except ValueError:
        return None
    if rel == ".." or rel.startswith(f"..{os.sep}"):
        return None
    return rel


def _search_preview_path(result: dict, path: str, fallback_root: str | None = None) -> str:
    search_path = result.get("searchPath")
    return path if search_path == "." else _relative_search_path(path, search_path or result.get("root") or fallback_root) or path


def _search_errors(result: dict) -> list[str]:
    errors = result.get("unreadable", ())
    lines = [
        f"  {_search_preview_path(result, item['path'])}: {item['error']}"
        for item in errors[:10]
    ]
    if len(errors) > 10:
        lines.append(f"  … {len(errors) - 10} more in r.unreadable")
    return lines


class _SearchList(_NestedList):
    """A list of unchanged paths or match rows, with the same display context on slices."""

    __slots__ = ("_root", "_incomplete", "_search_path")

    def __init__(self, values, root, incomplete, search_path=None):
        super().__init__(values)
        self._root = root
        self._incomplete = incomplete
        self._search_path = search_path

    def __setstate__(self, state):
        restore_search_list(self, state, _NestedResult, _GrepMatch)

    def _with_items(self, values):
        return _SearchList(values, self._root, self._incomplete, getattr(self, "_search_path", None))

    def __getitem__(self, index):
        value = super().__getitem__(index)
        if isinstance(index, slice):
            return self._with_items(value)
        return value

    @recursive_repr("[...]")
    def __repr__(self) -> str:
        limit = _bt_attr("_GREP_SHOW", _GREP_SHOW) if self and isinstance(self[0], dict) else _bt_attr("_GLOB_SHOW", _GLOB_SHOW)
        shown = [_clip_match_item(item) for item in list.__getitem__(self, slice(limit))]
        notes = []
        if self._incomplete:
            notes.append("INCOMPLETE search")
        if len(shown) < len(self):
            notes.append(f"showing {len(shown)} of {len(self)} retained items")
        search_path = getattr(self, "_search_path", None) or self._root
        if shown and self._root and search_path != ".":
            relative = []
            for item in shown:
                path = item.get("path") if isinstance(item, dict) else item
                if not isinstance(path, str):
                    break
                short = _relative_search_path(path, search_path)
                if short is None:
                    break
                relative.append({**item, "path": short} if isinstance(item, dict) else short)
            else:
                shown = relative
                notes.append(f"paths relative to {self._root!r}")
        prefix = f"({', '.join(notes)}) " if notes else ""
        return prefix + repr(shown)

    __str__ = __repr__


class _SearchResult(_ToolResult):
    __slots__ = ()
    _list_field: str

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self._list_field in self:
            self._search_list()

    def _search_list(self) -> _SearchList:
        values = dict.__getitem__(self, self._list_field)
        if not isinstance(values, _SearchList):
            root = self.get("root")
            # Older grep snapshots have match paths but no recorded search directory.
            if root is None and values:
                paths = [v["path"] if isinstance(v, dict) else v for v in values]
                if all(isinstance(path, str) and os.path.isabs(path) for path in paths):
                    root = os.path.commonpath(os.path.dirname(path) for path in paths)
            incomplete = bool(self.get("truncated") or self.get("outputCapped") or self.get("unreadable"))
            values = _SearchList(values, root, incomplete, self.get("searchPath"))
            dict.__setitem__(self, self._list_field, values)
        elif not hasattr(values, "_search_path") and "searchPath" in self:
            values._search_path = self["searchPath"]
        return values

    def __setitem__(self, key, value):
        super().__setitem__(key, value)
        if key in (self._list_field, "searchPath") and isinstance(self.get(self._list_field), _SearchList):
            self._search_list()

    def __getitem__(self, key):
        if key == self._list_field:
            return self._search_list()
        return super().__getitem__(key)


class _GrepResult(_SearchResult):
    __slots__ = ()
    _list_field = "matches"

    def __setitem__(self, key, value):
        if key == "matches" and type(value) in (list, _NestedList):
            upgrade_match_rows(value, _NestedResult, _GrepMatch)
        super().__setitem__(key, value)

    @property
    def paths(self) -> _SearchList:
        """Files among the retained matches, once each in first-match order."""
        matches = self["matches"]
        return matches._with_items(dict.fromkeys(row["path"] for row in matches))

    def __missing__(self, key: Any) -> Any:
        if key == "paths":
            return self.paths
        return super().__missing__(key)

    def _render(self) -> str:
        matches = self["matches"]
        grep_show = _bt_attr("_GREP_SHOW", _GREP_SHOW)
        files = len(self.paths)
        count = f"{len(matches)} retained matches" if matches and self["outputCapped"] else f"{len(matches)} matches"
        label = f" · scope={self['scope']}" if self.get("scope") else ""
        root = f" under {self['root']}" if self.get("root") else ""
        if not root and matches._root:
            root = f" (paths relative to {matches._root!r})"
        coverage = f" in {files} matching file{'s' if files != 1 else ''}" if files else ""
        out = [f"── grep{label} · {count}{coverage}{root} (view of a dict) ──"]
        if self["outputCapped"]:
            out.append("INCOMPLETE: search output was capped")
        if self.get("unreadable"):
            out.extend(["INCOMPLETE: some paths could not be read", *_search_errors(self)])
        budget = _SEARCH_RENDER_CHAR_BUDGET
        used = sum(len(line) + 1 for line in out)
        shown_count = 0
        for m in matches[:grep_show]:
            rendered = (
                f"{_search_preview_path(self, m['path'], matches._root)}:{m['lineNumber']}: "
                f"{_clip_line(m['line'], getattr(m, '_match_span', None))}"
            )
            if shown_count > 0 and used + len(rendered) + 1 > budget:
                break
            out.append(rendered)
            used += len(rendered) + 1
            shown_count += 1
        if len(matches) > shown_count:
            suffix = " (display budget reached)" if shown_count < min(len(matches), grep_show) else ""
            out.append(f"… {len(matches) - shown_count} more in r.matches[{shown_count}:]{suffix}")
        if not matches:
            hint = "; hidden/ignored files skipped—use scope='all' to include .* dirs" if self.get("scope") == "normal" else ""
            out.append(f"(no matches returned from the readable part of the selected scope{hint})")
        return "\n".join(out)


class _GlobResult(_SearchResult, GlobPaths):
    __slots__ = ()
    _list_field = "paths"

    def _render(self) -> str:
        paths = self["paths"]
        glob_show = _bt_attr("_GLOB_SHOW", _GLOB_SHOW)
        out = [f"── glob · {len(paths)} paths under {self['root']} (view of a dict) ──"]
        if self["truncated"]:
            out.append(f"INCOMPLETE: returning {len(paths)} of {self['total']} matching paths found")
        if self.get("unreadable"):
            out.extend(["INCOMPLETE: some paths could not be read", *_search_errors(self)])
        budget = _SEARCH_RENDER_CHAR_BUDGET
        used = sum(len(line) + 1 for line in out)
        shown_count = 0
        for path in paths[:glob_show]:
            rendered = _search_preview_path(self, path)
            if shown_count > 0 and used + len(rendered) + 1 > budget:
                break
            out.append(rendered)
            used += len(rendered) + 1
            shown_count += 1
        if len(paths) > shown_count:
            suffix = " (display budget reached)" if shown_count < min(len(paths), glob_show) else ""
            out.append(f"… {len(paths) - shown_count} more in r.paths[{shown_count}:]{suffix}")
        pattern = self.get("pattern", "")
        if not paths and "/" in pattern and not pattern.startswith("**/"):
            out.append("(patterns with / match from the search root; use **/ to search below any directory)")
        return "\n".join(out)


_SEARCH_DICT_TYPES = (_GrepResult, _GlobResult)

_RESULT_DICT_TYPES = (
    *_NESTED_DICT_TYPES,
    _ReadResult,
    _WriteResult,
    _EditResult,
    _EditManyResult,
    _BashResult,
    *_SEARCH_DICT_TYPES,
)
