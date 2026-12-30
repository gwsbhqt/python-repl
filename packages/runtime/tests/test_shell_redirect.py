"""Tests for the PreToolUse run_command redirect hook."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3] / "adapters" / "agy"
_AGY_SRC = str(ROOT / "src")
if _AGY_SRC not in sys.path:
    sys.path.insert(0, _AGY_SRC)
HOOK_PATH = ROOT / "hooks" / "redirect_shell.py"


def _load_hook_module():
    spec = importlib.util.spec_from_file_location("redirect_shell_hook", HOOK_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


REDIRECT = _load_hook_module()


def _payload(command_line: str | None = None, *, is_daemon: bool | None = None, tool: str = "run_command") -> dict:
    args: dict = {}
    if command_line is not None:
        args["CommandLine"] = command_line
    if is_daemon is not None:
        args["IsDaemon"] = is_daemon
    return {
        "conversationId": "conv-test",
        "toolCall": {
            "id": "tool-1",
            "name": tool,
            "args": args,
        },
    }


class ShellRedirectHookTests(unittest.TestCase):
    def test_hooks_json_registers_shell_redirect_and_preserves_session_hook(self) -> None:
        config = json.loads((ROOT / "hooks.json").read_text(encoding="utf-8"))
        self.assertIn("agy-python-repl-session", config)
        self.assertIn("agy-python-repl-shell-redirect", config)

        redirect_group = config["agy-python-repl-shell-redirect"]["PreToolUse"][0]
        matcher = re.compile(redirect_group["matcher"])
        self.assertIsNotNone(matcher.search("run_command"))
        self.assertIsNone(matcher.search("mcp_repl_py_run"))
        self.assertIsNone(matcher.search("read_file"))
        self.assertEqual(redirect_group["hooks"][0]["command"], "python3 ./hooks/redirect_shell.py")

    def test_denies_inline_python_with_direct_run_code_guidance(self) -> None:
        for cmd in (
            "python3 -c \"print(1)\"",
            "uv run python - <<'PY'\nprint(1)\nPY",
            "cd /tmp/work && UV_NO_CACHE=1 uv run --python 3.14 python script.py",
        ):
            with self.subTest(cmd=cmd):
                res = REDIRECT.handle(_payload(cmd))
                self.assertEqual(res["decision"], "deny")
                self.assertIn("mcp_repl_py_run", res["reason"])
                self.assertIn("run Python directly", res["reason"])

    def test_denies_search_and_inspection_commands_with_builtin_guidance(self) -> None:
        for cmd in (
            "rg foo src/",
            "cd /repo && cat notes.txt",
            "ls -la src",
            "find . -name '*.py'",
            "jq .items data.json | head -n 20",
        ):
            with self.subTest(cmd=cmd):
                res = REDIRECT.handle(_payload(cmd))
                self.assertEqual(res["decision"], "deny")
                self.assertIn("glob, grep, read, repl.outline, repl.read_many, or repl.profile", res["reason"])

    def test_denies_tests_builds_git_and_general_shell_with_bash_guidance(self) -> None:
        for cmd in (
            "uv run python -m unittest discover -s tests -v",
            "pytest -q",
            "git status -sb",
            "pnpm test",
            "rm -f /tmp/demo.txt",
        ):
            with self.subTest(cmd=cmd):
                res = REDIRECT.handle(_payload(cmd))
                self.assertEqual(res["decision"], "deny")
                self.assertIn("await bash(...)", res["reason"])
                self.assertIn("r.summary()", res["reason"])
                self.assertIn("timeout_seconds=150", res["reason"])
        self.assertIn("# host-shell", res["reason"])

    def test_cat_redirect_into_file_routes_to_shell_instead_of_inspect(self) -> None:
        res = REDIRECT.handle(_payload("cat template.txt > generated.txt"))
        self.assertEqual(res["decision"], "deny")
        self.assertIn("await bash(...)", res["reason"])

    def test_allows_daemons_escape_hatches_and_interactive_commands(self) -> None:
        self.assertEqual(REDIRECT.handle(_payload("npm run dev", is_daemon=True)), {"decision": "allow"})
        for cmd in (
            "scripts/test.sh # host-shell",
            "git push -u origin main # host-shell",
            "AGY_HOST_SHELL=1 pytest -q",
            "AGY_ACCOUNT=work gdrive ls",
            "sudo launchctl list",
            "vim src/app.py",
            "less README.md",
            "tmux attach -t dev",
            "htop",
        ):
            with self.subTest(cmd=cmd):
                self.assertEqual(REDIRECT.handle(_payload(cmd)), {"decision": "allow"})

    def test_blocks_inline_python_heredoc_even_with_host_shell_marker(self) -> None:
        res = REDIRECT.handle(_payload("# host-shell\npython3 - <<'PY'\nprint(1)\nPY"))
        self.assertEqual(res["decision"], "deny")
        self.assertIn("mcp_repl_py_run", res["reason"])
        self.assertIn("AGY_HOST_SHELL=1", res["reason"])
        # Casual # host-shell Python bypasses (-c, -m py_compile, scripts, uv run python) are also denied.
        for cmd in (
            "# host-shell\npython3 -c 'print(1)'",
            "python3 -m py_compile app.py # host-shell",
            "# host-shell\npython3 -u bench.py",
            "uv run python script.py # host-shell",
        ):
            with self.subTest(cmd=cmd):
                denied = REDIRECT.handle(_payload(cmd))
                self.assertEqual(denied["decision"], "deny")
                self.assertIn("AGY_HOST_SHELL=1", denied["reason"])
        # Explicit AGY_HOST_SHELL=1 and non-python/test-runner # host-shell commands stay allowed.
        for cmd in (
            "AGY_HOST_SHELL=1 python3 - <<'PY'\nprint(1)\nPY",
            "AGY_HOST_SHELL=1 python3 -u bench.py",
            "AGY_HOST_SHELL=1 python3 -m py_compile app.py",
            "python3 -m pytest -q # host-shell",
            "scripts/test.sh # host-shell",
        ):
            with self.subTest(cmd=cmd):
                self.assertEqual(REDIRECT.handle(_payload(cmd)), {"decision": "allow"})

    def test_env_opt_out_and_fail_open_inputs(self) -> None:
        with patch.dict(os.environ, {"AGY_PYTHON_REPL_ALLOW_RUN_COMMAND": "1"}):
            self.assertEqual(REDIRECT.handle(_payload("pytest -q")), {"decision": "allow"})

        self.assertEqual(REDIRECT.handle(_payload("rg foo", tool="read_file")), {"decision": "allow"})
        self.assertEqual(REDIRECT.handle(_payload("")), {"decision": "allow"})
        self.assertEqual(REDIRECT.handle({"toolCall": {"name": "run_command", "args": {}}}), {"decision": "allow"})

    def test_subprocess_cli_handles_valid_and_malformed_stdin(self) -> None:
        denied = subprocess.run(
            [sys.executable, str(HOOK_PATH)],
            input=json.dumps(_payload("git status")),
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(json.loads(denied.stdout)["decision"], "deny")

        malformed = subprocess.run(
            [sys.executable, str(HOOK_PATH)],
            input="{not-json",
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(json.loads(malformed.stdout), {"decision": "allow"})



    def test_blocks_raw_ssh_and_scp_and_allows_diagnostics_and_opt_outs(self) -> None:
        import json
        import os
        import tempfile
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            policy = Path(tmp) / "guards.json"
            policy.write_text(
                json.dumps({
                    "cli_to_skill_redirects": [{
                        "commands": ["ssh", "scp"],
                        "skill_name": "remote-tool",
                        "mode": "ssh_remote",
                        "default_replacement": "await skills.remote_tool.run(..., host=...)",
                        "bypass_comment": "raw-ssh",
                        "bypass_env": "AGY_ALLOW_RAW_SSH",
                    }]
                }),
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"PYTHON_REPL_GUARD_POLICY": str(policy)}):
                for cmd in (
                    'ssh alpha "ls"',
                    'scp ./a.txt alpha:/tmp/a.txt',
                    'cd /tmp && env FOO=1 ssh alpha "uname -a"',
                    'ssh -T alpha "ls"',
                    'ssh alpha "ls" # host-shell',
                    'AGY_HOST_SHELL=1 ssh alpha "ls"',
                ):
                    with self.subTest(cmd=cmd):
                        denied = REDIRECT.handle(_payload(cmd))
                        self.assertEqual(denied["decision"], "deny")
                        self.assertIn("remote-tool", denied["reason"])

                for cmd in (
                    "ssh -G alpha # host-shell",
                    "ssh -V # host-shell",
                    "ssh -T git@github.com # host-shell",
                    "ssh -O check alpha # host-shell",
                    'ssh alpha "ls" # raw-ssh # host-shell',
                    'AGY_ALLOW_RAW_SSH=1 ssh alpha "ls" # host-shell',
                    'AGY_HOST_SHELL=1 echo "ssh alpha"',
                ):
                    with self.subTest(cmd=cmd):
                        self.assertEqual(REDIRECT.handle(_payload(cmd)), {"decision": "allow"})

    def test_blocks_trivial_and_inspect_host_shell_unless_server_error(self) -> None:
        import tempfile
        sys.path.insert(0, str(ROOT / "src"))
        from python_repl.protocol.health import write_server_health

        trivial_cmds = (
            "git status # host-shell",
            "ls -la # host-shell",
            "# host-shell\nnl -ba app.py",
            "# host-shell\necho hi\n/usr/libexec/PlistBuddy -c Print Info.plist",
            "cd /tmp/repo && git diff --stat # host-shell",
        )
        legit_cmds = (
            "scripts/test.sh # host-shell",
            "cd /tmp/repo && scripts/test.sh && scripts/build.sh # host-shell",
            "git push origin main # host-shell",
            "python3 -m pytest -q # host-shell",
            "AGY_HOST_SHELL=1 git status",
        )

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            with patch.dict(os.environ, {"PLUGIN_DATA": str(data_dir)}):
                for cmd in trivial_cmds:
                    with self.subTest(state="unknown", cmd=cmd):
                        res = REDIRECT.handle(_payload(cmd))
                        self.assertEqual(res["decision"], "deny")
                        self.assertIn("mcp_repl_py_run", res["reason"])

                write_server_health(data_dir, status="ready", pid=os.getpid())
                for cmd in trivial_cmds:
                    with self.subTest(state="ready", cmd=cmd):
                        res = REDIRECT.handle(_payload(cmd))
                        self.assertEqual(res["decision"], "deny")
                        self.assertIn(f"healthy (pid {os.getpid()})", res["reason"])

                for cmd in legit_cmds:
                    with self.subTest(state="ready_legit", cmd=cmd):
                        self.assertEqual(REDIRECT.handle(_payload(cmd)), {"decision": "allow"})

                write_server_health(data_dir, status="error", pid=os.getpid(), error="Kernel process exited")
                for cmd in (*trivial_cmds, "git status", "rg foo src/", "python3 -c 'print(1)'"):
                    with self.subTest(state="error", cmd=cmd):
                        self.assertEqual(REDIRECT.handle(_payload(cmd)), {"decision": "allow"})

    def test_blocks_destructive_and_unsafe_git_even_with_host_shell(self) -> None:
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            repo = home / "shared-repo"
            core = repo / "packages" / "core-pkg"
            core.mkdir(parents=True)
            policy = home / ".config" / "python-repl guard" / "policy.json"
            policy.parent.mkdir(parents=True)
            policy.write_text(
                json.dumps(
                    {
                        "protected_paths": [str(core)],
                        "protected_packages": ["alpha-pkg"],
                        "scoped_commit_repos": [str(repo)],
                    }
                ),
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"HOME": str(home), "AGY_GUARD_POLICY_PATH": str(policy)}):
                for cmd in (
                    f"rm -rf {core} # host-shell",
                    "AGY_HOST_SHELL=1 brew uninstall alpha-pkg",
                    f"git -C {repo} commit -m 'bare' # host-shell",
                    f"cd {repo} && git add . # host-shell",
                ):
                    res = REDIRECT.handle(_payload(cmd))
                    self.assertEqual(res["decision"], "deny", cmd)
                self.assertEqual(
                    REDIRECT.handle(_payload(f"git -C {repo} commit --only -m 'ok' -- README.md # host-shell")),
                    {"decision": "allow"},
                )


    def test_allows_shell_when_transcript_shows_repl_unknown_tool_and_reblocks_after_recovery(self) -> None:
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            tx = Path(tmp) / "transcript.jsonl"
            lines = [
                {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "mcp_repl_py_run", "args": {"code": "1+1"}}]},
                {"step_index": 2, "type": "GENERIC", "status": "INVALID", "content": 'Error invalid tool call: unknown tool: "mcp_repl_py_run"'},
            ]
            tx.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
            for cmd in ("rg foo src/", "git status # host-shell", "cat README.md"):
                p = _payload(cmd)
                p["transcriptPath"] = str(tx)
                self.assertEqual(REDIRECT.handle(p), {"decision": "allow"}, cmd)
            # Recovery call restores blocking.
            lines.extend([
                {"step_index": 3, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "mcp_repl_py_run", "args": {"code": "1+1"}}]},
                {"step_index": 4, "type": "GENERIC", "status": "DONE", "content": "2"},
            ])
            tx.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
            p = _payload("rg foo src/")
            p["transcriptPath"] = str(tx)
            self.assertEqual(REDIRECT.handle(p)["decision"], "deny")


    def test_allows_shell_when_unknown_tool_is_beyond_64kb_tail(self) -> None:
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            tx = Path(tmp) / "transcript.jsonl"
            lines = [
                {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "mcp_repl_py_run", "args": {"code": "1+1"}}]},
                {"step_index": 2, "type": "GENERIC", "status": "INVALID", "error": 'unknown tool: "mcp_repl_py_run" — check spelling'},
            ]
            filler = {"step_index": 3, "type": "GENERIC", "status": "DONE", "content": "x" * 4000}
            lines.extend([filler] * 25)
            tx.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
            self.assertGreater(tx.stat().st_size, 80000)
            p = _payload("rg foo src/")
            p["transcriptPath"] = str(tx)
            self.assertEqual(REDIRECT.handle(p), {"decision": "allow"})
            lines.extend([
                {"step_index": 99, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "mcp_repl_py_run", "args": {"code": "1+1"}}]},
                {"step_index": 100, "type": "GENERIC", "status": "DONE", "content": "2"},
            ])
            tx.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
            self.assertEqual(REDIRECT.handle(p)["decision"], "deny")

    def test_allows_host_shell_python_and_shell_on_kernel_start_or_route_errors(self) -> None:
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            tx = Path(tmp) / "transcript.jsonl"
            for status, msg in (
                ("ERROR", "Kernel failed to start: timed out. Reload the Python REPL MCP server."),
                ("DONE", "Error: could not access the conversation route."),
            ):
                lines = [
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "mcp_repl_py_run", "args": {"code": "1+1"}}]},
                    {"step_index": 2, "type": "GENERIC", "status": status, "content": msg},
                ]
                tx.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
                for cmd in (
                    "# host-shell\npython3 - <<'PY'\nprint(1)\nPY",
                    "python3 -c 'print(1)' # host-shell",
                    "rg foo src/",
                ):
                    p = _payload(cmd)
                    p["transcriptPath"] = str(tx)
                    self.assertEqual(REDIRECT.handle(p), {"decision": "allow"}, (status, cmd))

    def test_allows_shell_when_call_mcp_tool_repl_py_fails_to_load_and_reblocks_after_recovery(self) -> None:
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            tx = Path(tmp) / "transcript.jsonl"
            lines = [
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "tool_calls": [{"name": "call_mcp_tool", "args": {"ServerName": '"repl_py"', "ToolName": '"run"'}}],
                },
                {
                    "step_index": 2,
                    "type": "GENERIC",
                    "status": "ERROR",
                    "error": "server name repl_py failed to load: Failed to validate request: 31 validation errors for ClientRequest",
                },
            ]
            tx.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
            p = _payload("rg foo src/")
            p["transcriptPath"] = str(tx)
            self.assertEqual(REDIRECT.handle(p), {"decision": "allow"})
            lines.extend([
                {
                    "step_index": 3,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "tool_calls": [{"name": "call_mcp_tool", "args": {"ServerName": '"repl_py"', "ToolName": '"run"'}}],
                },
                {"step_index": 4, "type": "GENERIC", "status": "DONE", "content": "ok"},
            ])
            tx.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
            self.assertEqual(REDIRECT.handle(p)["decision"], "deny")

    def test_allows_mixed_host_shell_build_and_test_pipelines_containing_python(self) -> None:
        for cmd in (
            "rm -f /tmp/build.log && uv run pytest -q && python3 -I scripts/verify.py # host-shell",
            "scripts/test.sh && scripts/build.sh && python3 Tests/mcp_integration.py # host-shell",
        ):
            with self.subTest(cmd=cmd):
                self.assertEqual(REDIRECT.handle(_payload(cmd)), {"decision": "allow"})

    def test_sudo_and_doas_block_hard_guards_while_allowing_interactive(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            repo = home / "shared-repo"
            core = repo / "core"
            core.mkdir(parents=True)
            policy = home / "guards.json"
            policy.write_text(
                json.dumps({"protected_paths": [str(core)], "scoped_commit_repos": [str(repo)]}),
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"HOME": str(home), "PYTHON_REPL_GUARD_POLICY": str(policy)}):
                self.assertEqual(REDIRECT.handle(_payload("sudo launchctl list")), {"decision": "allow"})
                self.assertEqual(REDIRECT.handle(_payload("doas -u root launchctl list")), {"decision": "allow"})
                self.assertEqual(REDIRECT.handle(_payload(f"sudo rm -rf {core}"))["decision"], "deny")
                self.assertEqual(REDIRECT.handle(_payload(f"doas -u root git -C {repo} commit -a -m x"))["decision"], "deny")

    def test_missing_workspace_falls_back_to_home_instead_of_hook_cwd(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            home = root / "home"
            plugin_dir = root / "plugin-src"
            home.mkdir()
            plugin_dir.mkdir()
            policy = home / "guards.json"
            policy.write_text(
                json.dumps({"scoped_commit_repos": [str(plugin_dir)]}),
                encoding="utf-8",
            )
            orig_cwd = Path.cwd()
            self.addCleanup(os.chdir, orig_cwd)
            os.chdir(plugin_dir)
            with patch.dict(os.environ, {"HOME": str(home), "PYTHON_REPL_GUARD_POLICY": str(policy)}):
                # Without workspacePaths/cwd, hook must anchor guard cwd at HOME, not plugin_dir.
                res = REDIRECT.handle(_payload("git commit -m 'solo' # host-shell"))
                self.assertEqual(res, {"decision": "allow"})

    def test_lexical_host_shell_env_and_comment_markers(self) -> None:
        healthy = {"pid_alive": True, "status": "ready", "healthy": True, "pid": 1}
        with patch.object(REDIRECT, "check_server_health", return_value=healthy):
            for allowed in (
                "AGY_HOST_SHELL=1; pytest -q",
                "export AGY_HOST_SHELL=1 && pytest -q",
                "AGY_ACCOUNT=work; gdrive ls",
                "AGY_HOST_SHELL=1 pytest -q | tail -n 10",
            ):
                with self.subTest(allowed=allowed):
                    self.assertEqual(REDIRECT.handle(_payload(allowed)), {"decision": "allow"})

            for denied in (
                "rg AGY_HOST_SHELL=1",
                "rg AGY_HOST_SHELL=1 src/",
                'echo "AGY_HOST_SHELL=1" && pytest -q',
                "rg AGY_ACCOUNT=work src/",
                'rg "# host-shell" src/',
                "cat <<'EOF'\n# host-shell\nEOF\nrg foo src/",
            ):
                with self.subTest(denied=denied):
                    self.assertEqual(REDIRECT.handle(_payload(denied))["decision"], "deny")


if __name__ == "__main__":
    unittest.main()
