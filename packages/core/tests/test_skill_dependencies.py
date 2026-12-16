"""Exercise skill preparation with local wheels and independent kernels sharing a disposable venv."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import venv
from zipfile import ZipFile

import packaging

from python_repl_core.skill_dependencies import prepare_skill_dependencies

CORE = Path(__file__).resolve().parents[1] / "src"
WORKER = """
import asyncio, json, sys, types
from pathlib import Path
from python_repl_core.skill_dependencies import prepare_skill_dependencies
async def main():
    directory, rendezvous, preload = sys.argv[1:]
    if rendezvous:
        ready = Path(rendezvous)
        ready.touch()
        async with asyncio.timeout(15):
            while len(list(ready.parent.glob('worker-*.ready'))) < 2:
                await asyncio.sleep(.01)
    if preload:
        sys.modules[preload] = types.ModuleType(preload)
    first = await prepare_skill_dependencies(directory, environment=sys.prefix)
    second = await prepare_skill_dependencies(directory, environment=sys.prefix)
    print(json.dumps([first, second]))
asyncio.run(main())
"""


class SkillDependencies(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        environment = cls.root / "venv"
        venv.EnvBuilder(with_pip=False, symlinks=os.name != "nt").create(environment)
        cls.python = environment / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        cls.wheels = cls.root / "wheels"
        cls.wheels.mkdir()
        cls.env = {
            **{k: v for k, v in os.environ.items() if not k.startswith("UV_")},
            "UV_OFFLINE": "1", "UV_NO_CONFIG": "1", "UV_NO_INDEX": "1", "UV_FIND_LINKS": str(cls.wheels),
            "UV_CACHE_DIR": str(cls.root / "cache"), "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONPATH": os.pathsep.join((str(CORE), str(Path(packaging.__file__).resolve().parents[1]))),
        }

    def manifest(self, name, text):
        directory = self.root / name
        directory.mkdir(exist_ok=True)
        (directory / "pyproject.toml").write_text(text, encoding="utf-8")
        return directory

    def wheel(self, name, version="1.0", metadata=""):
        info = f"{name}-{version}.dist-info"
        files = {
            name + "/__init__.py": f"VALUE = {version!r}\n",
            info + "/METADATA": f"Metadata-Version: 2.2\nName: {name}\nVersion: {version}\n" + metadata,
            info + "/WHEEL": "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        }
        record = info + "/RECORD"
        files[record] = "".join(f"{entry},,\n" for entry in [*files, record])
        with ZipFile(self.wheels / f"{name}-{version}-py3-none-any.whl", "w") as archive:
            for path, content in files.items():
                archive.writestr(path, content)

    def run_kernel(self, directory, rendezvous="", preload=""):
        run = subprocess.run([self.python, "-c", WORKER, str(directory), str(rendezvous), preload],
                             env=self.env, cwd=self.root, capture_output=True, text=True, timeout=40)
        self.assertEqual(run.returncode, 0, run.stderr)
        return json.loads(run.stdout)

    def test_concurrent_kernels_prepare_once_and_check_active_extras(self):
        self.wheel("sample_pixels")
        self.wheel("sample_image", metadata='Provides-Extra: pixels\nRequires-Dist: sample-pixels==1.0; extra == "pixels"\n')
        directory = self.manifest("concurrent", "[project]\ndependencies=['sample-image[pixels]', \"other-platform; python_version < '2'\"]")
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(self.run_kernel, directory, self.root / f"worker-{i}.ready") for i in range(2)]
            replies = [worker.result() for worker in futures]
        self.assertEqual([res["status"] for pair in replies for res in pair], ["ready"] * 4, replies)
        self.assertEqual(sorted(len(first["changed"]) for first, _ in replies), [0, 2])
        self.assertTrue(all(not second["changed"] for _, second in replies))

    def test_transitive_conflict_preserves_installed_version(self):
        for v in ("1.0", "2.0"):
            self.wheel("sample_engine", v)
        self.wheel("sample_feature", metadata="Requires-Dist: sample-engine==2.0\n")
        original = self.manifest("original", "[project]\ndependencies=['sample-engine==1.0']")
        self.assertEqual(self.run_kernel(original)[0]["status"], "ready")
        other = self.manifest("conflict", "[project]\ndependencies=['sample-feature']")
        failure = self.run_kernel(other)[0]
        self.assertEqual(failure["status"], "failed", failure)
        self.assertIn("sample-engine", failure["reason"])
        self.assertEqual(self.run_kernel(original)[0], {"status": "ready", "changed": [], "stale": []})

    def test_loaded_modules_keep_restart_status_until_a_new_process(self):
        self.wheel("sample_cached")
        directory = self.manifest("stale", "[project]\ndependencies=['sample-cached']")
        first, again = self.run_kernel(directory, preload="sample_cached")
        self.assertEqual((first["status"], again["status"], again["stale"]), ("restart_required", "restart_required", ["sample_cached"]))
        self.assertEqual(self.run_kernel(directory)[0]["status"], "ready")

    def test_other_kernel_update_requires_restart_after_first_use(self):
        for version in ("1.0", "2.0"):
            self.wheel("sample_live", version)
        directory = self.manifest("live", "[project]\ndependencies=['sample-live>=1.0']")
        script = """
import asyncio, json, subprocess, sys
from python_repl_core import packages
from python_repl_core.skill_dependencies import prepare_skill_dependencies
async def main():
    await packages.install(['sample-live==1.0'])
    assert (await prepare_skill_dependencies(sys.argv[1], environment=sys.prefix))['status'] == 'ready'
    import sample_live
    subprocess.run([sys.executable, '-c', 'import asyncio; from python_repl_core import packages; '
                    'asyncio.run(packages.install(["sample-live==2.0"]))'], check=True)
    report = await prepare_skill_dependencies(sys.argv[1], environment=sys.prefix)
    print(json.dumps([sample_live.VALUE, report]))
asyncio.run(main())
"""
        run = subprocess.run([self.python, "-c", script, str(directory)], env=self.env, cwd=self.root,
                             capture_output=True, text=True, timeout=40)
        self.assertEqual(run.returncode, 0, run.stderr)
        value, report = json.loads(run.stdout)
        self.assertEqual((value, report["status"], report["stale"]), ("1.0", "restart_required", ["sample_live"]))
        self.assertEqual(self.run_kernel(directory)[0]["status"], "ready")

    def test_manifest_and_writable_environment_boundaries(self):
        for text, status, reason in [
            ("[tool.example]", "ready", ""),
            ("[project]\ndependencies = 1", "failed", "array"),
            ("[project]\nrequires-python = '<2'", "failed", "requires Python"),
            ("[project]\ndynamic=['dependencies']", "failed", "dynamic"),
            ("[project]\ndependencies=['unknown-lib @ https://example.invalid/example.whl']", "failed", "source"),
            ("[project]\ndependencies=['other-source']\n[tool.uv.sources]\nother-source={path='./local'}", "failed", "source"),
            ("[project]\ndependencies=['sample-unavailable']", "failed", "host's kernel venv"),
            ("[project.optional-dependencies]\ntest=['unused-only-for-tests']", "ready", ""),
        ]:
            with self.subTest(text=text):
                result = asyncio.run(prepare_skill_dependencies(self.manifest("boundary", text), environment=None))
                self.assertEqual(result["status"], status, result)
                self.assertIn(reason, result.get("reason", ""))


if __name__ == "__main__":
    unittest.main()
