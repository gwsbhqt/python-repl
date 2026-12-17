"""Install local wheels through the same launcher and MCP tool that Antigravity uses."""
from __future__ import annotations

import ast
import base64
from contextlib import asynccontextmanager
import hashlib
from itertools import count
import json
import os
from pathlib import Path
import shlex
import shutil
from string import Template
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

if str((Path(__file__).resolve().parents[3] / 'adapters/agy/src')) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'adapters/agy/src'))
from agy_adapter.session_routing import SERVER_NAME
from python_repl.bootstrap import _ReplHelper


ROOT = Path(__file__).resolve().parents[3] / "adapters" / "agy"
_REPO_ROOT = Path(__file__).resolve().parents[3]
PRIMARY_SESSION = "00000000-0000-4000-8000-000000000001"


def make_wheel(directory: Path, name: str, version: str, requires: str = "", *, with_assets: bool = False) -> Path:
    info = f"{name}-{version}.dist-info"
    metadata = f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n"
    if requires:
        metadata += f"Requires-Dist: {requires}\n"
    files = {
        f"{name}/__init__.py": f"VALUE = {version!r}\n",
        f"{info}/METADATA": metadata,
        f"{info}/WHEEL": "Wheel-Version: 1.0\nGenerator: fixture\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
    }
    if with_assets:
        files[f"{name}/__init__.py"] += "def main():\n    print(VALUE)\n"
        files[f"{info}/entry_points.txt"] = f"[console_scripts]\n{name}-tool = {name}:main\n"
        files[f"{name}-{version}.data/data/share/{name}/value.txt"] = version
    wheel = directory / f"{name}-{version}-py3-none-any.whl"
    with ZipFile(wheel, "w") as archive:
        records = []
        for path, text in files.items():
            payload = text.encode()
            digest = base64.urlsafe_b64encode(hashlib.sha256(payload).digest()).rstrip(b"=").decode()
            archive.writestr(path, payload)
            records.append(f"{path},sha256={digest},{len(payload)}")
        archive.writestr(f"{info}/RECORD", "\n".join([*records, f"{info}/RECORD,,", ""]))
    return wheel


def _real_uv() -> Path:
    uv = Path(shutil.which("uv") or "uv").resolve()
    if uv.name == "mise":
        return Path(subprocess.check_output([uv, "which", "uv"], text=True).strip()).resolve()
    return uv


def launcher(root: Path, workspace: Path) -> tuple[StdioServerParameters, Path]:
    bundle, data = root / "bundle", root / "plugin data"
    subprocess.run(["sh", ROOT / "scripts/bundle.sh", bundle], check=True, capture_output=True)
    server, = json.loads((bundle / "mcp_config.json").read_text())["mcpServers"].values()
    uv = _real_uv()
    local_uv = root / ".local/bin/uv"
    local_uv.parent.mkdir(parents=True)
    local_uv.symlink_to(uv)
    variables = {"PLUGIN_ROOT": str(bundle), "PLUGIN_DATA": str(data)}
    env = {
        **variables, "HOME": str(root), "PATH": os.defpath, "UV_OFFLINE": "1", "UV_PYTHON_DOWNLOADS": "never",
        "UV_CACHE_DIR": subprocess.check_output([uv, "cache", "dir"], text=True).strip(),
        "UV_PYTHON_INSTALL_DIR": subprocess.check_output([uv, "python", "dir"], text=True).strip(),
    }
    params = StdioServerParameters(command=server["command"], cwd=workspace, env=env,
                                  args=[Template(arg).substitute(variables) for arg in server["args"]])
    return params, data


class PackageInstallTests(unittest.IsolatedAsyncioTestCase):
    async def test_other_interpreter_refuses_before_installing(self):
        with tempfile.TemporaryDirectory() as data:
            with patch.dict(os.environ, {"PLUGIN_DATA": data, "AGY_PYTHON_REPL_CONSTRAINTS": "dill==0"}):
                with self.assertRaisesRegex(RuntimeError, "PLUGIN_DATA/venv"):
                    await _ReplHelper(kernel="default").install("unused.whl")

    @asynccontextmanager
    async def plugin_session(self, params):
        bundle = Path(params.env["PLUGIN_ROOT"])
        steps = count()

        def hook(payload, *flags):
            completed = subprocess.run(
                [sys.executable, bundle / "hooks" / "inject_session.py", *flags],
                cwd=bundle, env=params.env, input=json.dumps(payload), text=True, capture_output=True, check=True, timeout=15,
            )
            return json.loads(completed.stdout)

        async with stdio_client(params) as streams, ClientSession(*streams) as session:
            await session.initialize()

            async def call_tool(name, args, kernel=PRIMARY_SESSION):
                payload = {
                    "conversationId": kernel, "stepIdx": next(steps), "workspacePaths": [str(params.cwd)],
                    "toolCall": {"name": f"mcp_{SERVER_NAME}_{name}", "args": args},
                }
                decision = hook(payload)
                self.assertEqual(decision["decision"], "allow", decision)
                reply = await session.call_tool(name, {**args, **decision.get("overwrite", {})})
                if reply.isError:
                    payload["error"] = str(reply.content)
                self.assertEqual(hook(payload, "--post-tool-use"), {})
                return reply

            yield call_tool

    async def cell(self, call_tool, code, kernel=PRIMARY_SESSION):
        reply = await call_tool("run", {"code": code}, kernel)
        self.assertFalse(reply.isError, reply.content)
        result = reply.structuredContent
        self.assertEqual(result["status"], "ok", result.get("error"))
        return ast.literal_eval(result["result"])

    @unittest.skipUnless(shutil.which("uv"), "the plugin launcher requires uv")
    async def test_first_desktop_cell_uses_declared_wheel_and_rechecks_only_its_skill(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        workspace = root / "order project"
        wheels = root / "wheelhouse"
        wheels.mkdir()
        make_wheel(wheels, "sample_order_lib", "1.0")
        make_wheel(wheels, "sample_extra_lib", "1.0")
        config = root / ".config/uv/uv.toml"
        config.parent.mkdir(parents=True)
        config.write_text(f"[pip]\nno-index = true\nfind-links = [{json.dumps(str(wheels))}]\n")

        def skill(directory, name, dependencies, code):
            project = directory / ".agents/skills" / name
            package = project / "src" / name.replace("-", "_")
            package.mkdir(parents=True)
            (package / "__init__.py").write_text(code)
            (project / "SKILL.md").write_text(f"---\nname: {name}\ndescription: Order lookup\n---\n")
            manifest = project / "pyproject.toml"
            manifest.write_text(f"[project]\ndependencies = {json.dumps(dependencies)}\n")
            return manifest

        bad_import = "from pathlib import Path\nPath('wrong-import').touch()\n"
        skill(root, "order-reader", ["unused-shadow-package"], bad_import)
        skill(workspace, "broken-reader", ["dill==0"], bad_import)
        selected = skill(workspace, "order-reader", ["sample-order-lib>=1"],
                         "from pathlib import Path\n"
                         "def read_order():\n"
                         "    from sample_order_lib import VALUE\n"
                         "    with Path('order-calls').open('a') as out: out.write(VALUE + '\\n')\n"
                         "    return VALUE\n")
        params, data = launcher(root, workspace)
        async with self.plugin_session(params) as call_tool:
            async def cell(code, name="orders"):
                reply = await call_tool("run", {"code": code, "kernel": name})
                self.assertFalse(reply.isError, reply.content)
                self.assertEqual(reply.structuredContent["status"], "ok", reply.structuredContent)
                return ast.literal_eval(reply.structuredContent["result"])

            # The first cell calls the lazy business import directly, before list/describe/ensure or any manual install.
            first = await cell("kept = 11\norder = skills.order_reader.read_order()\n"
                               "(order, str(Path(sys.modules['sample_order_lib'].__file__).resolve()), "
                               "Path('order-calls').read_text())")
            self.assertEqual((first[0], first[2]), ("1.0", "1.0\n"))
            self.assertTrue(Path(first[1]).is_relative_to(data / "venv"))
            self.assertFalse((workspace / "wrong-import").exists())
            failure = await cell("await skills.ensure('broken-reader')")
            self.assertEqual(failure["status"], "failed")
            self.assertIn("dill", failure["reason"])
            peer_pid = await cell("kept = 32\nos.getpid()", name="peer")

            selected.write_text('[project]\ndependencies = ["sample-order-lib>=1", "sample-extra-lib==1.0"]\n')
            checked = await cell("origin = id(skills.order_reader)\nawait skills.ensure('order-reader')")
            self.assertEqual(checked["status"], "ready", checked)
            self.assertEqual([change["name"] for change in checked["changed"]], ["sample-extra-lib"])
            self.assertEqual(await cell("(origin == id(skills.order_reader), Path('order-calls').read_text())"),
                             (True, "1.0\n"))

            update = make_wheel(wheels, "sample_order_lib", "2.0")
            await cell(f"dict(await repl.install({str(update)!r}, upgrade=True))")
            stale = await cell("await skills.ensure('order_reader')")
            self.assertEqual(stale["status"], "restart_required", stale)
            self.assertEqual(stale["stale"], ["sample_order_lib"])
            self.assertIn("kernel_state", stale["reason"])
            states = (await call_tool("kernel_state", {"action": "list"})).structuredContent["active_kernels"]
            states = {s["name"]: s for s in states}
            orders, peer = (f"{PRIMARY_SESSION}:{name}" for name in ("orders", "peer"))
            self.assertIn("order_reader", states[orders]["skills_failed"])
            self.assertNotIn("order_reader", states[orders]["skills_loaded"])
            self.assertIn("order_reader", states[peer]["skills_loaded"])
            self.assertFalse(await cell("hasattr(skills, 'order_reader')"))
            step = stale["next_step"]
            restart = await call_tool(step["tool"], step["arguments"])
            self.assertFalse(restart.isError, restart.content)
            self.assertEqual((restart.structuredContent["kernel"], restart.structuredContent["status"]), (orders, "ok"))
            self.assertEqual(await cell("import sample_order_lib\n(kept, sample_order_lib.VALUE, "
                                        "(await skills.ensure('order-reader'))['status'])"), (11, "2.0", "ready"))
            self.assertEqual(await cell("(kept, os.getpid())", name="peer"), (32, peer_pid))
        self.assertEqual((workspace / "order-calls").read_text(), "1.0\n")
        self.assertFalse((workspace / "wrong-import").exists())

    @unittest.skipUnless(shutil.which("uv"), "the plugin launcher requires uv")
    async def test_project_commands_keep_the_callers_pythonpath(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        project = root / "order project"
        package = project / "src" / "python_repl"
        package.mkdir(parents=True)
        project_source = package / "__init__.py"
        project_source.write_text('ORIGIN = "project"\n', encoding="utf-8")
        (project / "pyproject.toml").write_text(
            '[project]\nname="order-fixture"\nversion="1.0"\nrequires-python=">=3.14"\n'
            '[build-system]\nrequires=["setuptools>=68"]\nbuild-backend="setuptools.build_meta"\n', encoding="utf-8")
        rules = root / "shipping rules"
        rules.mkdir()
        (rules / "order_policy.py").write_text('REGION = "north"\n', encoding="utf-8")
        (project / "extra rules").mkdir()
        custom = os.pathsep.join(("", str(rules), "", "extra rules", ""))
        override = root / "warehouse override"
        override.mkdir()
        override_source = override / "python_repl.py"
        override_source.write_text('ORIGIN = "warehouse"\n', encoding="utf-8")

        params, data = launcher(root, root)
        plugin = Path(params.env["PLUGIN_ROOT"])
        prefix = project / ".venv"
        subprocess.run([_real_uv(), "sync", "--python", "3.14"], cwd=project, check=True, capture_output=True,
                       env={**params.env, "UV_PROJECT_ENVIRONMENT": str(prefix)})
        probe = ("import python_repl, importlib.util, json, os, sys; "
                 "print(json.dumps([python_repl.__file__, sys.prefix, os.getcwd(), os.getenv('PYTHONPATH'), "
                 "importlib.util.find_spec('order_policy') is not None, os.getenv('ORDER_REGION')]))")
        commands = [f"{python} -c {shlex.quote(probe)}" for python in ("python", "uv run --frozen --python 3.14 python")]

        async def check(call, source, path, **env):
            options = {"VIRTUAL_ENV": None, **env}
            code = (f"commands = {commands!r}\n"
                    f"rows = await asyncio.gather(*(bash(cmd, workdir={str(project)!r}, env={options!r}) for cmd in commands))\n"
                    "assert all(row.exitCode == 0 for row in rows), [row.stderr.text for row in rows]\n"
                    "assert rows[0].stdout.text == rows[1].stdout.text\njson.loads(rows[0].stdout.text)")
            expected = [str(source), str(prefix), str(project), path, path == custom, "north"]
            self.assertEqual(await self.cell(call, code), expected)

        for original in (None, "", custom):
            with self.subTest(original=original):
                env = {**params.env, "ORDER_REGION": "north", "VIRTUAL_ENV": str(data / "venv"),
                       "PATH": os.pathsep.join((str(prefix / "bin"), params.env["PATH"]))}
                if original is not None:
                    env["PYTHONPATH"] = original
                async with self.plugin_session(params.model_copy(update={"env": env})) as call:
                    kernel = await self.cell(call, "import python_repl, python_repl_core\nfrom rlm import repl as prime\n"
                                             "(python_repl.__file__, python_repl_core.__file__, prime.__file__, "
                                             "os.environ.get('PYTHONPATH'), '_AGY_CALLER_PYTHONPATH' in os.environ)")
                    self.assertEqual(kernel[0], str(plugin / "_bundled/python_repl/__init__.py"))
                    self.assertTrue(all(Path(p).is_relative_to(plugin / "_bundled") for p in kernel[1:3]))
                    self.assertEqual(kernel[3:], (original, False))
                    await check(call, project_source, original)
                    if original == custom:
                        await check(call, override_source, str(override), PYTHONPATH=str(override))
                        await check(call, project_source, None, PYTHONPATH=None)
                        await check(call, project_source, "", PYTHONPATH="")
                        await self.cell(call, f"os.environ['PYTHONPATH'] = {str(override)!r}\nTrue")
                        await check(call, override_source, str(override))
                        await check(call, project_source, custom, PYTHONPATH=custom)
                        await self.cell(call, "del os.environ['PYTHONPATH']\nTrue")
                        await check(call, project_source, None)

    @unittest.skipUnless(shutil.which("uv"), "the plugin launcher requires uv")
    async def test_analysis_packages_persist_and_host_versions_stay_locked(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        workspace = root / "workspace"
        workspace.mkdir()
        wrong_target = root / "project-only"
        (workspace / "uv.toml").write_text(f"[pip]\ntarget = {json.dumps(str(wrong_target))}\n")
        params, data = launcher(root, workspace)
        first = make_wheel(workspace, "sample_analysis_lib", "1.0")
        update = make_wheel(workspace, "sample_analysis_lib", "2.0")
        latest = make_wheel(workspace, "sample_analysis_lib", "3.0")
        conflict = make_wheel(workspace, "dill", "9999.0")
        indirect = make_wheel(workspace, "sample_conflict", "1.0", f"dill @ {conflict.as_uri()}")
        async with self.plugin_session(params) as call_tool:
            initial = await self.cell(call_tool, "import importlib.util, os\nfrom importlib.metadata import version\n"
                                      "(importlib.util.find_spec('sample_analysis_lib') is None, version('dill'), os.getpid())")
            self.assertTrue(initial[0])
            installed = await self.cell(call_tool, f"dict(await repl.install({first.name!r}))")
            self.assertEqual(set(installed), {"environment", "changed", "importable_now", "stale"})
            self.assertEqual((installed["environment"], installed["importable_now"], installed["stale"]),
                             (str(data / "venv"), ["sample_analysis_lib"], []))
            named = "报表 '甲组'"
            probe = "(sample_analysis_lib.VALUE, os.getpid(), kept)"
            for kernel, kept in ((named, 41), (PRIMARY_SESSION, 79)):
                await self.cell(call_tool, f"import os, sample_analysis_lib\nkept = {kept}\n{probe}", kernel=kernel)
            for kernel, neighbor, wheel, expected in ((named, PRIMARY_SESSION, update, "2.0"),
                                                      (PRIMARY_SESSION, named, latest, "3.0")):
                with self.subTest(kernel=kernel):
                    before = await self.cell(call_tool, probe, kernel=kernel)
                    untouched = await self.cell(call_tool, probe, kernel=neighbor)
                    self.assertNotEqual(before[1], untouched[1])
                    upgrade_args = {"code": f"res = await repl.install({wheel.name!r}, upgrade=True)\nres"}
                    upgraded = await call_tool("run", upgrade_args, kernel)
                    self.assertFalse(upgraded.isError, upgraded.content)
                    self.assertEqual(upgraded.structuredContent["status"], "ok", upgraded.structuredContent)
                    rendered = upgraded.structuredContent["result"]
                    self.assertIn("repl.install · ok", rendered)
                    self.assertIn("kernel_state", rendered)
                    self.assertNotIn("repl.restart()", rendered)
                    receipt = await self.cell(call_tool, "dict(res)", kernel=kernel)
                    self.assertEqual(receipt["stale"], ["sample_analysis_lib"])
                    self.assertEqual(await self.cell(call_tool, probe, kernel=kernel), before)
                    step = receipt["next_step"]
                    self.assertEqual(step["tool"], "kernel_state")
                    self.assertIn("restart", step["instruction"].lower())
                    self.assertEqual(step["arguments"], {"action": "restart", "kernel": kernel})
                    restart = await call_tool(step["tool"], step["arguments"], kernel)
                    self.assertEqual(restart.structuredContent["status"], "ok", restart.content)
                    self.assertEqual(restart.structuredContent["kernel"], kernel)
                    version, pid, kept = await self.cell(call_tool, probe, kernel=kernel)
                    self.assertEqual((version, kept), (expected, before[2]))
                    self.assertNotEqual(pid, before[1])
                    self.assertEqual(await self.cell(call_tool, probe, kernel=neighbor), untouched)
            unchanged = await self.cell(call_tool, f"dict(await repl.install({latest.name!r}))")
            self.assertEqual(set(unchanged), set(installed))
            self.assertEqual((unchanged["changed"], unchanged["stale"]), ([], []))
            for wheel in (conflict, indirect):
                with self.subTest(wheel=wheel.name):
                    error = await self.cell(call_tool, f"try:\n    await repl.install({wheel.name!r})\n    failure = ''\n"
                                            "except RuntimeError as exc:\n    failure = str(exc)\n(failure, version('dill'))")
                    self.assertIn("uv failed", error[0])
                    self.assertIn(f"dill=={initial[1]}", error[0])
                    self.assertEqual(error[1], initial[1])
        async with self.plugin_session(params) as call_tool:
            reopened = await self.cell(call_tool, "import os, sample_analysis_lib\nfrom importlib.metadata import version\n"
                                       "(sample_analysis_lib.VALUE, version('dill'), os.getpid())", kernel="fresh")
        self.assertEqual(reopened[:2], ("3.0", initial[1]))
        self.assertNotEqual(reopened[2], initial[2])
        self.assertFalse(wrong_target.exists())

    async def assert_installed_layout(self, call_tool, name, venv, outside):
        receipt = await self.cell(call_tool, f"dict(await repl.install({name!r}))")
        self.assertFalse(outside.exists(), f"installation created {outside}")
        self.assertEqual((receipt["environment"], receipt["importable_now"]), (str(venv), [name]))
        version, source, purelib = await self.cell(call_tool, f"import {name} as module\n"
                                                   "(module.VALUE, module.__file__, __import__('sysconfig').get_path('purelib'))")
        self.assertEqual(version, "1.0")
        self.assertTrue(Path(purelib).is_relative_to(venv), purelib)
        self.assertEqual(Path(source), Path(purelib) / name / "__init__.py")
        output = subprocess.check_output([venv / "bin" / f"{name}-tool"], text=True)
        self.assertEqual(output.strip(), version)
        self.assertEqual((venv / "share" / name / "value.txt").read_text(), version)

    @unittest.skipUnless(shutil.which("uv"), "the plugin launcher requires uv")
    async def test_user_and_explicit_sources_keep_the_kernel_install_layout(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        workspace = root / "workspace"
        workspace.mkdir()
        user_wheels, explicit_wheels = root / "user wheels", root / "explicit wheels"
        for directory, name in ((user_wheels, "sample_user_source"), (explicit_wheels, "sample_explicit_source")):
            directory.mkdir()
            make_wheel(directory, name, "1.0", with_assets=True)
        blocked = make_wheel(explicit_wheels, "sample_blocked_source", "1.0")
        project_target, wrong_prefix, explicit_target = root / "project-target", root / "prefix", root / "target"
        user_config = root / ".config/uv/uv.toml"
        chosen = root / "explicit configs"
        configs = {
            workspace / "uv.toml": f"[pip]\ntarget = {json.dumps(str(project_target))}\n",
            user_config: f"[pip]\nno-index = true\nfind-links = [{json.dumps(str(user_wheels))}]\n",
            chosen / "with-prefix.toml": (f"[pip]\nno-index = true\nfind-links = [{json.dumps(str(explicit_wheels))}]\n"
                                          f"prefix = {json.dumps(str(wrong_prefix))}\n"),
            chosen / "with-target.toml": f"[pip]\ntarget = {json.dumps(str(explicit_target))}\n",
        }
        for path, contents in configs.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(contents)

        params, data = launcher(root, workspace)
        async with self.plugin_session(params) as call_tool:
            pid = await self.cell(call_tool, "import os\nos.getpid()")
            with self.subTest(config="user find-links"):
                await self.assert_installed_layout(call_tool, "sample_user_source", data / "venv", project_target)
            self.assertEqual(await self.cell(call_tool, f"os.environ.update(UV_CONFIG_FILE='with-prefix.toml', "
                                             f"UV_WORKING_DIR={str(chosen)!r})\nos.getpid()"), pid)
            with self.subTest(config="explicit find-links and prefix"):
                await self.assert_installed_layout(call_tool, "sample_explicit_source", data / "venv", wrong_prefix)
            with self.subTest(config="explicit target"):
                failure, module_visible, distribution_visible = await self.cell(
                    call_tool, "os.environ['UV_CONFIG_FILE'] = 'with-target.toml'\n"
                    f"try:\n    await repl.install({str(blocked)!r})\n    failure = ''\n"
                    "except RuntimeError as exc:\n    failure = str(exc)\n"
                    "from importlib import metadata, util\n"
                    "(failure, util.find_spec('sample_blocked_source') is not None, "
                    "bool(list(metadata.distributions(name='sample_blocked_source'))))",
                )
                locations = {
                    "target_created": explicit_target.exists(),
                    "module_in_target": (explicit_target / "sample_blocked_source/__init__.py").is_file(),
                    "distribution_in_target": (explicit_target / "sample_blocked_source-1.0.dist-info/METADATA").is_file(),
                    "module_visible_in_kernel": module_visible,
                    "distribution_visible_in_kernel": distribution_visible,
                }
                self.assertFalse(any(locations.values()), locations)
                self.assertIn("[pip].target", failure)
                self.assertIn("UV_CONFIG_FILE", failure)
        for path, original in configs.items():
            self.assertEqual(path.read_bytes(), original.encode())
