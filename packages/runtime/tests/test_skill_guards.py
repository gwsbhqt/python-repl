"""Tests for single-doc SKILL.md discovery, CLI interception, session guidance, and skills.reload."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from python_repl.workbench.builtin_tools import ToolCallError, create_builtin_tools
from python_repl.manager import KernelManager
from python_repl.guards.skills import (
    detect_pyskill_cli_invocation,
    discover_pyskill_commands,
    find_pyskill_sibling,
)

ROOT = Path(__file__).resolve().parents[3] / "adapters" / "agy"
_REPO_ROOT = Path(__file__).resolve().parents[3]


def _load_hook(name: str):
    path = ROOT / "hooks" / name
    spec = importlib.util.spec_from_file_location(name.removesuffix(".py"), path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


REDIRECT_SHELL = _load_hook("redirect_shell.py")


class SkillGuardUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.skills_root = self.root / "skills"
        self.ws = self.root / "workspace"
        self.ws.mkdir()

        self.pyskill = self.skills_root / "demo-tool"
        (self.pyskill / "src" / "demo_tool").mkdir(parents=True)
        (self.pyskill / "SKILL.md").write_text("---\nname: demo-tool\ndescription: Demo\n---\nPY & CLI\n", encoding="utf-8")
        (self.pyskill / "src" / "demo_tool" / "__init__.py").write_text("def ping(): return 'pong'\n", encoding="utf-8")

        self.legacy_skill = self.skills_root / "legacy-tool"
        (self.legacy_skill / "src" / "legacy_tool").mkdir(parents=True)
        (self.legacy_skill / "SKILL.md").write_text("---\nname: legacy-tool\ndescription: Legacy\n---\nCLI\n", encoding="utf-8")
        (self.legacy_skill / "PYSKILL.md").write_text("---\nname: legacy-tool\ndescription: Legacy\n---\nPY\n", encoding="utf-8")
        (self.legacy_skill / "src" / "legacy_tool" / "__init__.py").write_text("def ping(): return 'legacy'\n", encoding="utf-8")

        self.cli_only = self.skills_root / "cli-only"
        self.cli_only.mkdir(parents=True)
        (self.cli_only / "SKILL.md").write_text("---\nname: cli-only\ndescription: CLI only\n---\nCLI\n", encoding="utf-8")

        self.proj_skill = self.ws / ".agents" / "skills" / "proj-tool"
        (self.proj_skill / "src").mkdir(parents=True)
        (self.proj_skill / "SKILL.md").write_text("---\nname: proj-tool\ndescription: Proj\n---\nPY\n", encoding="utf-8")
        (self.proj_skill / "src" / "proj_tool.py").write_text("VALUE = 1\n", encoding="utf-8")

    def test_discover_pyskill_commands_only_picks_python_backed_skills(self) -> None:
        with patch.dict(os.environ, {"PYTHON_REPL_SKILL_ROOTS": "", "AGY_PYTHON_REPL_SKILL_ROOTS": ""}, clear=False):
            found = discover_pyskill_commands(roots=[self.skills_root, self.ws / ".agents" / "skills"])
        self.assertEqual(found, {"demo-tool": "demo_tool", "legacy-tool": "legacy_tool", "proj-tool": "proj_tool"})
        self.assertNotIn("cli-only", found)

        # PYTHON_REPL_SKILL_ROOTS takes precedence over AGY_PYTHON_REPL_SKILL_ROOTS.
        with patch.dict(
            os.environ,
            {
                "PYTHON_REPL_SKILL_ROOTS": str(self.ws / ".agents" / "skills"),
                "AGY_PYTHON_REPL_SKILL_ROOTS": str(self.skills_root),
            },
            clear=False,
        ):
            found_env = discover_pyskill_commands()
        self.assertEqual(found_env, {"proj-tool": "proj_tool"})

    def test_hooks_json_omits_removed_read_redirect(self) -> None:
        config = json.loads((ROOT / "hooks.json").read_text(encoding="utf-8"))
        self.assertNotIn("agy-python-repl-skill-read-redirect", config)
        self.assertFalse((ROOT / "hooks" / "redirect_read.py").exists())

    def test_find_pyskill_sibling_stays_noop_in_single_doc_mode(self) -> None:
        for target in (
            self.pyskill / "SKILL.md",
            self.legacy_skill / "SKILL.md",
            self.cli_only / "SKILL.md",
            self.pyskill / "src" / "demo_tool" / "__init__.py",
        ):
            self.assertIsNone(find_pyskill_sibling(target))

    def test_redirect_shell_denies_pyskill_cli_unless_host_env_set(self) -> None:
        with patch.dict(os.environ, {"AGY_PYTHON_REPL_SKILL_ROOTS": str(self.skills_root)}):
            for cmd in (
                "demo-tool health --json",
                f"{self.pyskill}/scripts/demo-tool monitor list",
                "ENV_VAR=1 env timeout 10 demo-tool ping",
                "demo-tool health # host-shell",
            ):
                with self.subTest(cmd=cmd):
                    res = REDIRECT_SHELL.handle({
                        "conversationId": "conv-1",
                        "workspacePaths": [str(self.ws)],
                        "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}},
                    })
                    self.assertEqual(res["decision"], "deny")
                    self.assertIn("skills.demo_tool", res["reason"])

            allowed_echo = REDIRECT_SHELL.handle({
                "conversationId": "conv-1",
                "workspacePaths": [str(self.ws)],
                "toolCall": {"name": "run_command", "args": {"CommandLine": "AGY_HOST_SHELL=1 echo 'demo-tool ok'"}},
            })
            self.assertEqual(allowed_echo, {"decision": "allow"})

            allowed_env = REDIRECT_SHELL.handle({
                "conversationId": "conv-1",
                "workspacePaths": [str(self.ws)],
                "toolCall": {"name": "run_command", "args": {"CommandLine": "AGY_HOST_SHELL=1 demo-tool health"}},
            })
            self.assertEqual(allowed_env, {"decision": "allow"})

            allowed_cli_only = REDIRECT_SHELL.handle({
                "conversationId": "conv-1",
                "workspacePaths": [str(self.ws)],
                "toolCall": {"name": "run_command", "args": {"CommandLine": "cli-only run # host-shell"}},
            })
            self.assertEqual(allowed_cli_only, {"decision": "allow"})

    def test_session_start_announces_discovered_skills_and_stays_idempotent(self) -> None:
        data_dir = self.root / "data"
        env = {
            **os.environ,
            "HOME": str(self.root),
            "PLUGIN_DATA": str(data_dir),
            "AGY_PYTHON_REPL_SKILL_ROOTS": str(self.skills_root),
        }
        payload = json.dumps({"conversationId": "conv-skills-1", "workspacePaths": [str(self.ws)]})
        first = subprocess.run(
            [sys.executable, str(ROOT / "hooks" / "session_start.py")],
            input=payload, text=True, capture_output=True, env=env, check=True,
        )
        steps = json.loads(first.stdout)["injectSteps"]
        self.assertEqual(len(steps), 1)
        msg = steps[0]["systemMessage"]["systemMessage"]
        self.assertIn("demo_tool", msg)
        self.assertIn("SKILL.md", msg)

        second = subprocess.run(
            [sys.executable, str(ROOT / "hooks" / "session_start.py"), "--pre-invocation"],
            input=payload, text=True, capture_output=True, env=env, check=True,
        )
        self.assertEqual(json.loads(second.stdout), {})

        extra = self.skills_root / "extra-tool"
        (extra / "src" / "extra_tool").mkdir(parents=True)
        (extra / "SKILL.md").write_text("---\nname: extra-tool\ndescription: Extra\n---\nPY\n", encoding="utf-8")
        third = subprocess.run(
            [sys.executable, str(ROOT / "hooks" / "session_start.py"), "--pre-invocation"],
            input=payload, text=True, capture_output=True, env=env, check=True,
        )
        self.assertEqual(json.loads(third.stdout), {})


class ReplSkillGuardsTests(unittest.IsolatedAsyncioTestCase):
    async def test_builtin_read_and_bash_guard_pyskills_and_kernel_reload(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            skills_dir = root / "skills"
            single = skills_dir / "single-tool"
            single_pkg = single / "src" / "single_tool"
            single_pkg.mkdir(parents=True)
            (single / "SKILL.md").write_text("---\nname: single-tool\ndescription: Single\n---\nSingle SKILL\n", encoding="utf-8")
            (single_pkg / "__init__.py").write_text("def ping(): return 'single'\n", encoding="utf-8")

            skill = skills_dir / "fixture-tool"
            pkg = skill / "src" / "fixture_tool"
            pkg.mkdir(parents=True)
            (skill / "SKILL.md").write_text("---\nname: fixture-tool\ndescription: Fixture\n---\nPY & CLI\n", encoding="utf-8")
            (skill / "PYSKILL.md").write_text("---\nname: fixture-tool\ndescription: Fixture\n---\nPY\n", encoding="utf-8")
            mod_file = pkg / "__init__.py"
            mod_file.write_text("def ping(): return 'v1'\n", encoding="utf-8")

            cli_only = skills_dir / "plain-cli"
            cli_only.mkdir(parents=True)
            (cli_only / "SKILL.md").write_text("---\nname: plain-cli\ndescription: Plain\n---\nCLI\n", encoding="utf-8")

            tools = create_builtin_tools()
            single_doc = await tools["read"](str(single / "SKILL.md"))
            self.assertIn("Single SKILL", single_doc.text)
            doc = await tools["read"](str(skill / "SKILL.md"))
            self.assertIn("PY & CLI", doc.text)
            plain_doc = await tools["read"](str(cli_only / "SKILL.md"))
            self.assertIn("CLI", plain_doc.text)

            manager = KernelManager(data_dir=root / "data", skill_roots=[skills_dir], project_skill_roots=[])
            try:
                described = await manager.run_code("(await skills.describe('single-tool'))['documentation']", cwd=root)
                self.assertEqual(described["status"], "ok")
                self.assertIn("Single SKILL", described["result"])

                blocked_single = await manager.run_code("await bash('single-tool status')", cwd=root)
                self.assertEqual(blocked_single["status"], "error")
                self.assertIn("skills.single_tool", blocked_single["error"]["evalue"])

                blocked = await manager.run_code("await bash('fixture-tool status')", cwd=root)
                self.assertEqual(blocked["status"], "error")
                self.assertIn("skills.fixture_tool", blocked["error"]["evalue"])

                echo_ok = await manager.run_code("r = await bash('echo fixture-tool'); r.stdout.text.strip()", cwd=root)
                self.assertEqual(echo_ok["status"], "ok")
                self.assertEqual(echo_ok["result"], "'fixture-tool'")

                first_call = await manager.run_code("skills.fixture_tool.ping()", cwd=root)
                self.assertEqual(first_call["result"], "'v1'")

                old_mtime = mod_file.stat().st_mtime
                mod_file.write_text("def ping(): return 'v2'\ndef extra(): return 99\n", encoding="utf-8")
                os.utime(mod_file, (old_mtime + 5.0, old_mtime + 5.0))

                listed = await manager.run_code("[r.get('stale') for r in await skills.list() if r['import_name'] == 'fixture_tool']", cwd=root)
                self.assertEqual(listed["result"], "[True]")

                reloaded = await manager.run_code("await skills.reload('fixture-tool')", cwd=root)
                self.assertEqual(reloaded["status"], "ok")
                after = await manager.run_code("(skills.fixture_tool.ping(), skills.fixture_tool.extra())", cwd=root)
                self.assertEqual(after["result"], "('v2', 99)")

                mod_file.write_text(
                    "from pathlib import Path\nfrom typing import Any\n"
                    "def page_screenshot(tab_id: str, full_page: bool = False) -> str:\n    return tab_id\n"
                    "def tabs_list() -> list[str]:\n    return []\n",
                    encoding="utf-8",
                )
                os.utime(mod_file, (old_mtime + 10.0, old_mtime + 10.0))
                await manager.run_code("await skills.reload('fixture-tool')", cwd=root)

                blocked_docs_first = await manager.run_code("await bash('fixture-tool status')", cwd=root)
                evalue_bash = blocked_docs_first["error"]["evalue"]
                self.assertIn("skills.describe('fixture-tool')", evalue_bash)
                self.assertNotIn("Path", evalue_bash)
                self.assertNotIn("Any", evalue_bash)
                self.assertLess(evalue_bash.index("skills.describe('fixture-tool')"), evalue_bash.index("Exports:"))

                bad_kw = await manager.run_code("skills.fixture_tool.page_screenshot('t1', overwrite=True)", cwd=root)
                tb_kw = "\n".join(bad_kw["error"]["traceback"])
                self.assertIn("Signature: fixture_tool.page_screenshot(tab_id, full_page=False)", tb_kw)
                self.assertIn("skills.describe('fixture-tool')", tb_kw)

                bad_attr = await manager.run_code("skills.fixture_tool.save_screenshot('t1')", cwd=root)
                tb_attr = "\n".join(bad_attr["error"]["traceback"])
                self.assertIn("Did you mean: page_screenshot", tb_attr)
                self.assertIn("tabs_list", tb_attr)
            finally:
                await manager.shutdown_all()

    async def test_live_kernel_discovers_project_skills_after_cwd_switch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            non_repo = root / "neutral"
            non_repo.mkdir()
            repo = root / "late-repo"
            (repo / ".git").mkdir(parents=True)
            skill = repo / ".agents" / "skills" / "late-proj"
            (skill / "src" / "late_proj").mkdir(parents=True)
            (skill / "SKILL.md").write_text("---\nname: late-proj\ndescription: Late project skill\n---\n# late-proj\n", encoding="utf-8")
            (skill / "src" / "late_proj" / "__init__.py").write_text("def pong(): return 'from-late-repo'\n", encoding="utf-8")

            manager = KernelManager(
                data_dir=root / "data",
                skill_roots=[],
                project_skill_roots=[Path(".agents") / "skills"],
                auto_snapshot=False,
            )
            try:
                before = await manager.run_code("[r['name'] for r in await skills.list()]", cwd=non_repo)
                self.assertEqual(before["status"], "ok")
                self.assertEqual(before["result"], "[]")

                after = await manager.run_code("skills.late_proj.pong()", cwd=repo)
                self.assertEqual(after["status"], "ok", after)
                self.assertEqual(after["result"], "'from-late-repo'")

                # bash() also syncs project cwd skills before checking CLI redirects.
                blocked = await manager.run_code("await bash('late-proj status')", cwd=repo)
                self.assertEqual(blocked["status"], "error")
                self.assertIn("skills.late_proj", blocked["error"]["evalue"])
            finally:
                await manager.shutdown_all()

    def test_detect_pyskill_cli_ignores_line_continuations_and_for_loops(self) -> None:
        cmds = {"demo-tool": "demo_tool"}
        self.assertIsNone(
            detect_pyskill_cli_invocation("rg -l 'pattern' \\\n  /opt/skills/demo-tool/SKILL.md", cmds)
        )
        self.assertIsNone(
            detect_pyskill_cli_invocation("for d in /opt/skills/demo-tool /tmp/other; do echo \"$d\"; done", cmds)
        )
        self.assertEqual(
            detect_pyskill_cli_invocation("exec demo-tool status", cmds),
            ("demo-tool", "demo_tool"),
        )
        for cmd in (
            "sudo demo-tool status",
            "sudo -u root -g staff -p 'pw:' demo-tool ping",
            "doas -u root demo-tool check",
            "sudo bash -c 'demo-tool status'",
        ):
            with self.subTest(cmd=cmd):
                self.assertEqual(detect_pyskill_cli_invocation(cmd, cmds), ("demo-tool", "demo_tool"))

    def test_default_skill_roots_walks_up_git_root_and_manager_honors_env_roots(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "example-repo"
            nested = repo / "packages" / "sub"
            (repo / ".git").mkdir(parents=True)
            nested.mkdir(parents=True)
            repo_skill = repo / ".agents" / "skills" / "repo-tool"
            (repo_skill / "src" / "repo_tool").mkdir(parents=True)
            (repo_skill / "SKILL.md").write_text("---\nname: repo-tool\ndescription: Repo\n---\n", encoding="utf-8")
            (repo_skill / "src" / "repo_tool" / "__init__.py").write_text("X = 1\n", encoding="utf-8")

            custom_global = root / "custom-global"
            custom_skill = custom_global / "env-tool"
            (custom_skill / "src" / "env_tool").mkdir(parents=True)
            (custom_skill / "SKILL.md").write_text("---\nname: env-tool\ndescription: Env\n---\n", encoding="utf-8")
            (custom_skill / "src" / "env_tool" / "__init__.py").write_text("Y = 2\n", encoding="utf-8")

            with patch.dict(
                os.environ,
                {"PYTHON_REPL_SKILL_ROOTS": str(custom_global), "AGY_PYTHON_REPL_SKILL_ROOTS": ""},
                clear=False,
            ):
                found = discover_pyskill_commands(nested)
                self.assertEqual(found, {"env-tool": "env_tool", "repo-tool": "repo_tool"})
                mgr = KernelManager(data_dir=root / "data")
                self.assertEqual(mgr.skill_roots, [custom_global])

            with patch.dict(
                os.environ,
                {"PYTHON_REPL_SKILL_ROOTS": "", "AGY_PYTHON_REPL_SKILL_ROOTS": str(custom_global)},
                clear=False,
            ):
                mgr2 = KernelManager(data_dir=root / "data2")
                self.assertEqual(mgr2.skill_roots, [custom_global])

    def test_redirect_shell_denies_sudo_wrapped_pyskill_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            skills_root = root / "skills"
            sk = skills_root / "demo-tool"
            (sk / "src" / "demo_tool").mkdir(parents=True)
            (sk / "SKILL.md").write_text("---\nname: demo-tool\ndescription: Demo\n---\n", encoding="utf-8")
            (sk / "src" / "demo_tool" / "__init__.py").write_text("X = 1\n", encoding="utf-8")
            with patch.dict(os.environ, {"PYTHON_REPL_SKILL_ROOTS": str(skills_root)}):
                for cmd in ("sudo demo-tool status", "doas -u root demo-tool ping"):
                    res = REDIRECT_SHELL.handle({
                        "conversationId": "conv-sudo",
                        "workspacePaths": [str(root)],
                        "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}},
                    })
                    self.assertEqual(res["decision"], "deny", cmd)
                    self.assertIn("skills.demo_tool", res["reason"])


if __name__ == "__main__":
    unittest.main()
