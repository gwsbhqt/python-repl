"""Tests for the generic `skills.*` namespace loader and import guard."""

from __future__ import annotations

import asyncio
import builtins
from dataclasses import asdict
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, call, patch

from python_repl_core import panel_preview
from python_repl_core.introspect import measure_size
from python_repl_core.preview import preview
from python_repl_core.skill_discovery import discover_python_skills
from python_repl_core.skill_listing import SkillList, SkillPage
from python_repl_core.skills_runtime import _SkillsNamespace, install_skills_import_guard


class SkillListDisplayTests(unittest.TestCase):
    def test_list_and_page_remain_inspectable_containers(self) -> None:
        rows = [{"name": "example-reader", "status": "available", "description": "fixture detail"}]
        for value in (SkillList(rows), SkillPage(items=rows, total=1, next_cursor=None)):
            with self.subTest(value=type(value).__name__):
                self.assertEqual(measure_size(value)["length"], len(value))
                self.assertIn("fixture detail", preview(value)["text"])
                inspected = panel_preview.preview({"catalog": value}, "catalog", 1, 1)
                self.assertEqual(inspected["kind"], "json")
                self.assertIn("example-reader", str(inspected["value"]))

    def test_long_failure_reasons_and_names_are_bounded_without_losing_rows(self) -> None:
        rows = SkillList({"name": f"skill-{i}", "status": "loaded"} for i in range(60))
        rows.append({"name": "broken", "status": "failed", "error": "one\n" + "界" * 5000})
        text = str(rows)
        self.assertLess(text.index("Unavailable"), text.index("Available"))
        self.assertIn("(+48 more)", text)
        self.assertLess(len(text.encode()), 500)
        self.assertEqual(len(rows[-1]["error"]), 5004)


def preload(namespace, entries):
    namespace._register_all(entries)
    asyncio.run(namespace._prepare_all())
    return namespace._bind_all()


class SkillsImportGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_import = builtins.__import__
        self._orig_path = list(sys.path)
        self._orig_modules = set(sys.modules)
        self.addCleanup(self._restore_env)

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

        pkg = self.root / "fixture-reader" / "src" / "fixture_reader"
        sub = pkg / "nested"
        sub.mkdir(parents=True)
        (pkg / "__init__.py").write_text("ANSWER = 42\n", encoding="utf-8")
        (sub / "__init__.py").write_text("VALUE = 99\n", encoding="utf-8")
        (self.root / "fixture-reader" / "SKILL.md").write_text("# fixture-reader\n", encoding="utf-8")

        self.skills_ns = _SkillsNamespace()
        report = preload(self.skills_ns, [
            {
                "name": "fixture-reader",
                "import_name": "fixture_reader",
                "description": "Fixture",
                "directory": str(self.root / "fixture-reader"),
                "source_root": str(self.root / "fixture-reader" / "src"),
                "doc_path": str(self.root / "fixture-reader" / "SKILL.md"),
                "is_project": False,
            }
        ])
        self.assertEqual(report["failed"], {})
        self.ns: dict = {"__builtins__": builtins, "skills": self.skills_ns}
        install_skills_import_guard(self.ns, self.skills_ns)

    def _restore_env(self) -> None:
        builtins.__import__ = self._orig_import
        sys.path[:] = self._orig_path
        for name in list(sys.modules):
            if name not in self._orig_modules:
                sys.modules.pop(name, None)

    def test_ensure_rechecks_loaded_modules_without_importing_them_again(self) -> None:
        entry = self.skills_ns._entries["fixture_reader"]
        directory = Path(entry["directory"])
        ready = {"status": "ready", "changed": [], "stale": []}
        failed = {**ready, "status": "failed", "reason": "missing fixture library"}
        stale = {**ready, "status": "restart_required", "stale": ["fixture_lib"], "reason": "restart this kernel"}
        prepare = AsyncMock(side_effect=[ready, failed, stale, ready, asyncio.CancelledError("caller cancelled")])
        updates = []
        ns = _SkillsNamespace(prepare_dependencies=prepare, on_retry=lambda key, reason: updates.append((key, reason)))
        preload(ns, [entry])
        original = ns.fixture_reader
        with patch("importlib.import_module", side_effect=AssertionError("already imported")):
            for expected in (failed, stale):
                result = asyncio.run(ns.ensure("fixture-reader"))
                self.assertEqual(result, {"import_name": "fixture_reader", **expected})
                self.assertNotIn("fixture_reader", dir(ns))
                with self.assertRaisesRegex(AttributeError, expected["reason"]):
                    ns.fixture_reader
            self.assertEqual(asyncio.run(ns.ensure("fixture_reader")), {"import_name": "fixture_reader", **ready})
            with self.assertRaisesRegex(asyncio.CancelledError, "caller cancelled"):
                asyncio.run(ns.ensure("fixture_reader"))
        self.assertIs(ns.fixture_reader, original)
        self.assertEqual(prepare.await_args_list, [call(directory)] * 5)
        self.assertEqual(updates, [("fixture_reader", failed["reason"]), ("fixture_reader", stale["reason"]),
                                   ("fixture_reader", None)])

    def test_only_the_selected_valid_source_reaches_dependency_preparation(self) -> None:
        entry = self.skills_ns._entries["fixture_reader"]
        prepare = AsyncMock(return_value={"status": "ready", "changed": [], "stale": []})
        ns = _SkillsNamespace(prepare_dependencies=prepare)
        obsolete = {**entry, "directory": str(self.root / "shadowed")}

        def other(name, **fields):
            return {**entry, "name": name, "import_name": name.replace("-", "_"), **fields}

        broken = other("broken-doc", document_error="invalid instructions")
        duplicate = other("duplicate")
        missing = other("absent-source")
        # The current interpreter already has a built-in module with this name.
        builtin = other("sys")
        (Path(entry["source_root"]) / "sys.py").write_text("raise AssertionError('wrong source')")
        report = preload(ns, [obsolete, {**entry, "is_project": True}, broken, duplicate,
                                               duplicate, missing, builtin])
        self.assertEqual(report["loaded"], ["fixture_reader"])
        for name in ("broken-doc", "duplicate", "absent-source", "sys", "not-discovered"):
            with self.subTest(skill=name):
                receipt = asyncio.run(ns.ensure(name))
                self.assertEqual(receipt["status"], "failed")
                self.assertTrue(receipt["reason"])
        prepare.assert_awaited_once_with(Path(entry["directory"]))

    def test_supports_bare_from_and_dotted_skill_imports(self) -> None:
        exec("import skills", self.ns)
        self.assertIs(self.ns["skills"], self.skills_ns)

        exec("import skills.fixture_reader", self.ns)
        self.assertEqual(self.ns["skills"].fixture_reader.ANSWER, 42)

        exec("import skills.fixture_reader as reader", self.ns)
        self.assertEqual(self.ns["reader"].ANSWER, 42)

        exec("from skills import fixture_reader", self.ns)
        self.assertEqual(self.ns["fixture_reader"].ANSWER, 42)

        exec("from skills.fixture_reader import ANSWER", self.ns)
        self.assertEqual(self.ns["ANSWER"], 42)

        exec("import skills.fixture_reader.nested as nested", self.ns)
        self.assertEqual(self.ns["nested"].VALUE, 99)

        exec("from skills.fixture_reader.nested import VALUE", self.ns)
        self.assertEqual(self.ns["VALUE"], 99)

        exec("from skills.fixture_reader import nested as nested2", self.ns)
        self.assertEqual(self.ns["nested2"].VALUE, 99)

    def test_missing_skill_or_attribute_raises_standard_import_errors(self) -> None:
        with self.assertRaises(ModuleNotFoundError):
            exec("import skills.missing_skill", self.ns)

        with self.assertRaises(ModuleNotFoundError):
            exec("from skills.missing_skill import x", self.ns)

        with self.assertRaises(ImportError):
            exec("from skills import missing_skill", self.ns)

        with self.assertRaises(ImportError):
            exec("from skills.fixture_reader import NOT_THERE", self.ns)


    def test_unknown_skill_points_to_the_kernel_catalog_and_project_directory(self) -> None:
        for lookup in (self.skills_ns.describe, self.skills_ns.retry):
            with self.subTest(lookup=lookup.__name__):
                with self.assertRaisesRegex(KeyError, "Unknown skill 'missing_skill'") as error:
                    asyncio.run(lookup("missing_skill"))
                self.assertIn("await skills.list()", str(error.exception))
                self.assertIn("project directory", str(error.exception))

        with self.assertRaisesRegex(AttributeError, "No Python skill named 'missing_skill'") as error:
            self.skills_ns.missing_skill
        self.assertIn("await skills.list()", str(error.exception))
        self.assertIn("project directory", str(error.exception))

    def test_known_name_returns_instructions_and_duplicate_keeps_its_own_error(self) -> None:
        result = asyncio.run(self.skills_ns.describe("fixture-reader"))
        self.assertEqual(result["documentation"], "# fixture-reader\n")
        self.assertIn("── skill fixture-reader", repr(result))
        self.assertEqual(result[:10], repr(result)[:10])
        self.assertIn("# fixture-reader", result[-30:])
        self.assertIn("# fixture-reader", repr(result))
        self.assertEqual(measure_size(result)["length"], len(result))
        self.assertFalse(preview(result)["unsupported"])
        self.assertIn("1 loaded (fixture_reader)", repr(self.skills_ns))

        first = self.skills_ns._entries["fixture_reader"]
        other = self.root / "another-location" / "fixture-reader"
        second = {
            **first,
            "directory": str(other),
            "source_root": str(other / "src"),
            "doc_path": str(other / "SKILL.md"),
        }
        duplicate = _SkillsNamespace()
        preload(duplicate, [first, second])
        listed = asyncio.run(duplicate.list())
        self.assertEqual({row["directory"] for row in listed}, {first["directory"], second["directory"]})
        self.assertTrue(all(row["status"] == "failed" for row in listed))
        self.assertIn("Ambiguous duplicate skill", str(listed))
        with self.assertRaisesRegex(KeyError, "duplicate definitions") as error:
            asyncio.run(duplicate.describe("fixture-reader"))
        self.assertNotIn("await skills.list()", str(error.exception))


    def test_reload_picks_up_source_edits_and_list_marks_stale(self) -> None:
        import os
        pkg_dir = self.root / "reloadable-reader"
        pkg = pkg_dir / "src" / "reloadable_reader"
        pkg.mkdir(parents=True, exist_ok=True)
        (pkg_dir / "SKILL.md").write_text("# reloadable-reader\n", encoding="utf-8")
        init_file = pkg / "__init__.py"
        sub_file = pkg / "_helper.py"
        sub_file.write_text("VALUE = 1\n", encoding="utf-8")
        init_file.write_text("from ._helper import VALUE\ndef greet(): return f'v{VALUE}'\n", encoding="utf-8")
        entry = {
            "name": "reloadable-reader",
            "import_name": "reloadable_reader",
            "description": "Reloadable",
            "directory": str(pkg_dir),
            "source_root": str(pkg_dir / "src"),
            "doc_path": str(pkg_dir / "SKILL.md"),
            "is_project": False,
        }
        first_ns = _SkillsNamespace()
        report = preload(first_ns, [entry])
        self.assertEqual(report["loaded"], ["reloadable_reader"])
        self.assertEqual(first_ns.reloadable_reader.greet(), "v1")
        initial_rows = asyncio.run(first_ns.list())
        self.assertNotIn("stale", initial_rows[0])
        old_mtime = sub_file.stat().st_mtime
        sub_file.write_text("VALUE = 2\n", encoding="utf-8")
        os.utime(sub_file, (old_mtime + 5.0, old_mtime + 5.0))
        init_file.write_text("from ._helper import VALUE\ndef greet(): return f'v{VALUE}'\ndef added(): return 'ok'\n", encoding="utf-8")
        os.utime(init_file, (old_mtime + 5.0, old_mtime + 5.0))
        stale_rows = asyncio.run(first_ns.list())
        self.assertTrue(stale_rows[0].get("stale"))
        reloaded = asyncio.run(first_ns.reload("reloadable-reader"))
        self.assertEqual(reloaded["status"], "reloaded")
        self.assertIn("reloadable_reader", reloaded["reloaded_modules"])
        self.assertIn("added", reloaded["exports"])
        self.assertEqual(first_ns.reloadable_reader.greet(), "v2")
        self.assertEqual(first_ns.reloadable_reader.added(), "ok")
        fresh_rows = asyncio.run(first_ns.list())
        self.assertNotIn("stale", fresh_rows[0])
        missing = asyncio.run(first_ns.reload("missing-skill"))
        self.assertEqual(missing["status"], "failed")
        self.assertIn("Unknown skill", missing["reason"])

    def test_reload_evicts_private_sibling_helper_modules(self) -> None:
        helper_pkg = self.root / "_shared_core" / "src" / "shared_core"
        helper_pkg.mkdir(parents=True, exist_ok=True)
        (helper_pkg / "__init__.py").write_text("TAG = 'h1'\n", encoding="utf-8")
        pkg_dir = self.root / "shared-reader"
        pkg = pkg_dir / "src" / "shared_reader"
        pkg.mkdir(parents=True, exist_ok=True)
        (pkg_dir / "SKILL.md").write_text("# shared-reader\n", encoding="utf-8")
        (pkg / "__init__.py").write_text(
            "import sys\nfrom pathlib import Path\n"
            "sys.path.insert(0, str(Path(__file__).resolve().parents[3] / '_shared_core' / 'src'))\n"
            "from shared_core import TAG\n"
            "def tag(): return TAG\n",
            encoding="utf-8",
        )
        entry = {
            "name": "shared-reader",
            "import_name": "shared_reader",
            "description": "Shared",
            "directory": str(pkg_dir),
            "source_root": str(pkg_dir / "src"),
            "doc_path": str(pkg_dir / "SKILL.md"),
            "is_project": False,
        }
        ns = _SkillsNamespace()
        preload(ns, [entry])
        self.assertEqual(ns.shared_reader.tag(), "h1")
        (helper_pkg / "__init__.py").write_text("TAG = 'h2'\n", encoding="utf-8")
        reloaded = asyncio.run(ns.reload("shared-reader"))
        self.assertEqual(reloaded["status"], "reloaded")
        self.assertIn("shared_core", reloaded["reloaded_modules"])
        self.assertEqual(ns.shared_reader.tag(), "h2")

    def test_discovery_and_describe_support_single_skill_md_and_legacy_pyskill_fallback(self) -> None:
        skills_root = self.root / "discovered"
        single = skills_root / "single-doc"
        (single / "src" / "single_doc").mkdir(parents=True)
        (single / "src" / "single_doc" / "__init__.py").write_text("OK = True\n", encoding="utf-8")
        (single / "SKILL.md").write_text("---\nname: single-doc\ndescription: Single doc skill\n---\n# single-doc\n", encoding="utf-8")

        legacy = skills_root / "legacy-doc"
        (legacy / "src" / "legacy_doc").mkdir(parents=True)
        (legacy / "src" / "legacy_doc" / "__init__.py").write_text("OK = True\n", encoding="utf-8")
        (legacy / "PYSKILL.md").write_text("---\nname: legacy-doc\ndescription: Legacy py\n---\n# py\n", encoding="utf-8")

        cli_only = skills_root / "cli-only"
        cli_only.mkdir(parents=True)
        (cli_only / "SKILL.md").write_text("---\nname: cli-only\ndescription: CLI only\n---\n# cli\n", encoding="utf-8")

        discovered = {e.name: e for e in discover_python_skills(skill_roots=[skills_root])}
        self.assertEqual(set(discovered), {"single-doc", "legacy-doc"})
        self.assertEqual(discovered["single-doc"].doc_path, str(single / "SKILL.md"))
        self.assertEqual(discovered["legacy-doc"].doc_path, str(legacy / "PYSKILL.md"))

        ns = _SkillsNamespace()
        preload(ns, [
            {
                "name": e.name,
                "import_name": e.import_name,
                "description": e.description,
                "directory": e.directory,
                "source_root": e.source_root,
                "is_project": e.is_project,
            }
            for e in discovered.values()
        ])
        single_doc = asyncio.run(ns.describe("single-doc"))
        self.assertEqual(single_doc["doc_path"], str(single / "SKILL.md"))
        self.assertIn("# single-doc", single_doc["documentation"])
        legacy_doc = asyncio.run(ns.describe("legacy-doc"))
        self.assertEqual(legacy_doc["doc_path"], str(legacy / "PYSKILL.md"))
        self.assertIn("# py", legacy_doc["documentation"])

    def test_dotted_skill_lookup_and_close_skill_name_hints(self) -> None:
        with self.assertRaisesRegex(KeyError, r"looks like '<skill>\.<attr>'") as err:
            asyncio.run(self.skills_ns.describe("fixture-reader.read_sample"))
        msg = str(err.exception)
        self.assertIn("await skills.describe('fixture-reader')", msg)
        self.assertIn("dir(skills.fixture_reader)", msg)

        with self.assertRaisesRegex(AttributeError, "Did you mean: fixture_reader") as err2:
            self.skills_ns.fixture_readr
        self.assertIn("await skills.list()", str(err2.exception))

    def test_os_chdir_into_repo_discovers_project_skills_on_lookup_and_list(self) -> None:
        repo = self.root / "late-repo"
        (repo / ".git").mkdir(parents=True)
        skill = repo / ".agents" / "skills" / "late-skill"
        (skill / "src" / "late_skill").mkdir(parents=True)
        (skill / "SKILL.md").write_text("---\nname: late-skill\ndescription: Late project skill\n---\n# late\n", encoding="utf-8")
        (skill / "src" / "late_skill" / "__init__.py").write_text("PING = 'late-ok'\n", encoding="utf-8")

        orig_cwd = Path.cwd()
        self.addCleanup(os.chdir, orig_cwd)
        os.chdir(self.root)
        ns = _SkillsNamespace(project_roots=[Path(".agents") / "skills"])
        preload(ns, [])
        self.assertEqual([r["name"] for r in asyncio.run(ns.list())], [])

        os.chdir(repo)
        listed = asyncio.run(ns.list())
        self.assertEqual([r["name"] for r in listed], ["late-skill"])
        doc = asyncio.run(ns.describe("late-skill"))
        self.assertIn("# late", doc["documentation"])
        ensured = asyncio.run(ns.ensure("late-skill"))
        self.assertEqual(ensured["status"], "ready")
        self.assertEqual(ns.late_skill.PING, "late-ok")

    def test_global_skill_roots_discovers_late_skills_and_caches_unchanged_roots(self) -> None:
        global_root = self.root / "global-skills"
        global_root.mkdir()
        ns = _SkillsNamespace(skill_roots=[global_root])
        preload(ns, [])
        self.assertEqual([r["name"] for r in asyncio.run(ns.list())], [])

        with patch("python_repl_core.skills_runtime.discover_python_skills", wraps=discover_python_skills) as spy:
            asyncio.run(ns._sync_skill_roots())
            self.assertEqual(spy.call_count, 0)

        skill = global_root / "late-reader"
        (skill / "src" / "late_reader").mkdir(parents=True)
        (skill / "SKILL.md").write_text(
            "---\nname: late-reader\ndescription: Late global skill\n---\n# late-global\n",
            encoding="utf-8",
        )
        (skill / "src" / "late_reader" / "__init__.py").write_text("ANSWER = 42\n", encoding="utf-8")

        listed = asyncio.run(ns.list())
        self.assertEqual([r["name"] for r in listed], ["late-reader"])
        self.assertEqual(ns.late_reader.ANSWER, 42)

        pre_dir = global_root / "populated-later"
        pre_dir.mkdir()
        asyncio.run(ns.list())
        (pre_dir / "src" / "populated_later").mkdir(parents=True)
        (pre_dir / "SKILL.md").write_text(
            "---\nname: populated-later\ndescription: Populated later\n---\n# pop\n",
            encoding="utf-8",
        )
        (pre_dir / "src" / "populated_later" / "__init__.py").write_text("VALUE = 7\n", encoding="utf-8")

        # list() alone detects files added inside an already-existing skill subdir.
        listed_after = [r["name"] for r in asyncio.run(ns.list())]
        self.assertIn("populated-later", listed_after)
        doc = asyncio.run(ns.describe("populated-later"))
        self.assertIn("# pop", doc["documentation"])
        self.assertEqual(asyncio.run(ns.ensure("populated-later"))["status"], "ready")
        self.assertEqual(ns.populated_later.VALUE, 7)
        self.assertEqual(asyncio.run(ns.reload("populated-later"))["status"], "reloaded")

    def test_mid_session_project_skill_and_reload_recovers_document_error_and_preps_deps(self) -> None:
        repo = self.root / "live-repo"
        (repo / ".git").mkdir(parents=True)
        orig_cwd = Path.cwd()
        self.addCleanup(os.chdir, orig_cwd)
        os.chdir(repo)

        prep_calls: list[Path] = []

        async def fake_prep(directory: Path) -> dict:
            prep_calls.append(directory)
            return {"status": "ready", "changed": [], "stale": []}

        ns = _SkillsNamespace(project_roots=[Path(".agents") / "skills"], prepare_dependencies=fake_prep)
        preload(ns, [])
        self.assertEqual(asyncio.run(ns.list()), [])

        # Create a project skill mid-session inside the ALREADY-scanned repo with broken frontmatter.
        skill = repo / ".agents" / "skills" / "mid-skill"
        (skill / "src" / "mid_skill").mkdir(parents=True)
        (skill / "SKILL.md").write_text("---\nname: mid-skill\n---\nmissing description\n", encoding="utf-8")
        (skill / "src" / "mid_skill" / "__init__.py").write_text("VAL = 'ok'\n", encoding="utf-8")

        rows = asyncio.run(ns.list())
        self.assertEqual([(r["name"], r["status"]) for r in rows], [("mid-skill", "failed")])

        # Fix SKILL.md and call reload() -> clears document_error, runs prepare_dependencies, and binds module.
        (skill / "SKILL.md").write_text(
            "---\nname: mid-skill\ndescription: Fixed mid-session\n---\n# fixed\n",
            encoding="utf-8",
        )
        reloaded = asyncio.run(ns.reload("mid-skill"))
        self.assertEqual(reloaded["status"], "reloaded", reloaded)
        self.assertEqual(ns.mid_skill.VAL, "ok")
        self.assertTrue(any(p.resolve() == skill.resolve() for p in prep_calls))

    def test_switching_worktrees_overrides_same_name_skill_and_updates_reload_target(self) -> None:
        global_root = self.root / "global-skills"
        wt_a = self.root / "wt-a"
        wt_b = self.root / "wt-b"
        neutral = self.root / "neutral"
        neutral.mkdir()
        (wt_a / ".git").mkdir(parents=True)
        (wt_b / ".git").mkdir(parents=True)

        def _make_skill(base: Path, tag: str) -> Path:
            sk = base / "shared-tool"
            pkg = sk / "src" / "shared_tool"
            pkg.mkdir(parents=True)
            (sk / "SKILL.md").write_text(f"---\nname: shared-tool\ndescription: {tag}\n---\n# {tag}\n", encoding="utf-8")
            init = pkg / "__init__.py"
            init.write_text(f"def who(): return {tag!r}\n", encoding="utf-8")
            return init

        _make_skill(global_root, "global")
        _make_skill(wt_a / ".agents" / "skills", "wt-a")
        wt_b_init = _make_skill(wt_b / ".agents" / "skills", "wt-b")

        orig_cwd = Path.cwd()
        self.addCleanup(os.chdir, orig_cwd)
        os.chdir(neutral)

        initial = discover_python_skills(skill_roots=[global_root], project_roots=[Path(".agents") / "skills"], cwd=neutral)
        ns = _SkillsNamespace(skill_roots=[global_root], project_roots=[Path(".agents") / "skills"])
        preload(ns, [{**asdict(e), "source_root": os.path.realpath(e.source_root)} for e in initial])
        self.assertEqual(ns.shared_tool.who(), "global")

        os.chdir(wt_a)
        asyncio.run(ns.list())
        self.assertEqual(ns.shared_tool.who(), "wt-a")
        self.assertIn("# wt-a", asyncio.run(ns.describe("shared-tool"))["documentation"])

        os.chdir(wt_b)
        asyncio.run(ns.list())
        self.assertEqual(ns.shared_tool.who(), "wt-b")
        self.assertIn("# wt-b", asyncio.run(ns.describe("shared-tool"))["documentation"])

        wt_b_init.write_text("def who(): return 'wt-b-v2'\n", encoding="utf-8")
        reloaded = asyncio.run(ns.reload("shared-tool"))
        self.assertEqual(reloaded["status"], "reloaded", reloaded)
        self.assertEqual(ns.shared_tool.who(), "wt-b-v2")

        # Switching back to wt_a must re-override even though wt_a's fingerprint was cached earlier.
        os.chdir(wt_a)
        asyncio.run(ns.list())
        self.assertEqual(ns.shared_tool.who(), "wt-a")


if __name__ == "__main__":
    unittest.main()
