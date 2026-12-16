"""High-density inspection primitives for Python REPL cells."""

from __future__ import annotations

from .inspect_outline import (
    _CODE_PATTERNS,
    _EXT_TO_LANG,
    _JS_PATTERNS,
    _MAX_OUTLINE_FILE_BYTES,
    _SHELL_PATTERNS,
    _advance_toml_state,
    _extract_outline_file,
    _flatten_outline,
    _json_key_spans,
    _outline_markdown,
    _outline_python,
    _outline_regex,
    _outline_structured,
    _py_arg_text,
    _py_signature,
    _toml_key_lines,
    outline,
    read_symbol,
)
from .inspect_profile import _value_stats, profile
from .inspect_read import (
    _coerce_slice_map,
    _normalize_slice_ranges,
    _read_slices_file,
    read_many,
)
from .inspect_results import (
    _OutlineResult,
    _ProfileResult,
    _ReadManyFiles,
    _ReadManyResult,
    _ReadSymbolResult,
    _coerce_paths,
    _display_path,
    _short_text,
    _short_val,
)

INSPECT_RESULT_DICT_TYPES = (_ReadManyFiles, _ReadManyResult, _ReadSymbolResult, _OutlineResult, _ProfileResult)

__all__ = [
    "INSPECT_RESULT_DICT_TYPES",
    "_CODE_PATTERNS",
    "_EXT_TO_LANG",
    "_JS_PATTERNS",
    "_MAX_OUTLINE_FILE_BYTES",
    "_OutlineResult",
    "_ProfileResult",
    "_ReadManyFiles",
    "_ReadManyResult",
    "_ReadSymbolResult",
    "_SHELL_PATTERNS",
    "_advance_toml_state",
    "_coerce_paths",
    "_coerce_slice_map",
    "_display_path",
    "_extract_outline_file",
    "_flatten_outline",
    "_json_key_spans",
    "_normalize_slice_ranges",
    "_outline_markdown",
    "_outline_python",
    "_outline_regex",
    "_outline_structured",
    "_py_arg_text",
    "_py_signature",
    "_read_slices_file",
    "_short_text",
    "_short_val",
    "_toml_key_lines",
    "_value_stats",
    "outline",
    "profile",
    "read_many",
    "read_symbol",
]
