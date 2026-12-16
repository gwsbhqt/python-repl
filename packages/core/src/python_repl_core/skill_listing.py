"""Compact displays for skill catalogs with list and paginated dictionary APIs."""

from __future__ import annotations

import sys

from .output_budget import compact_text


_GROUPS = {
    "failed": "Unavailable", "unavailable": "Unavailable", "available": "Available",
    "loaded": "Available", "docs-only": "Instructions only",
}


def _skill_lines(rows):
    groups = {"Unavailable": [], "Available": [], "Instructions only": [], "Other": []}
    counts = dict.fromkeys(groups, 0)
    for row in rows:
        if type(row) is not dict or type(row.get("status")) is not str:
            return ["Skill records were edited. Inspect the stored rows for details."]
        status = row["status"]
        group = _GROUPS.get(status, "Other")
        counts[group] += 1
        names = groups[group]
        if len(names) >= (3 if group == "Unavailable" else 12):
            continue
        name = compact_text(row.get("name"), 48)
        if group == "Unavailable":
            reason = row.get("error", row.get("reason"))
            if type(reason) is str and reason:
                name += " — " + compact_text(reason, 160)
        elif group == "Other":
            name += f" ({compact_text(status, 48)})"
        names.append(name)

    lines = []
    for group, names in groups.items():
        if names:
            hidden = counts[group] - len(names)
            more = f" (+{hidden} more)" if hidden else ""
            lines.append(f"{group} ({counts[group]})  {', '.join(names)}{more}")
    return lines


class SkillList(list):
    __slots__ = ()

    def __repr__(self):
        if not self:
            return "[]"
        return "\n".join([f"Skills · {len(self)}", *_skill_lines(self)])


class SkillPage(dict):
    __slots__ = ()

    def __repr__(self):
        rows, total = self.get("items"), self.get("total")
        if type(rows) is not list or type(total) is not int or not 0 <= total <= sys.maxsize:
            return "Skills · edited page (inspect the stored fields)"
        lines = [f"Skills · {len(rows)} of {total}", *_skill_lines(rows)]
        reason, cursor = self.get("reason"), self.get("next_cursor")
        if type(reason) is str and reason:
            lines.append(compact_text(reason, 160))
        if type(cursor) is str:
            lines.append("Next cursor · " + compact_text(cursor, 80))
        return "\n".join(lines)


class SkillDoc(dict):
    """Skill documentation dict that renders Markdown cleanly when displayed."""

    __slots__ = ()

    def __repr__(self) -> str:
        name = self.get("name")
        doc_path = self.get("doc_path")
        body = self.get("documentation")
        if type(name) is str and type(doc_path) is str and type(body) is str:
            return f"── skill {compact_text(name, 80)} ({compact_text(doc_path, 200)}) ──\n{body}"
        return dict.__repr__(self)

    def __getitem__(self, key):
        if isinstance(key, slice) and type(self.get("documentation")) is str:
            return str(self)[key]
        return super().__getitem__(key)

    __str__ = __repr__


def storage_type(cls: type) -> type:
    """Expose the built-in data of our catalog views to safe object inspectors."""
    if cls is SkillList:
        return list
    if cls is SkillPage or cls is SkillDoc:
        return dict
    return cls
