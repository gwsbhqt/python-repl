"""Explicit, session-local copies of selected live variables."""
from __future__ import annotations

import json
import re
import sys
import tempfile
import uuid
from itertools import islice
from pathlib import Path

from .output_budget import compact_text

_ID = re.compile(r"[0-9a-f]{32}")
_PAYLOAD = "values.dill"
_MANIFEST = "manifest.json"


class _UnverifiedMetadata(ValueError):
    pass


def _display_fields(record, names):
    # A lookup on the original dict can call a colliding user key's __eq__.
    fields = {}
    for key, value in islice(dict.items(record), len(names)):
        if type(key) is not str:
            raise _UnverifiedMetadata
        if key in names:
            fields[key] = value
    if len(fields) < len(names) and dict.__len__(record) > len(names):
        raise _UnverifiedMetadata
    return fields


class _CopyResult(dict):
    """A dictionary receipt whose display never renders the saved Python values."""

    __slots__ = ()
    _MAX_NAMES = 12
    _MAX_ISSUES = 5
    _MAX_REASON_CHARS = 200

    def __getattr__(self, name):
        if not name.startswith("_") and name in self:
            return self[name]
        raise AttributeError(name)

    def __repr__(self):
        try:
            return self._display_text()
        except (_UnverifiedMetadata, RuntimeError):
            return self._UNAVAILABLE_VIEW

    __str__ = __repr__

    @classmethod
    def _names(cls, names):
        shown = ", ".join(compact_text(name, 48) for name in islice(names, cls._MAX_NAMES))
        remaining = len(names) - cls._MAX_NAMES
        return f"{shown} (+{remaining} more)" if remaining > 0 else shown

    @classmethod
    def _issues(cls, label, items, binding):
        lines = [f"{label} ({len(items)}):"]
        for issue in islice(items, cls._MAX_ISSUES):
            if type(issue) is dict:
                issue = _display_fields(issue, ("name", "reason"))
                name = compact_text(issue.get("name", "<unknown>"), 48)
                reason = compact_text(issue.get("reason", ""), cls._MAX_REASON_CHARS)
                lines.append(f"  - {name}: {reason}" if reason else f"  - {name}")
            else:
                lines.append(f"  - {compact_text(issue, cls._MAX_REASON_CHARS)}")
        if len(items) > cls._MAX_ISSUES:
            lines.append(f"  … +{len(items) - cls._MAX_ISSUES} more in {binding}[{label!r}]")
        return lines


class SaveCopyResult(_CopyResult):
    __slots__ = ()
    _MAX_NAMES = 8
    _MAX_ISSUES = 3
    _MAX_REASON_CHARS = 120
    _UNAVAILABLE_VIEW = "── save_copy · unavailable view ──"

    def _display_text(self):
        fields = _display_fields(self, ("copy_id", "saved", "skipped"))
        saved, skipped = fields.get("saved"), fields.get("skipped")
        if type(saved) is not list or type(skipped) is not list:
            return self._UNAVAILABLE_VIEW
        copy_id = fields.get("copy_id")
        lines = ["No copy saved." if copy_id is None else f"Copy ID: {compact_text(copy_id, 48)}"]
        if saved:
            lines.append(f"Saved ({len(saved)}): {self._names(saved)}")
        if skipped:
            lines.extend(self._issues("skipped", skipped, "record"))
        return "\n".join(lines)


class ReadCopyResult(_CopyResult):
    __slots__ = ("_copy_scopes_saved", "_source_copy_id")
    _UNAVAILABLE_VIEW = "── read_copy · unavailable view ──"

    @property
    def source_copy_id(self):
        """The ID actually read. Earlier read receipts did not retain it."""
        return getattr(self, "_source_copy_id", None)

    def value(self, name: str):
        """Return one restored variable from this copy by name without mutating the live kernel."""
        values = self.get("values")
        if not isinstance(values, dict):
            raise KeyError("read_copy receipt has no 'values' dict")
        if type(name) is not str:
            raise TypeError("cp.value() expects a variable name as a string")
        if name in values:
            return values[name]
        label = compact_text(name, 48)
        for section, verb in (("failed", "failed to restore from"), ("skipped", "was skipped when saving")):
            items = self.get(section)
            if type(items) is not list:
                continue
            for item in items:
                if type(item) is dict and type(item.get("name")) is str and item.get("name") == name:
                    reason = compact_text(item.get("reason", ""), self._MAX_REASON_CHARS)
                    suffix = f": {reason}" if reason else ""
                    raise KeyError(f"{label!r} {verb} this copy (see cp[{section!r}]){suffix}")
        raise KeyError(f"{label!r} is not in this copy's values (see cp['values'])")

    def __missing__(self, key):
        values = self.get("values")
        if type(key) is str and isinstance(values, dict) and key in values:
            label = compact_text(key, 48)
            argument = repr(key) if label == key else "name"
            raise KeyError(f"{label!r} is a copied variable. Use cp.value({argument}) or cp['values'][{argument}]")
        raise KeyError(key)

    def _display_text(self):
        fields = _display_fields(self, ("values", "failed", "skipped"))
        values, failed, skipped = fields.get("values"), fields.get("failed"), fields.get("skipped")
        if type(values) is not dict or type(failed) is not list or type(skipped) is not list:
            descriptions = []
            for name, expected in (("values", dict), ("failed", list), ("skipped", list)):
                if name not in fields:
                    descriptions.append(f"{name}=missing")
                elif type(fields[name]) is expected:
                    descriptions.append(f"{name}={len(fields[name])}")
                else:
                    actual = type.__dict__["__name__"].__get__(type(fields[name]))
                    descriptions.append(f"{name}={compact_text(actual, 48)}(invalid)")
            return f"── read_copy · unavailable view ({', '.join(descriptions)}) ──"
        lines = [f"── read_copy · {len(values)} values · {len(failed)} failed · {len(skipped)} skipped (view of a dict) ──",
                 f'values ({len(values)}): {self._names(values)}  [access via c.value(name) or c["values"][name]]' if values else "values (0): (none)"]
        try:
            copy_id = ReadCopyResult._source_copy_id.__get__(self)
        except AttributeError:  # Older receipts did not store the source ID.
            copy_id = None
        if type(copy_id) is str and _ID.fullmatch(copy_id):
            lines.append(f"Copy ID: {copy_id}")
        if failed:
            lines.extend(self._issues("failed", failed, "c"))
        if skipped:
            lines.extend(self._issues("skipped", skipped, "c"))
        return "\n".join(lines)


def _root(location: str | Path | None) -> Path:
    if not location:
        raise RuntimeError("this kernel has no session state directory for copies")
    session = Path(location)
    root = session / "copies"
    if not session.is_absolute() or session.is_symlink() or root.is_symlink():
        raise ValueError("invalid session recovery copy directory")
    return root


def _manifest(folder: Path) -> dict:
    import rlm.repl as prime

    files = (folder / _PAYLOAD, folder / _MANIFEST)
    if (folder.is_symlink() or not folder.is_dir()
            or any(file.is_symlink() or not file.is_file() for file in files)):
        raise FileNotFoundError("no completed recovery copy with this ID in this session")
    if any(file.stat().st_size > prime.DEFAULT_SNAPSHOT_MAX_BYTES for file in files):
        raise ValueError("recovery copy exceeds the snapshot size cap")
    data = json.loads((folder / _MANIFEST).read_text(encoding="utf-8"))
    if (not isinstance(data, dict) or data.get("version") != 1 or data.get("copyId") != folder.name
            or data.get("session") != folder.parent.parent.name):
        raise ValueError("invalid recovery copy manifest for this session")
    names, skipped = data.get("savedNames"), data.get("skipped")
    if (not isinstance(names, list) or not all(type(name) is str for name in names) or len(set(names)) != len(names)
            or not isinstance(skipped, list) or not all(isinstance(item, dict) and type(item.get("name")) is str
                and type(item.get("reason")) is str for item in skipped)
            or data.get("bytes") != (folder / _PAYLOAD).stat().st_size):
        raise ValueError("invalid recovery copy manifest")
    return data


def completed_copy_ids(location: str | Path | None):
    root = _root(location)
    if not root.exists():
        return
    for folder in root.iterdir():
        if _ID.fullmatch(folder.name):
            try:
                _manifest(folder)
            except (FileNotFoundError, ValueError):
                continue
            yield folder.name


def list_copies(location: str | Path | None) -> list[str]:
    return sorted(completed_copy_ids(location))


def save(location: str | Path | None, names: tuple[str, ...], *, archived=(), protected: bool = False) -> dict:
    import rlm.repl as prime
    from . import _prime_seam

    if not names or any(type(name) is not str or not name for name in names):
        raise TypeError(
            "repl.save_copy(*variable_names) needs one or more existing live variable names as strings "
            "(copy_id is returned automatically)"
        )
    root = _root(location)
    namespace = sys.modules["__main__"].__dict__
    selected = {}
    skipped = []
    always_skip = _prime_seam.get_always_skip()
    restore_skip = _prime_seam.get_restore_skip()
    for name in dict.fromkeys(names):
        if name == "_" or name.startswith("__") or name in always_skip or name in restore_skip:
            reason = "reserved kernel name"
        elif name in namespace:
            if namespace[name] is not namespace and namespace[name] is not sys.modules["__main__"]:
                selected[name] = namespace[name]
                continue
            reason = "the live global namespace cannot be copied as a value"
        elif name in archived:
            reason = "archived; explicitly unarchive it before saving a copy"
        elif protected:
            reason = "not in this kernel; check the failed names in the restore notice or pass an existing live variable name"
        else:
            reason = "not in this kernel; pass an existing live variable name. The receipt supplies copy_id."
        skipped.append({"name": name, "reason": reason})
    receipt = SaveCopyResult(copy_id=None, saved=[], skipped=skipped)
    if not selected:
        return receipt

    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".writing-", dir=root) as tmp:
        staging = Path(tmp)
        manifest_path = staging / _MANIFEST
        result = _prime_seam.call_snapshot_state(
            selected, str(staging / _PAYLOAD), str(manifest_path), prime.DEFAULT_SNAPSHOT_MAX_BYTES,
            prime.DEFAULT_SNAPSHOT_MAX_VARIABLE_BYTES, prune_oversized=False,
        )
        if "error" in result:
            raise OSError(result["error"])
        skipped.extend(result["skipped"])
        if not result["saved"]:
            return receipt
        copy_id = uuid.uuid4().hex
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest.update(copyId=copy_id, session=root.parent.name, skipped=skipped)
        with manifest_path.open("w", encoding="utf-8") as stream:
            json.dump(manifest, stream)
        if manifest_path.stat().st_size > prime.DEFAULT_SNAPSHOT_MAX_BYTES:
            raise ValueError("recovery copy manifest exceeds the snapshot size cap")
        staging.rename(root / copy_id)
        return SaveCopyResult(copy_id=copy_id, saved=result["saved"], skipped=skipped)


def read(location: str | Path | None, copy_id: str) -> dict:
    if type(copy_id) is not str or not _ID.fullmatch(copy_id):
        raise ValueError("expected a copy ID returned by repl.save_copy() in this session")
    folder = _root(location) / copy_id
    manifest = _manifest(folder)
    from .snapshot_names import read_snapshot_values

    with (folder / _PAYLOAD).open("rb") as stream:
        values, failed = read_snapshot_values(stream, manifest["savedNames"])
    result = ReadCopyResult(values=values, failed=failed, skipped=manifest["skipped"])
    result._copy_scopes_saved = True
    result._source_copy_id = copy_id
    return result
