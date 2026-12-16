"""Read-only projections of retained search results for both REPL hosts."""

from collections.abc import Iterator
from pathlib import Path


class GlobPaths:
    __slots__ = ()

    def iter_paths(self) -> Iterator[Path]:
        """Yield the retained path strings as Path objects, in their original order."""
        for path in dict.__getitem__(self, "paths"):
            yield Path(path)


class GrepLocation:
    __slots__ = ()

    @property
    def location(self) -> str:
        """The returned path and its line number, joined by a colon."""
        return f"{self['path']}:{self['lineNumber']}"


def upgrade_match_rows(rows, legacy_type, match_type):
    """Upgrade old grep rows in their owning list, preserving aliases to wrapped rows."""
    for index, row in enumerate(rows):
        if type(row) is not legacy_type and type(row) is not dict:
            continue
        if not ("path" in row and "lineNumber" in row and "line" in row):
            continue
        if type(row) is legacy_type:
            row.__class__ = match_type
        else:
            rows[index] = match_type(row)


def restore_search_list(rows, state, legacy_type, match_type):
    """Restore normal pickle slot state and upgrade rows even in a saved slice."""
    fields, slots = state if isinstance(state, tuple) else (state, {})
    if fields:
        vars(rows).update(fields)
    for name, value in slots.items():
        setattr(rows, name, value)
    upgrade_match_rows(rows, legacy_type, match_type)
