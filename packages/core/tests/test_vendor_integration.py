"""The seam between python-repl-core and the vendored Prime kernel."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import subprocess
import sys
import unittest
from pathlib import Path

CORE_ROOT = Path(__file__).resolve().parents[1]
VENDOR = CORE_ROOT / "vendor" / "prime"
COMPAT = CORE_ROOT / "src" / "python_repl_core" / "compat"

sys.dont_write_bytecode = True
sys.path.insert(0, str(COMPAT))
sys.path.insert(0, str(VENDOR))


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def recorded_hashes() -> dict[str, str]:
    text = (CORE_ROOT / "vendor" / "PROVENANCE.md").read_text(encoding="utf-8")
    return {m.group(1): m.group(2) for m in re.finditer(r"`(prime/[^`]+)`\s*\|\s*`([0-9a-f]{64})`", text)}


class UpstreamCoordinates(unittest.TestCase):
    def setUp(self) -> None:
        self.text = (CORE_ROOT / "vendor" / "PROVENANCE.md").read_text(encoding="utf-8")

    def test_records_a_full_length_commit_sha(self) -> None:
        self.assertRegex(self.text, r"`821925f705ce9f20ac8a9d5a0ff1ec834d89d01c`")

    def test_records_the_repository_url(self) -> None:
        self.assertIn("https://github.com/PrimeIntellect-ai/prime-agent", self.text)

    def test_every_permalink_is_pinned_to_the_commit(self) -> None:
        links = re.findall(r"https://[^\s)]*prime-agent[^\s)]*", self.text)
        self.assertTrue(links, "provenance must carry upstream links")
        for link in links:
            if link.rstrip("/").endswith("prime-agent"):
                continue
            with self.subTest(link=link):
                self.assertIn("821925f705ce9f20ac8a9d5a0ff1ec834d89d01c", link)


class VendorIsUnmodified(unittest.TestCase):
    def test_provenance_records_hashes(self) -> None:
        self.assertTrue(recorded_hashes(), "PROVENANCE.md must record file hashes")

    def test_vendored_files_match_their_recorded_hashes(self) -> None:
        for relative, expected in recorded_hashes().items():
            path = CORE_ROOT / "vendor" / relative
            with self.subTest(file=relative):
                self.assertTrue(path.is_file(), f"{relative} is recorded but missing")
                self.assertEqual(sha256(path), expected)

    def test_repl_py_still_imports_from_bash_unmodified(self) -> None:
        source = (VENDOR / "rlm" / "repl.py").read_text(encoding="utf-8")
        self.assertIn("from .bash import _kill_live_handles", source)

    def test_vendor_contains_upstream_files_only(self) -> None:
        present = sorted(e.name for e in (VENDOR / "rlm").iterdir() if not e.name.startswith("."))
        self.assertEqual(present, ["repl.md", "repl.py"])

    def test_vendor_has_no_init_so_rlm_stays_a_namespace_package(self) -> None:
        self.assertFalse((VENDOR / "rlm" / "__init__.py").exists())
        self.assertFalse((COMPAT / "rlm" / "__init__.py").exists())

    def test_our_shim_lives_outside_vendor(self) -> None:
        shim_path = COMPAT / "rlm" / "bash.py"
        self.assertTrue(shim_path.is_file())
        shim = shim_path.read_text(encoding="utf-8")
        self.assertIn("compatibility shim", shim.lower())
        self.assertNotIn("def bash(", shim)
        self.assertIn("__all__ = [\"_kill_live_handles\", \"_rehydrate_persistent_shells\"]", shim)

        factory_shim = (COMPAT / "rlm" / "factory.py").read_text(encoding="utf-8")
        self.assertIn("boot_arm_persisted_runs", factory_shim)
        file_guard_shim = (COMPAT / "rlm" / "file_guard.py").read_text(encoding="utf-8")
        for name in ("install", "enter_suppress", "exit_suppress", "suppress"):
            self.assertIn(name, file_guard_shim)

    def test_rlm_really_resolves_across_both_directories(self) -> None:
        import rlm
        portions = [Path(p).resolve() for p in rlm.__path__]
        self.assertIn((VENDOR / "rlm").resolve(), portions)
        self.assertIn((COMPAT / "rlm").resolve(), portions)

    def test_upstream_wins_when_both_portions_could_provide_a_module(self) -> None:
        import rlm.repl
        self.assertEqual(Path(rlm.repl.__file__).resolve(), (VENDOR / "rlm" / "repl.py").resolve())


class Protocol3SeamTests(unittest.TestCase):
    def setUp(self) -> None:
        env = {
            **os.environ,
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHON_REPL_OWNS_GROUP": "1",
            "PYTHONPATH": f"{VENDOR}{os.pathsep}{COMPAT}",
        }
        self.proc = subprocess.Popen(
            [sys.executable, "-u", "-m", "rlm.repl", "--protocol", "3"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        assert self.proc.stdin and self.proc.stdout
        ready = json.loads(self.proc.stdout.readline())
        self.assertEqual(ready["event"], "ready")

    def tearDown(self) -> None:
        if self.proc.stdin:
            self.proc.stdin.close()
        if self.proc.stdout:
            self.proc.stdout.close()
        if self.proc.stderr:
            self.proc.stderr.close()
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=2)

    def run_cell(self, cell_id: str, code: str) -> list[dict]:
        assert self.proc.stdin and self.proc.stdout
        self.proc.stdin.write(json.dumps({"type": "execute", "id": cell_id, "code": code}) + "\n")
        self.proc.stdin.flush()
        events = []
        while True:
            line = self.proc.stdout.readline()
            self.assertTrue(line, "kernel exited prematurely")
            ev = json.loads(line)
            events.append(ev)
            if ev.get("event") == "done":
                return events

    def test_real_exception_type_and_current_cell(self) -> None:
        events = self.run_cell("e1", "1/0")
        errors = [e for e in events if e["event"] == "error"]
        self.assertEqual(errors[0]["ename"], "ZeroDivisionError")
        events2 = self.run_cell("cellid", "import rlm.repl as _r; print(_r.current_cell_id(), _r.teardown_started())")
        text = "".join(e.get("text", "") for e in events2 if e["event"] == "stdout")
        self.assertIn("cellid False", text)

    def test_runtime_bootstrap_and_missing_restore_compat_seams(self) -> None:
        assert self.proc.stdin and self.proc.stdout
        self.proc.stdin.write(json.dumps({
            "type": "execute",
            "id": "boot-1",
            "code": "boot_ok = True",
            "runtime_bootstrap": True,
        }) + "\n")
        self.proc.stdin.flush()
        done_exec = None
        while True:
            ev = json.loads(self.proc.stdout.readline())
            if ev.get("event") == "done" and ev.get("id") == "boot-1":
                done_exec = ev
                break
        self.assertEqual(done_exec["status"], "ok")

        self.proc.stdin.write(json.dumps({
            "type": "restore",
            "id": "restore-1",
            "path": "/nonexistent/snapshot/path.dill",
        }) + "\n")
        self.proc.stdin.flush()
        done_restore = None
        while True:
            ev = json.loads(self.proc.stdout.readline())
            if ev.get("event") == "done" and ev.get("id") == "restore-1":
                done_restore = ev
                break
        self.assertEqual(done_restore["status"], "ok")


class PrivateSeamContracts(unittest.TestCase):
    def test_panel_state_dead_module_is_removed(self) -> None:
        self.assertFalse((CORE_ROOT / "src" / "python_repl_core" / "panel_state.py").exists())

    def test_prime_private_symbols_and_signatures_match_seam(self) -> None:
        import rlm.repl as repl

        # Inspect pristine AST from vendored repl.py so in-process monkey-patches
        # (e.g. install_snapshot_names from earlier tests) cannot mask or break checks.
        tree = ast.parse((VENDOR / "rlm" / "repl.py").read_text(encoding="utf-8"))
        top_level_funcs: dict[str, tuple[str, ...]] = {}
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                args = node.args
                names = [
                    *(a.arg for a in args.posonlyargs),
                    *(a.arg for a in args.args),
                    *(a.arg for a in args.kwonlyargs),
                ]
                top_level_funcs[node.name] = tuple(names)

        expected_signatures: dict[str, tuple[str, ...]] = {
            "_snapshot_state": ("ns", "path", "manifest_path", "max_bytes", "max_variable_bytes", "prune_oversized", "committed"),
            "_restore_state": ("ns", "path", "committed", "max_bytes", "max_variable_bytes"),
            "_revive_with_live_globals": ("value", "ns", "backfill", "memo"),
            "_read_snapshot_records": ("fh", "max_bytes", "max_variable_bytes"),
            "_snapshot_unpickler": ("dill",),
            "_error_event": ("cell_id", "exc"),
            "_compile_cell": ("code", "filename"),
            "_list_names": ("ns",),
            "_safe_str": ("exc",),
        }
        for name, params in expected_signatures.items():
            with self.subTest(symbol=name):
                self.assertIn(name, top_level_funcs)
                self.assertEqual(top_level_funcs[name], params)
                self.assertTrue(callable(getattr(repl, name)))

        self.assertIsInstance(repl._SNAPSHOT_MAGIC, bytes)
        self.assertIsInstance(repl._ALWAYS_SKIP, set)
        self.assertIsInstance(repl._RESTORE_SKIP, set)
        self.assertIsInstance(repl._RestoredFileStub, type)
        self.assertTrue(hasattr(repl, "_last_snapshot_target"))

    def test_prime_seam_module_exports_expected_interface(self) -> None:
        from python_repl_core import _prime_seam

        for name in (
            "list_user_names",
            "get_always_skip",
            "get_restore_skip",
            "set_always_skip",
            "update_restore_skip",
            "clear_last_snapshot_target",
            "call_snapshot_state",
            "wrap_error_event",
            "wrap_compile_cell",
        ):
            with self.subTest(export=name):
                self.assertTrue(callable(getattr(_prime_seam, name)))

    def test_idle_kernel_coros_covers_all_non_cell_create_task_coroutines(self) -> None:
        from python_repl_core import idle

        tree = ast.parse((VENDOR / "rlm" / "repl.py").read_text(encoding="utf-8"))
        spawned: set[str] = set()
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "create_task"
                and node.args
                and isinstance(node.args[0], ast.Call)
                and isinstance(node.args[0].func, ast.Name)
            ):
                spawned.add(node.args[0].func.id)
        # Active execution tasks (`_run_codes` and `_handle_state.<locals>.run`) are current work, not idle kernel coros.
        long_lived = spawned - {"_run_codes", "run"}
        self.assertTrue(long_lived, "expected repl.py to spawn kernel tasks")
        self.assertTrue(long_lived.issubset(idle._KERNEL_COROS), f"Missing from idle._KERNEL_COROS: {long_lived - idle._KERNEL_COROS}")
