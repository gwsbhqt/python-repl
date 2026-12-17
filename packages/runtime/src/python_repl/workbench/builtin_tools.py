"""Local async file/search/shell helpers for Python REPL cells."""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path
from typing import Any

from .builtin_bash import (
    _bash_impl,
    _bash_stream,
    _pyskill_commands_from_ns,
    _pyskill_exports_hint,
    _read_verified_spill,
    require_complete_stream,
)
from .builtin_edit import (
    _apply_edit_hunks,
    _diagnose_edit_mismatch,
    _edit_impl,
    _normalize_edit_many_groups,
    _normalize_hunk_entry,
    _read_editable_text,
    _validate_edit_hunks,
    edit_many_impl,
)
from .builtin_fs import (
    _LOCK_TIMEOUT_SECONDS,
    _OPTIONS,
    _POSITIONAL,
    _fold_arguments,
    _mutate_file,
    _read_impl,
    _replace_contents,
    _resolve_path,
    _try_lock,
    _write_impl,
)
from .file_guard import FileStamp, FileStampTracker
from .builtin_results import (
    ToolCallError,
    _BASH_MAX_BYTES,
    _BashResult,
    _DIAGNOSTIC_LINE_RE,
    _EDIT_MAX_BYTES,
    _EditManyResult,
    _EditResult,
    _GLOB_SHOW,
    _GREP_MAX_BYTES,
    _GREP_SHOW,
    _GlobResult,
    _GrepMatch,
    _GrepResult,
    _LINE_SHOW,
    _MAX_READ_LIMIT,
    _NESTED_DICT_TYPES,
    _NestedList,
    _NestedResult,
    _PYTEST_FAIL_RE,
    _PYTEST_SUMMARY_RE,
    _READ_FAST_PATH_BYTES,
    _READ_LINE_SHOW,
    _RESULT_DICT_TYPES,
    _ReadLine,
    _ReadLineList,
    _ReadResult,
    _SEARCH_DICT_TYPES,
    _SEARCH_RENDER_CHAR_BUDGET,
    _SearchList,
    _SearchMatch,
    _SearchResult,
    _ToolResult,
    _UNITTEST_FAIL_RE,
    _WriteResult,
    _cap_error_text,
    _clip_line,
    _clip_match_item,
    _clip_read_line,
    _extract_bash_errors,
    _relative_search_path,
    _search_errors,
    _search_preview_path,
    _upgrade_read_lines,
    _wrap_nested,
)
from .builtin_search import (
    _GREP_IGNORE_MARKERS,
    _GREP_NEEDS_RG,
    _IGNORED_DIRS,
    _IGNORED_GREP_GLOBS,
    _IGNORE_FILE_ORDER,
    _ancestor_ignore_rules,
    _glob_impl,
    _grep_impl,
    _has_ignore_markers,
    _is_ignored_by_rules,
    _is_ignored_grep_file,
    _load_ignore_rules,
    _matching_file_batches,
    _parse_ignore_file,
    _path_matches,
    _rg_match_span,
    _rg_output,
    _rg_text,
    _skip_egg_info,
    _skipped_dirs,
    _walk_files,
)

_IMPLS = {
    "read": _read_impl,
    "write": _write_impl,
    "edit": _edit_impl,
    "bash": _bash_impl,
    "glob": _glob_impl,
    "grep": _grep_impl,
}

BUILTIN_TOOL_NAMES = frozenset(_IMPLS)


class BuiltinTool:
    """Awaitable top-level helper accepting positional, dict, or keyword call forms."""

    __slots__ = ("_name", "__name__", "_doc", "_capture_dir", "_skills_ns", "_file_guard")

    def __init__(
        self,
        name: str,
        doc: str,
        *,
        capture_dir: Path | None = None,
        skills_ns: Any = None,
        file_guard: FileStampTracker | None = None,
    ) -> None:
        self._name = name
        self._capture_dir = capture_dir.absolute() if capture_dir is not None else None
        self._skills_ns = skills_ns
        self._file_guard = file_guard
        self.__name__ = name
        self._doc = doc

    @property
    def __doc__(self) -> str:
        return self._doc

    def __call__(self, *args: Any, **kwargs: Any):
        payload = _fold_arguments(self._name, args, kwargs)
        if self._name == "bash":
            directory = getattr(self, "_capture_dir", None)
            skills_ns = getattr(self, "_skills_ns", None)
            if directory is not None or skills_ns is not None:
                return _bash_impl(payload, capture_dir=directory, skills_ns=skills_ns)
        if self._name in ("read", "write", "edit"):
            guard = getattr(self, "_file_guard", None)
            if guard is not None:
                return _IMPLS[self._name](payload, file_guard=guard)
        return _IMPLS[self._name](payload)

    def __repr__(self) -> str:
        return f"<repl tool {self._name!r}>"


def create_builtin_tools(
    *,
    capture_dir: Path | None = None,
    skills_ns: Any = None,
    file_guard: FileStampTracker | None = None,
) -> dict[str, Any]:
    """Build the six shortcuts with optional session capture directory, skills namespace, and file guard."""
    return {
        "read": BuiltinTool(
            "read",
            "await read(path, *, offset=1, limit=2000) -> numbered lines and .text for this page",
            file_guard=file_guard,
        ),
        "write": BuiltinTool(
            "write",
            "await write(path, content, *, force=False) -> UTF-8 create/update receipt with before and after",
            file_guard=file_guard,
        ),
        "edit": BuiltinTool(
            "edit",
            "await edit(path, old_string, new_string, *, replace_all=False, force=False) "
            "or await edit(path, edits=[{'old_string': ..., 'new_string': ...}], *, force=False) -> literal changes, checked before writing",
            file_guard=file_guard,
        ),
        "bash": BuiltinTool("bash", "await bash(command, description=None, *, workdir=None, stdin=None, "
                                    "timeoutMs=None, env=None, allow_skill_cli=False) -> foreground result; a timeout stops the local "
                                    "process group (cwd and timeout_ms are aliases)", capture_dir=capture_dir, skills_ns=skills_ns),
        "glob": BuiltinTool("glob", "await glob(pattern, path=None, *, scope='normal', limit=1000) -> files, newest first; patterns with / "
                                    "start at path (default: cwd), other patterns match basenames; scope='all' includes ignored files"),
        "grep": BuiltinTool("grep", "await grep(pattern, path=None, *, include=None, scope='normal', case_sensitive=True, "
                                    "fixed_strings=False, limit=250) -> matches and search completeness; scope='normal' skips hidden/ignored "
                                    "files (pass scope='all' for .* dirs like .agents); include filters eligible files by basename or, with /, "
                                    "relative to the search directory; .paths lists files from the retained matches in first-match order"),
        "ToolCallError": ToolCallError,
    }
