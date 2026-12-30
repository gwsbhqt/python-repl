"""Kernel-side generic `skills.*` namespace loader (host-agnostic)."""

from __future__ import annotations

import builtins
import difflib
from dataclasses import asdict
import importlib
import importlib.util
import os
import sys
from collections.abc import Awaitable, Callable
from functools import partial
from pathlib import Path
from typing import Any

from .skill_dependencies import prepare_skill_dependencies
from .skill_discovery import _discover_entry, discover_python_skills, find_repo_root
from .skill_listing import SkillDoc, SkillList


_SKILL_LOOKUP_HINT = (
    "Call `await skills.list()` to see the names discovered by this kernel. "
    "If you expected a project skill, pass `cwd=<project directory>` on `run()` or `os.chdir(<project directory>)` "
    "before calling `await skills.list()` or `await skills.ensure(name)`."
)


class _SkillsNamespace:
    """Exposes discovered Python skills as `skills.<import_name>`."""

    def __init__(
        self, *, on_retry: Callable[[str, str | None], None] | None = None,
        prepare_dependencies: Callable[[Path], Awaitable[dict[str, Any]]] | None = None,
        project_roots: list[Path | str] | None = None,
        skill_roots: list[Path | str] | None = None,
    ) -> None:
        self._loaded: dict[str, Any] = {}
        self._loaded_mtimes: dict[str, float] = {}
        self._entries: dict[str, dict[str, Any]] = {}
        self._failed: dict[str, str] = {}
        self._conflicts: dict[str, list[dict[str, Any]]] = {}
        self._on_retry = on_retry
        self._prepare_dependencies = prepare_dependencies or partial(prepare_skill_dependencies, environment=None)
        self._set_project_roots(project_roots)
        self._set_skill_roots(skill_roots)

    @staticmethod
    def _stat_mtime_ns(path: Path) -> int | None:
        try:
            return os.stat(path).st_mtime_ns
        except OSError:
            return None

    @classmethod
    def _roots_fingerprint(cls, roots: list[Path]) -> tuple[Any, ...]:
        parts: list[Any] = []
        for root in roots:
            try:
                mtime_ns = os.stat(root).st_mtime_ns
                children_list: list[tuple[Any, ...]] = []
                for entry in os.scandir(root):
                    if entry.name.startswith("."):
                        continue
                    real = os.path.realpath(entry.path)
                    real_path = Path(real)
                    children_list.append((
                        entry.name,
                        real,
                        cls._stat_mtime_ns(real_path / "SKILL.md"),
                        cls._stat_mtime_ns(real_path / "PYSKILL.md"),
                        cls._stat_mtime_ns(real_path / "src"),
                    ))
                parts.append((str(root), mtime_ns, tuple(sorted(children_list))))
            except OSError:
                parts.append((str(root), None, ()))
        return tuple(parts)

    def _set_project_roots(self, project_roots: list[Path | str] | None) -> None:
        self._project_roots = [Path(root) for root in project_roots] if project_roots else []
        self._project_root_fps: dict[Path, tuple[Any, ...]] = {}
        self._last_project_repo_root: Path | None = None
        if self._project_roots:
            repo_root = find_repo_root(Path.cwd())
            self._last_project_repo_root = repo_root
            self._project_root_fps[repo_root] = self._roots_fingerprint(
                [repo_root / rel for rel in self._project_roots]
            )

    def _set_skill_roots(self, skill_roots: list[Path | str] | None) -> None:
        self._skill_roots = [Path(root) for root in skill_roots] if skill_roots else []
        self._last_skill_roots_fp = self._skill_roots_fingerprint() if self._skill_roots else None

    def _skill_roots_fingerprint(self) -> tuple[Any, ...]:
        return self._roots_fingerprint(self._skill_roots)

    @staticmethod
    def _unlink_bytecode(mod: Any) -> None:
        candidates: set[Path] = set()
        cached = getattr(mod, "__cached__", None)
        if isinstance(cached, str) and cached:
            candidates.add(Path(cached))
        mod_file = getattr(mod, "__file__", None)
        if isinstance(mod_file, str) and mod_file.endswith(".py"):
            try:
                candidates.add(Path(importlib.util.cache_from_source(mod_file)))
            except (NotImplementedError, ValueError):
                pass
        for path in candidates:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass

    @staticmethod
    def _source_tree_mtime(source_root: str, import_name: str) -> float:
        root = Path(source_root)
        pkg_dir = root / import_name
        mod_file = root / f"{import_name}.py"
        latest = 0.0
        try:
            if pkg_dir.is_dir():
                for py_file in pkg_dir.rglob("*.py"):
                    if "__pycache__" in py_file.parts:
                        continue
                    try:
                        latest = max(latest, py_file.stat().st_mtime)
                    except OSError:
                        pass
            elif mod_file.is_file():
                latest = mod_file.stat().st_mtime
        except OSError:
            return 0.0
        return latest

    @staticmethod
    def _check_source(entry: dict[str, Any]) -> None:
        name, source = entry["import_name"], entry["source_root"]
        sys.path.insert(0, source)
        try:
            spec = importlib.util.find_spec(name)
            origin = Path(spec.origin).resolve() if spec and spec.has_location and spec.origin else None
            if origin is None or not origin.is_relative_to(source) or not origin.is_file():
                raise ImportError(f"Cannot import skill {name!r} from its discovered source {source}")
        finally:
            sys.path.remove(source)

    def _import_entry(self, entry: dict[str, Any]) -> None:
        key, source = entry["import_name"], entry["source_root"]
        if key in self._loaded:
            return
        # A different skill or cell can change import resolution while preparation awaits uv.
        self._check_source(entry)
        if source in sys.path:
            sys.path.remove(source)
        sys.path.insert(0, source)
        self._loaded[key] = importlib.import_module(key)
        self._loaded_mtimes[key] = self._source_tree_mtime(source, key)

    async def _prepare_entry(
        self, entry: dict[str, Any], *, bind: bool = False, raise_on_error: bool = False,
        notify_retry: bool = True,
    ) -> dict[str, Any]:
        key = entry["import_name"]
        receipt = {"status": "ready", "changed": [], "stale": []}
        error = None
        try:
            directory = Path(entry["directory"])
            if not directory.is_dir() or directory.resolve() != directory:
                raise ImportError(f"The discovered directory for {key!r} is no longer available: {directory}")
            self._check_source(entry)
            receipt = await self._prepare_dependencies(directory)
            if receipt["status"] != "ready":
                error = RuntimeError(receipt["reason"])
            elif bind:
                self._import_entry(entry)
        except Exception as exc:
            error = exc
            receipt = {**receipt, "status": "failed", "reason": f"{type(exc).__name__}: {exc}"}
        if error is None:
            self._failed.pop(key, None)
        else:
            self._failed[key] = receipt["reason"]
        if bind and notify_retry and self._on_retry:
            self._on_retry(key, self._failed.get(key))
        if error is not None and raise_on_error:
            raise error
        return {"import_name": key, **receipt}

    def _evict_skill_modules(self, key: str, entry: dict[str, Any] | None) -> list[str]:
        """Remove cached Python modules, bytecode, and stale sys.path roots for one skill."""
        skills_root = Path(entry["directory"]).resolve().parent if entry and entry.get("directory") else None

        def _is_private_helper(mod: Any) -> bool:
            if skills_root is None:
                return False
            mod_file = getattr(mod, "__file__", None)
            if not isinstance(mod_file, str) or not mod_file:
                return False
            try:
                rel = Path(mod_file).resolve().relative_to(skills_root)
            except ValueError:
                return False
            return bool(rel.parts) and rel.parts[0].startswith("_")

        evicted_items = [
            (name, mod)
            for name, mod in list(sys.modules.items())
            if name == key or name.startswith(f"{key}.") or _is_private_helper(mod)
        ]
        evicted = sorted(name for name, _ in evicted_items)
        for mod_name, mod in evicted_items:
            sys.modules.pop(mod_name, None)
            self._unlink_bytecode(mod)
        old_source = entry.get("source_root") if entry else None
        if isinstance(old_source, str) and old_source:
            shared = any(
                other_key != key and other_entry.get("source_root") == old_source
                for other_key, other_entry in self._entries.items()
            )
            if not shared:
                while old_source in sys.path:
                    sys.path.remove(old_source)
        self._loaded.pop(key, None)
        self._loaded_mtimes.pop(key, None)
        self._failed.pop(key, None)
        self._conflicts.pop(key, None)
        importlib.invalidate_caches()
        return evicted

    def _add_entries(self, entries: list[dict[str, Any]], *, overwrite: bool, override_project: bool = False) -> list[str]:
        by_name: dict[str, list[dict[str, Any]]] = {}
        for entry in entries:
            by_name.setdefault(entry["import_name"], []).append(entry)

        added: list[str] = []
        for name, group in by_name.items():
            # Project skills win over global skills. Reject duplicate definitions at the chosen tier.
            chosen = [entry for entry in group if entry.get("is_project")] or group
            if not overwrite:
                existing_entry = self._entries.get(name)
                in_conflicts = name in self._conflicts
                if existing_entry is not None or in_conflicts:
                    if not override_project or not any(entry.get("is_project") for entry in chosen):
                        continue
                    if (
                        len(chosen) == 1
                        and existing_entry is not None
                        and not in_conflicts
                        and existing_entry.get("directory") == chosen[0].get("directory")
                        and existing_entry.get("source_root") == chosen[0].get("source_root")
                    ):
                        continue
                    self._evict_skill_modules(name, existing_entry)
            if len(chosen) > 1:
                self._entries.pop(name, None)
                self._conflicts[name] = chosen
                self._failed[name] = f"Ambiguous duplicate skill {name!r}"
                continue
            entry = chosen[0]
            self._entries[name] = entry
            if reason := entry.get("document_error"):
                self._failed[name] = (f"{reason}. Fix the instructions and use a new kernel name or reopen the workbench "
                                      "to discover the skill again.")
            else:
                added.append(name)
        return added

    def _register_all(self, entries: list[dict[str, Any]]) -> int:
        self._add_entries(entries, overwrite=True)
        return len(self._entries.keys() - self._failed.keys())

    async def _register_and_bind_missing(
        self,
        entries: list[dict[str, Any]],
        *,
        allow_override: bool = False,
    ) -> dict[str, Any]:
        """Register, prepare, and bind newly discovered entries (and worktree overrides when enabled)."""
        added = self._add_entries(entries, overwrite=False, override_project=allow_override)
        for name in added:
            await self._prepare_entry(self._entries[name], bind=True, notify_retry=False)
        if allow_override and self._project_roots:
            repo_root = find_repo_root(Path.cwd())
            self._last_project_repo_root = repo_root
            self._project_root_fps[repo_root] = self._roots_fingerprint(
                [repo_root / rel for rel in self._project_roots]
            )
        return {"loaded": sorted(self._loaded), "failed": self._failed.copy()}

    async def _sync_project_cwd(self, *, force: bool = False) -> None:
        if not self._project_roots:
            return
        cwd = Path.cwd()
        repo_root = find_repo_root(cwd)
        roots = [repo_root / rel for rel in self._project_roots]
        fp = self._roots_fingerprint(roots)
        if not force and self._last_project_repo_root == repo_root and self._project_root_fps.get(repo_root) == fp:
            return
        self._last_project_repo_root = repo_root
        self._project_root_fps[repo_root] = fp
        discovered = discover_python_skills(skill_roots=[], project_roots=self._project_roots, cwd=cwd)
        normalized = [
            {**asdict(entry), "source_root": os.path.realpath(entry.source_root)}
            for entry in discovered
        ]
        by_name: dict[str, list[dict[str, Any]]] = {}
        for item in normalized:
            by_name.setdefault(item["import_name"], []).append(item)
        updates: list[dict[str, Any]] = []
        for name, group in by_name.items():
            existing = self._entries.get(name)
            if existing is None or name in self._conflicts or len(group) > 1:
                updates.extend(group)
                continue
            item = group[0]
            if existing.get("directory") != item.get("directory") or existing.get("source_root") != item.get("source_root"):
                updates.append(item)
        if updates:
            await self._register_and_bind_missing(updates, allow_override=True)

    async def _sync_skill_roots(self, *, force: bool = False) -> None:
        if not self._skill_roots:
            return
        fp = self._skill_roots_fingerprint()
        if not force and fp == self._last_skill_roots_fp:
            return
        self._last_skill_roots_fp = fp
        discovered = discover_python_skills(skill_roots=self._skill_roots, project_roots=[], cwd=None)
        missing = [
            {**asdict(entry), "source_root": os.path.realpath(entry.source_root)}
            for entry in discovered
            if entry.import_name not in self._entries and entry.import_name not in self._conflicts
        ]
        if missing:
            await self._register_and_bind_missing(missing)

    async def _sync_for_lookup(self, import_name: str) -> None:
        key = import_name.split(".", 1)[0].replace("-", "_")
        force = key not in self._entries
        await self._sync_project_cwd(force=force)
        if key not in self._entries:
            await self._sync_skill_roots(force=True)

    async def _prepare_all(self) -> None:
        for name, entry in self._entries.items():
            if name not in self._failed:
                await self._prepare_entry(entry)

    def _bind_all(self) -> dict[str, Any]:
        for name, entry in self._entries.items():
            if name not in self._failed:
                try:
                    self._import_entry(entry)
                except Exception as exc:
                    self._failed[name] = f"{type(exc).__name__}: {exc}"
        return {"loaded": sorted(self._loaded), "failed": self._failed.copy()}

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        if name in self._conflicts:
            raise AttributeError(f"Skill {name!r} was not loaded due to duplicate conflict")
        if name in self._failed:
            raise AttributeError(self._failure(name, name))
        if name in self._loaded:
            return self._loaded[name]
        matches = difflib.get_close_matches(name.replace("-", "_"), sorted(self._entries), n=3, cutoff=0.45)
        did_you_mean = f" Did you mean: {', '.join(matches)}?" if matches else ""
        raise AttributeError(f"No Python skill named {name!r}.{did_you_mean} {_SKILL_LOOKUP_HINT}")

    def _failure(self, key: str, display_name: str) -> str:
        if self._entries[key].get("document_error"):
            return f"Skill {display_name!r} has invalid instructions: {self._failed[key]}"
        return (f"Skill {display_name!r} is unavailable: {self._failed[key]}. "
                f"Check its requirements and import with `await skills.ensure({display_name!r})`.")

    def __dir__(self) -> list[str]:
        return sorted((self._loaded.keys() - self._failed.keys()) | {"list", "describe", "ensure", "retry", "reload"})

    def __repr__(self) -> str:
        loaded = sorted(self._loaded)
        shown = ", ".join(loaded[:8])
        if len(loaded) > 8:
            shown += f", +{len(loaded) - 8} more"
        parts = [f"{len(loaded)} loaded" + (f" ({shown})" if shown else "")]
        if self._failed:
            parts.append(f"{len(self._failed)} failed")
        return f"<skills: {', '.join(parts)}; await skills.list() / skills.describe(name) / skills.ensure(name) / skills.reload(name)>"

    async def list(self) -> list[dict[str, Any]]:
        await self._sync_project_cwd()
        await self._sync_skill_roots()
        records = list(self._entries.items())
        for name, candidates in self._conflicts.items():
            records.extend((name, entry) for entry in candidates)
        rows: list[dict[str, Any]] = []
        for name, entry in sorted(records, key=lambda item: item[0]):
            row: dict[str, Any] = {
                "import_name": name,
                "name": entry["name"],
                "description": entry["description"],
                "directory": entry["directory"],
                **({"status": "failed", "error": self._failed[name]} if name in self._failed else {"status": "loaded"}),
            }
            if name in self._loaded and name not in self._failed:
                loaded_mtime = self._loaded_mtimes.get(name, 0.0)
                current_mtime = self._source_tree_mtime(entry["source_root"], name)
                if loaded_mtime > 0.0 and current_mtime > loaded_mtime:
                    row["stale"] = True
            rows.append(row)
        return SkillList(rows)

    def _lookup(self, import_name: str) -> dict[str, Any]:
        key = import_name.replace("-", "_")
        conflicts = self._conflicts.get(key, [])
        if any(import_name in (record["name"], record["import_name"]) for record in conflicts):
            raise KeyError(f"Skill {import_name!r} was not loaded due to duplicate definitions of {key!r}")
        entry = self._entries.get(key)
        if entry is None or import_name not in (entry["name"], entry["import_name"]):
            if "." in import_name:
                prefix = import_name.split(".", 1)[0]
                base_entry = self._entries.get(prefix.replace("-", "_"))
                if base_entry is not None and prefix in (base_entry["name"], base_entry["import_name"]):
                    raise KeyError(
                        f"Unknown skill {import_name!r} (looks like '<skill>.<attr>'). "
                        f"Pass the skill name only to await skills.describe({base_entry['name']!r}); "
                        f"inspect attributes via dir(skills.{base_entry['import_name']}) or inspect.signature()."
                    )
            raise KeyError(f"Unknown skill {import_name!r}. {_SKILL_LOOKUP_HINT}")
        return entry

    async def ensure(self, import_name: str) -> dict[str, Any]:
        """Check a selected skill's requirements and make it available without calling its functions."""
        await self._sync_for_lookup(import_name)
        try:
            entry = self._lookup(import_name)
        except KeyError as exc:
            return {"import_name": import_name, "status": "failed", "reason": exc.args[0], "changed": [], "stale": []}
        key = entry["import_name"]
        if entry.get("document_error"):
            return {"import_name": key, "status": "failed", "reason": self._failed[key], "changed": [], "stale": []}
        importlib.invalidate_caches()
        return await self._prepare_entry(entry, bind=True)

    async def retry(self, import_name: str) -> dict[str, str]:
        """Retry one failed import from the source selected when this kernel started."""
        await self._sync_project_cwd()
        entry = self._lookup(import_name)
        key = entry["import_name"]
        if key in self._loaded and key not in self._failed:
            return {"import_name": key, "status": "already_loaded"}
        if entry.get("document_error"):
            raise ValueError(f"Cannot retry {import_name!r}: {self._failed[key]}")
        importlib.invalidate_caches()
        await self._prepare_entry(entry, bind=True, raise_on_error=True)
        return {"import_name": key, "status": "loaded"}

    def _refresh_entry_metadata(self, entry: dict[str, Any]) -> dict[str, Any]:
        directory = Path(entry["directory"])
        if not directory.is_dir():
            return entry
        refreshed = _discover_entry(directory, directory.name, bool(entry.get("is_project")))
        if refreshed is None or refreshed.import_name != entry["import_name"]:
            return entry
        if refreshed.document_error is not None and not entry.get("document_error"):
            return entry
        updated = {**asdict(refreshed), "source_root": os.path.realpath(refreshed.source_root)}
        self._entries[entry["import_name"]] = updated
        if updated.get("document_error"):
            self._failed[entry["import_name"]] = (
                f"{updated['document_error']}. Fix the instructions and call `await skills.reload({updated['name']!r})`."
            )
        return updated

    async def reload(self, import_name: str) -> dict[str, Any]:
        """Evict cached modules for one skill, re-parse metadata/deps, and re-import its latest source files."""
        await self._sync_for_lookup(import_name)
        try:
            entry = self._lookup(import_name)
        except KeyError as exc:
            return {"import_name": import_name, "status": "failed", "reason": exc.args[0]}
        entry = self._refresh_entry_metadata(entry)
        key = entry["import_name"]
        if entry.get("document_error"):
            reason = self._failed.get(key, entry["document_error"])
            if self._on_retry is not None:
                self._on_retry(key, reason)
            return {"import_name": key, "name": entry["name"], "status": "failed", "reason": reason}
        evicted = self._evict_skill_modules(key, entry)
        try:
            dep_receipt = await self._prepare_dependencies(Path(entry["directory"]))
            if dep_receipt["status"] != "ready":
                reason = dep_receipt.get("reason") or f"dependency preparation returned {dep_receipt['status']}"
                self._failed[key] = reason
                if self._on_retry is not None:
                    self._on_retry(key, reason)
                return {"import_name": key, "name": entry["name"], **dep_receipt}
            self._import_entry(entry)
        except Exception as exc:
            reason = str(exc) or type(exc).__name__
            self._failed[key] = reason
            if self._on_retry is not None:
                self._on_retry(key, reason)
            return {"import_name": key, "name": entry["name"], "status": "failed", "reason": reason}
        if self._on_retry is not None:
            self._on_retry(key, None)
        mod = self._loaded[key]
        exports = [name for name in dir(mod) if not name.startswith("_")]
        return {
            "import_name": key,
            "name": entry["name"],
            "status": "reloaded",
            "reloaded_modules": evicted,
            "exports": exports[:40],
        }

    @staticmethod
    def _resolve_doc_path(entry: dict[str, Any]) -> Path:
        doc_path = entry.get("doc_path")
        if isinstance(doc_path, str) and doc_path:
            return Path(doc_path)
        directory = Path(entry["directory"])
        standard = directory / "SKILL.md"
        # Prefer single-doc SKILL.md; fall back to PYSKILL.md only if SKILL.md is absent.
        return standard if standard.is_file() else directory / "PYSKILL.md"

    async def describe(self, import_name: str) -> dict[str, Any]:
        await self._sync_for_lookup(import_name)
        entry = self._lookup(import_name)
        key = entry["import_name"]
        if key in self._failed:
            raise KeyError(self._failure(key, import_name))
        document = self._resolve_doc_path(entry)
        try:
            doc = document.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError) as exc:
            raise RuntimeError(f"Cannot read skill instructions at {document}: {exc}") from exc
        return SkillDoc({
            "import_name": entry["import_name"],
            "name": entry["name"],
            "directory": entry["directory"],
            "doc_path": str(document),
            "documentation": doc,
        })


def install_skills_import_guard(ns: dict[str, Any], skills_ns: _SkillsNamespace) -> None:
    """Ensure `import skills` / `import skills.<name>` inside a cell uses the live `skills` namespace."""
    original = getattr(builtins.__import__, "__repl_core_original__", builtins.__import__)

    def _resolve_dotted(name: str) -> Any:
        target: Any = skills_ns
        for part in name.split(".")[1:]:
            try:
                target = getattr(target, part)
            except AttributeError:
                if hasattr(target, "__path__") and getattr(target, "__name__", None):
                    target = importlib.import_module(f"{target.__name__}.{part}")
                    continue
                raise
        return target

    def __import__(
        name: str,
        globals: dict[str, Any] | None = None,
        locals: dict[str, Any] | None = None,
        fromlist: tuple[str, ...] | None = (),
        level: int = 0,
    ) -> Any:
        if (name != "skills" and not name.startswith("skills.")) or level != 0 or globals is not ns:
            return original(name, globals, locals, fromlist, level)
        try:
            target = _resolve_dotted(name)
        except AttributeError as exc:
            raise ModuleNotFoundError(f"No module named {name!r}: {exc}", name=name) from None
        for item in fromlist or ():
            if item == "*":
                continue
            try:
                getattr(target, item)
            except AttributeError as exc:
                if hasattr(target, "__path__") and getattr(target, "__name__", None):
                    try:
                        importlib.import_module(f"{target.__name__}.{item}")
                        continue
                    except ImportError:
                        pass
                raise ImportError(f"cannot import name {item!r} from {name!r}: {exc}", name=name) from None
        return skills_ns if not fromlist else target

    __import__.__repl_core_original__ = original  # type: ignore[attr-defined]
    builtins.__import__ = __import__
