"""Data schema and value profiling for Python REPL cells."""

from __future__ import annotations

from collections import Counter
import math
import statistics
import sys
from typing import Any

from .builtin_tools import ToolCallError, _wrap_nested
from .inspect_results import _ProfileResult, _short_val


def _value_stats(values: list[Any], *, top_k: int) -> dict[str, Any]:
    type_counts: Counter[str] = Counter()
    nulls = 0
    nums: list[float] = []
    freq: Counter[str] = Counter()
    sample_repr: dict[str, str] = {}

    for item in values:
        if item is None or (type(item) is float and math.isnan(item)):
            nulls += 1
            type_counts["null"] += 1
            continue
        type_counts[type(item).__name__] += 1
        if type(item) in (int, float) and math.isfinite(item):
            nums.append(float(item))
        short = _short_val(item, 40)
        key = f"{type(item).__name__}:{short}"
        freq[key] += 1
        sample_repr.setdefault(key, short)

    summary: dict[str, Any] = {
        "types": dict(type_counts.most_common()),
        "nulls": nulls,
        "distinct": len(freq),
        "top": [{"value": sample_repr[k], "count": c} for k, c in freq.most_common(top_k)],
    }
    if nums and len(nums) == len(values) - nulls:
        summary["min"] = min(nums)
        summary["median"] = statistics.median(nums)
        summary["max"] = max(nums)
    return summary


def _series_distinct_and_top(series: Any, non_null: Any, *, top_k: int) -> tuple[int, list[dict[str, Any]]]:
    try:
        distinct = int(series.nunique(dropna=True))
        vc = non_null.value_counts().head(top_k)
        return distinct, [{"value": _short_val(k, 40), "count": int(v)} for k, v in vc.items()]
    except TypeError:
        freq: Counter[str] = Counter()
        sample_repr: dict[str, str] = {}
        for item in non_null:
            short = _short_val(item, 40)
            key = f"{type(item).__name__}:{short}"
            freq[key] += 1
            sample_repr.setdefault(key, short)
        return len(freq), [{"value": sample_repr[k], "count": c} for k, c in freq.most_common(top_k)]


def profile(value: Any, *, max_cols: int = 30, top_k: int = 5) -> _ProfileResult:
    """Sync or await: summarize schema, nulls, types, numeric range, and top values."""
    if type(max_cols) is not int or max_cols < 1:
        raise ToolCallError("profile", "max_cols must be a positive integer")
    if type(top_k) is not int or top_k < 1:
        raise ToolCallError("profile", "top_k must be a positive integer")

    cls = type(value)
    pd_mod = sys.modules.get("pandas")
    if pd_mod is not None:
        if cls is getattr(pd_mod, "DataFrame", None):
            cols = list(value.columns)
            col_profiles = []
            for col_name in cols[:max_cols]:
                series = value[col_name]
                nulls = int(series.isna().sum())
                non_null = series.dropna()
                distinct, top = _series_distinct_and_top(series, non_null, top_k=top_k)
                entry: dict[str, Any] = {
                    "name": str(col_name),
                    "types": {str(series.dtype): len(series)},
                    "nulls": nulls,
                    "distinct": distinct,
                    "top": top,
                }
                if pd_mod.api.types.is_numeric_dtype(series.dtype) and not pd_mod.api.types.is_bool_dtype(series.dtype) and len(non_null):
                    entry["min"] = float(non_null.min())
                    entry["median"] = float(non_null.median())
                    entry["max"] = float(non_null.max())
                col_profiles.append(entry)
            return _ProfileResult(
                kind="dataframe",
                rows=int(len(value)),
                totalColumns=len(cols),
                truncatedColumns=len(cols) > max_cols,
                columns=_wrap_nested(col_profiles),
            )
        if cls is getattr(pd_mod, "Series", None):
            nulls = int(value.isna().sum())
            non_null = value.dropna()
            distinct, top = _series_distinct_and_top(value, non_null, top_k=top_k)
            out: dict[str, Any] = {
                "kind": "series",
                "type": f"Series[{value.dtype}]",
                "count": int(len(value)),
                "nulls": nulls,
                "distinct": distinct,
                "top": top,
            }
            if pd_mod.api.types.is_numeric_dtype(value.dtype) and not pd_mod.api.types.is_bool_dtype(value.dtype) and len(non_null):
                out["min"] = float(non_null.min())
                out["median"] = float(non_null.median())
                out["max"] = float(non_null.max())
            return _ProfileResult(**out)

    if isinstance(value, (list, tuple)) and value and all(isinstance(row, dict) for row in value):
        col_names: list[str] = list(dict.fromkeys(k for row in value for k in row.keys()))
        columns = []
        for col_name in col_names[:max_cols]:
            col_vals = [row.get(col_name) for row in value]
            columns.append({"name": str(col_name), **_value_stats(col_vals, top_k=top_k)})
        return _ProfileResult(
            kind="table",
            rows=len(value),
            totalColumns=len(col_names),
            truncatedColumns=len(col_names) > max_cols,
            columns=_wrap_nested(columns),
        )

    if isinstance(value, Counter):
        items_list = [{"value": _short_val(k, 40), "count": c} for k, c in value.most_common(top_k)]
        return _ProfileResult(
            kind="sequence",
            type="Counter",
            count=sum(value.values()),
            distinct=len(value),
            top=_wrap_nested(items_list),
        )

    if isinstance(value, dict):
        type_counts = Counter(type(v).__name__ for v in value.values())
        fields = []
        for idx, (k, v) in enumerate(value.items()):
            if idx >= max_cols:
                break
            length = len(v) if isinstance(v, (str, bytes, list, tuple, dict, set, frozenset)) else None
            fields.append({
                "key": _short_val(k, 40),
                "type": type(v).__name__,
                "length": length,
                "sample": _short_val(v, 48),
            })
        return _ProfileResult(
            kind="dict",
            count=len(value),
            valueTypes=dict(type_counts.most_common()),
            fields=_wrap_nested(fields),
            truncatedFields=len(value) > max_cols,
        )

    if isinstance(value, (list, tuple, set, frozenset)):
        seq = list(value)
        return _ProfileResult(
            kind="sequence",
            type=type(value).__name__,
            count=len(seq),
            **_value_stats(seq, top_k=top_k),
        )

    return _ProfileResult(kind="scalar", type=type(value).__name__, count=1, sample=_short_val(value, 120))
