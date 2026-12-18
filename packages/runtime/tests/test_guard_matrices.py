"""Round 3 shell segment, guard, skill-CLI, and redirect_shell matrix tests."""

from __future__ import annotations

import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from python_repl.guards.shell import (
    check_all_command_guards,
    split_shell_segments,
    unwrap_segment,
)
from python_repl.guards.skills import (
    detect_pyskill_cli_invocation,
    discover_pyskill_commands,
    unwrap_shell_segment,
)

ROOT = Path(__file__).resolve().parents[3] / "adapters" / "agy"
import sys
_AGY_SRC = str(ROOT / "src")
if _AGY_SRC not in sys.path:
    sys.path.insert(0, _AGY_SRC)
HOOK_PATH = ROOT / "hooks" / "redirect_shell.py"


def _load_redirect_hook():
    spec = importlib.util.spec_from_file_location("redirect_shell_matrix", HOOK_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


REDIRECT = _load_redirect_hook()


def _payload(command_line: str, *, transcript_path: str | None = None, is_daemon: bool = False) -> dict:
    out: dict = {
        "conversationId": "conv-matrix",
        "toolCall": {
            "id": "call-1",
            "name": "run_command",
            "args": {"CommandLine": command_line, "IsDaemon": is_daemon},
        },
    }
    if transcript_path is not None:
        out["transcriptPath"] = transcript_path
    return out


class ShellSegmentAndUnwrapMatrixTests(unittest.TestCase):
    def test_unquoted_and_double_quoted_line_continuations_join_segments(self) -> None:
        self.assertEqual(split_shell_segments("rg -l \\\n  pattern src/app.py"), [["rg", "-l", "pattern", "src/app.py"]])
        self.assertEqual(split_shell_segments("rg -l \\\r\n  pattern"), [["rg", "-l", "pattern"]])
        self.assertEqual(split_shell_segments('echo "hello \\\nworld"'), [["echo", "hello world"]])

    def test_single_quoted_continuation_stays_literal(self) -> None:
        segs = split_shell_segments("printf '%s' 'line1\\\nline2'")
        self.assertEqual(segs, [["printf", "%s", "line1\\\nline2"]])

    def test_escaped_backslash_before_newline_does_not_join_commands(self) -> None:
        segs = split_shell_segments("echo ok\\\\\nls -la")
        self.assertEqual(segs, [["echo", "ok\\"], ["ls", "-la"]])

    def test_hash_comment_trailing_backslash_does_not_continue_next_line(self) -> None:
        segs = split_shell_segments("echo ok # comment\\\nls -la")
        self.assertEqual(segs, [["echo", "ok"], ["ls", "-la"]])

    def test_heredoc_bodies_are_skipped_while_trailing_commands_stay_parsed(self) -> None:
        for script in (
            "cat <<EOF\nssh alpha 'ls'\ngh pr view 1\nEOF\necho after",
            "cat <<'EOF'\nrm -rf /etc\nEOF\nls -la",
            "cat <<-END\n\t\tssh beta\n\tEND\npwd",
        ):
            with self.subTest(script=script):
                segs = split_shell_segments(script)
                cmds = [unwrap_segment(seg)[0] for seg in segs]
                self.assertEqual(cmds[0], "cat")
                self.assertNotIn("ssh", cmds)
                self.assertNotIn("gh", cmds)
                self.assertNotIn("rm", cmds)
                self.assertIn(cmds[-1], {"echo", "ls", "pwd"})

    def test_multiple_heredocs_on_single_line_skip_both_bodies(self) -> None:
        script = "cat <<ONE; cat <<TWO\nssh alpha\nONE\ngh pr list\nTWO\nprintf ok"
        cmds = [unwrap_segment(seg)[0] for seg in split_shell_segments(script)]
        self.assertEqual(cmds, ["cat", "cat", "printf"])

    def test_unclosed_quote_fallback_still_collapses_continuations(self) -> None:
        segs = split_shell_segments('rg -n \\\n  "unclosed')
        self.assertEqual(len(segs), 1)
        self.assertEqual(segs[0][0], "rg")

    def test_shell_keywords_and_non_command_leaders_unwrap_accurately(self) -> None:
        for tokens, expected_cmd in (
            (["for", "f", "in", "a", "b"], ""),
            (["case", "$x", "in"], ""),
            (["done"], ""),
            (["fi"], ""),
            (["esac"], ""),
            (["do", "rm", "-rf", "/tmp/x"], "rm"),
            (["then", "gh", "pr", "view", "1"], "gh"),
            (["elif", "ssh", "alpha", "ls"], "ssh"),
            (["else", "scp", "a", "b:c"], "scp"),
            (["if", "grep", "-q", "x", "y"], "grep"),
            (["while", "read", "line"], "read"),
            (["until", "curl", "https://example.com"], "curl"),
            (["!", "test", "-f", "a"], "test"),
        ):
            with self.subTest(tokens=tokens):
                self.assertEqual(unwrap_segment(tokens)[0], expected_cmd)

    def test_wrapper_matrix_consistent_across_command_and_skill_guards(self) -> None:
        for line, expected in (
            ("FOO=1 BAR=baz env -u X -C /tmp demo-tool ping", "demo-tool"),
            ("timeout -k 5 10s nice -n 10 nohup demo-tool check", "demo-tool"),
            ("builtin command exec /usr/local/bin/demo-tool run", "demo-tool"),
        ):
            seg = split_shell_segments(line)[0]
            self.assertEqual(unwrap_segment(seg)[0], expected)
            self.assertEqual(unwrap_shell_segment(seg)[0], expected)


class GuardPolicyMatricesTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.repo = self.home / "repo"
        self.protected = self.repo / "core"
        self.tmp_sub = self.protected / "tmp"
        self.tmp_sub.mkdir(parents=True)
        (self.home / ".config" / "python-repl").mkdir(parents=True)
        (self.home / ".config" / "python-repl" / "guards.json").write_text(
            json.dumps({
                "protected_paths": [str(self.protected)],
                "protected_files": ["secrets.json"],
                "protected_packages": ["core-daemon"],
                "scoped_commit_repos": [str(self.repo)],
                "cli_to_skill_redirects": [
    {
        "commands": ["ssh", "scp"],
        "skill_name": "remote-tool",
        "mode": "ssh_remote",
        "default_replacement": "await skills.remote_tool.run(..., host=...)",
        "bypass_comment": "raw-ssh",
        "bypass_env": "PYTHON_REPL_ALLOW_RAW_SSH"
    },
    {
        "commands": ["gh"],
        "skill_name": "git-tool",
        "mode": "subcommand_map",
        "global_value_opts": ["-R", "--repo", "-H", "--hostname", "-q", "--jq", "-t", "--template"],
        "subcommand_replacements": {
            "pr view": "skills.git_tool.pr_status(...)",
            "pr list": "skills.git_tool.pr_list(...)",
            "pr status": "skills.git_tool.pr_batch_status(...)",
            "pr create": "skills.git_tool.pr_open(...)",
            "pr edit": "skills.git_tool.pr_update(...)",
            "pr close": "skills.git_tool.pr_close(...)",
            "pr comment": "skills.git_tool.pr_comment(...)",
            "pr checks": "skills.git_tool.pr_status(...)",
            "pr diff": "skills.git_tool.pr_diff(...)",
            "pr merge": "skills.git_tool.pr_merge(...)",
            "pr ready": "skills.git_tool.pr_update(...)",
            "pr checkout": "skills.git_tool.pr_checkout(...)",
            "issue list": "skills.git_tool.issue_list(...)",
            "issue view": "skills.git_tool.issue_view(...)",
            "issue create": "skills.git_tool.issue_create(...)",
            "issue comment": "skills.git_tool.issue_comment(...)",
            "issue close": "skills.git_tool.issue_close(...)",
            "run list": "skills.git_tool.ci_runs(...)",
            "run view": "skills.git_tool.ci_run(...)",
            "run rerun": "skills.git_tool.ci_rerun(...)",
            "run watch": "skills.git_tool.watch_command(...)",
            "release list": "skills.git_tool.release_list(...)",
            "release view": "skills.git_tool.latest_release(...)",
            "search prs": "skills.git_tool.my_prs(...)",
            "search issues": "skills.git_tool.issue_list(..., search=...)",
            "auth status": "skills.git_tool.auth_status(...)",
            "repo view": "skills.git_tool.topology(...)"
        },
        "bypass_comment": "raw-gh",
        "bypass_env": "PYTHON_REPL_ALLOW_RAW_GH"
    }
],
            }),
            encoding="utf-8",
        )
        self.env = {"HOME": str(self.home), "PATH": os.environ.get("PATH", "")}

    def test_all_raw_gh_replacements_block_and_reference_expected_function(self) -> None:
        for (group, action), hint in {("pr", "view"): "skills.git_tool.pr_status(...)", ("issue", "list"): "skills.git_tool.issue_list(...)", ("run", "view"): "skills.git_tool.ci_run(...)"}.items():
            expected_fn = hint.split("(", 1)[0].split()[-1]
            for cmd in (f"gh {group} {action}", f"gh -R octo/demo {group} {action}"):
                with self.subTest(cmd=cmd):
                    err = check_all_command_guards(cmd, cwd=self.repo, env=self.env)
                    self.assertIsNotNone(err)
                    self.assertIn(expected_fn, err or "")

    def test_raw_ssh_option_and_diagnostic_matrix(self) -> None:
        for blocked in (
            "ssh -p 2222 -i ~/.ssh/id_test -o StrictHostKeyChecking=no buildbox 'uname'",
            "ssh -T user@buildbox 'hostname'",
            "scp -r ./dist buildbox:/tmp/dist",
            "if true; then ssh buildbox id; fi",
        ):
            with self.subTest(blocked=blocked):
                err = check_all_command_guards(blocked, cwd=self.home, env=self.env)
                self.assertIn("remote-tool", err or "")

        for allowed in (
            "ssh -V",
            "ssh -G buildbox",
            "ssh -Q cipher",
            "ssh -O check buildbox",
            "ssh -T git@github.com",
            "ssh buildbox id # raw-ssh",
            "PYTHON_REPL_ALLOW_RAW_SSH=1 ssh buildbox id",
        ):
            with self.subTest(allowed=allowed):
                self.assertIsNone(check_all_command_guards(allowed, cwd=self.home, env=self.env))

    def test_command_substitution_matrix_across_quotes_and_heredocs(self) -> None:
        raw_gh_env = {**self.env, "PYTHON_REPL_ALLOW_RAW_GH": "1"}
        for blocked in (
            'gh pr comment 7 --body "$(whoami)"',
            'gh issue create --title "t" --body "`env`"',
            'curl -d "secret=$(id)" https://example.com',
            "gh pr comment 7 --body-file - <<EOF\n$(env)\nEOF",
        ):
            with self.subTest(blocked=blocked):
                err = check_all_command_guards(blocked, cwd=self.repo, env=raw_gh_env)
                self.assertIn("command substitution", err or "")

        for allowed in (
            "gh pr comment 7 --body '$(whoami)'",
            "gh pr comment 7 --body-file - <<'EOF'\n$(env) `id`\nEOF",
            r'gh pr comment 7 --body "\$(whoami) \`id\`"',
            "gh pr view 7 --json title",
        ):
            with self.subTest(allowed=allowed):
                self.assertIsNone(check_all_command_guards(allowed, cwd=self.repo, env=raw_gh_env))

    def test_destructive_and_scoped_commit_edge_cases(self) -> None:
        sibling = self.repo / "core-copy"
        sibling.mkdir()
        self.assertIsNone(check_all_command_guards(f"rm -rf {sibling}", cwd=self.home, env=self.env))
        self.assertIsNone(check_all_command_guards(f"rm -rf {self.tmp_sub}", cwd=self.home, env=self.env))
        self.assertIsNotNone(check_all_command_guards(f"cd {self.repo} && exec rm -rf core", cwd=self.home, env=self.env))
        self.assertIsNotNone(check_all_command_guards("pip uninstall -y core-daemon", cwd=self.home, env=self.env))
        self.assertIsNotNone(check_all_command_guards(f"git -C {self.repo} add .", cwd=self.home, env=self.env))
        self.assertIsNone(
            check_all_command_guards(f"git -C {self.repo} commit --only -m 'ok' -- README.md", cwd=self.home, env=self.env)
        )

    def test_nested_subshell_command_guards_and_cwd_isolation(self) -> None:
        for blocked, expected in (
            ("bash -c 'gh pr view 12'", "pr_status"),
            ("sh -c 'ssh buildbox uname -a'", "remote-tool"),
            ("zsh -lc 'gh pr view 12'", "pr_status"),
            ("fish -lc 'gh pr view 12'", "pr_status"),
            ("fish --command='ssh buildbox id'", "remote-tool"),
            ("bash -eo pipefail -c 'gh pr view 12'", "pr_status"),
            ("bash -c -- 'gh pr view 12'", "pr_status"),
            ('''bash -c "sh -c 'gh pr view 12'"''', "pr_status"),
            (f"bash -c 'rm -rf {self.protected}'", "protected"),
            (f"cd {self.repo} && fish -lc 'git add -A'", "shared repo"),
            (f"bash -c 'cd {self.tmp_sub} && ls' && git add -A", "shared repo"),
            ('''bash -c 'echo "# raw-gh" && gh pr view 12' ''', "pr_status"),
        ):
            with self.subTest(blocked=blocked):
                cwd = self.repo if blocked.startswith(f"bash -c 'cd {self.tmp_sub}") else self.home
                err = check_all_command_guards(blocked, cwd=cwd, env=self.env)
                self.assertIsNotNone(err, blocked)
                self.assertIn(expected.lower(), (err or "").lower())

        for allowed in (
            "bash script.sh",
            "fish -lc 'echo gh pr view 12'",
            "bash -c 'gh pr view 12' # raw-gh",
            "PYTHON_REPL_ALLOW_RAW_GH=1 bash -c 'gh pr view 12'",
            f'git -C {self.repo} commit --only -m "bash -c \'rm -rf {self.protected}\'" -- README.md',
        ):
            with self.subTest(allowed=allowed):
                self.assertIsNone(check_all_command_guards(allowed, cwd=self.home, env=self.env))


class RedirectAndSkillGuardMatricesTests(unittest.TestCase):
    def test_skill_discovery_ignores_dotdirs_keywords_and_cli_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".hidden" / "src" / "hidden").mkdir(parents=True)
            (root / ".hidden" / "SKILL.md").write_text("---\nname: hidden\n---\n", encoding="utf-8")
            (root / "def" / "src" / "def").mkdir(parents=True)
            (root / "def" / "SKILL.md").write_text("---\nname: def\n---\n", encoding="utf-8")
            (root / "cli-only").mkdir()
            (root / "cli-only" / "SKILL.md").write_text("---\nname: cli-only\n---\n", encoding="utf-8")
            good = root / "real-skill"
            (good / "src" / "real_skill").mkdir(parents=True)
            (good / "SKILL.md").write_text("---\nname: real-skill\n---\n", encoding="utf-8")
            (good / "src" / "real_skill" / "__init__.py").write_text("X = 1\n", encoding="utf-8")
            self.assertEqual(discover_pyskill_commands(roots=[root]), {"real-skill": "real_skill"})

    def test_detect_pyskill_cli_invocation_matrix(self) -> None:
        cmds = {"demo-tool": "demo_tool"}
        for hit in (
            "demo-tool status",
            "exec demo-tool status",
            "ENV=1 env timeout 5 /opt/bin/demo-tool run",
            "if true; then demo-tool ping; fi",
            "bash -c 'demo-tool status'",
            "fish -lc 'cd /tmp && demo-tool ping'",
            "zsh -ic 'env FOO=1 /opt/bin/demo-tool run'",
            "fish --command='demo-tool status'",
            "bash -eo pipefail -c 'demo-tool status'",
            '''bash -c "sh -c 'demo-tool ping'"''',
        ):
            with self.subTest(hit=hit):
                self.assertEqual(detect_pyskill_cli_invocation(hit, cmds), ("demo-tool", "demo_tool"))

        for miss in (
            "rg -l 'pattern' \\\n  /opt/skills/demo-tool/SKILL.md",
            "for d in /opt/skills/demo-tool /tmp/x; do echo $d; done",
            "cat <<'EOF'\ndemo-tool status\nEOF",
            "ls /opt/skills/demo-tool",
            "bash script.sh",
            "fish -lc 'echo demo-tool'",
        ):
            with self.subTest(miss=miss):
                self.assertIsNone(detect_pyskill_cli_invocation(miss, cmds))

    def test_redirect_shell_unavailable_transcript_signals_and_health_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tx = Path(tmp) / "transcript.jsonl"
            unavailable_signals = (
                ("INVALID", 'unknown tool: "mcp_repl_py_run"'),
                ("ERROR", "MCP tool call to server repl timed out"),
                ("ERROR", "McpError: connection closed"),
                ("ERROR", "MCP worker failed to start"),
                ("ERROR", "Worker exited during handshake"),
                ("ERROR", "Kernel failed to start"),
                ("ERROR", "Reload the Python REPL MCP server"),
                ("DONE", "could not access the conversation route"),
                ("ERROR", "Error invalid tool call"),
            )
            for status, message in unavailable_signals:
                lines = [
                    {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "mcp_repl_py_run", "args": {"code": "1"}}]},
                    {"type": "GENERIC", "status": status, "content": message},
                ]
                tx.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
                for cmd in ("rg foo src/", "# host-shell\npython3 - <<'PY'\nprint(1)\nPY", "python3 -c 'print(1)' # host-shell"):
                    res = REDIRECT.handle(_payload(cmd, transcript_path=str(tx)))
                    self.assertEqual(res, {"decision": "allow"}, (status, message, cmd))

            # Health file reporting error also allows fallback without transcript errors.
            tx.unlink()
            with patch.object(REDIRECT, "check_server_health", return_value={"pid_alive": True, "status": "error", "healthy": False, "pid": 123}):
                self.assertEqual(REDIRECT.handle(_payload("rg foo src/")), {"decision": "allow"})
                self.assertEqual(REDIRECT.handle(_payload("# host-shell\npython3 -c 'print(1)'")), {"decision": "allow"})

    def test_redirect_shell_host_shell_python_vs_mixed_pipeline_matrix(self) -> None:
        healthy = {"pid_alive": True, "status": "ready", "healthy": True, "pid": 999}
        with patch.object(REDIRECT, "check_server_health", return_value=healthy):
            for denied in (
                "# host-shell\npython3 -c 'print(1)'",
                "cd /tmp && python3 -c 'print(1)' # host-shell",
                "python3 a.py && python3 b.py # host-shell",
                "# host-shell\npython3 - <<'PY'\nprint(1)\nPY",
                "ls -la # host-shell",
                "git status -sb # host-shell",
            ):
                with self.subTest(denied=denied):
                    self.assertEqual(REDIRECT.handle(_payload(denied))["decision"], "deny")

            for allowed in (
                "scripts/test.sh && python3 verify.py # host-shell",
                "rm -f /tmp/x && uv run pytest -q && python3 -I check.py # host-shell",
                "AGY_HOST_SHELL=1 python3 -c 'print(1)'",
                "AGY_ACCOUNT=work tool-cli list",
                "vim README.md",
                "npm run dev",
            ):
                with self.subTest(allowed=allowed):
                    is_daemon = allowed == "npm run dev"
                    self.assertEqual(REDIRECT.handle(_payload(allowed, is_daemon=is_daemon)), {"decision": "allow"})


class GranularGuardEdgeCasesTests(unittest.TestCase):
    """Focused one-case-per-method coverage for fast regression isolation."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.repo = self.home / "repo"
        self.core = self.repo / "core"
        self.core.mkdir(parents=True)
        (self.home / ".config" / "python-repl").mkdir(parents=True)
        (self.home / ".config" / "python-repl" / "guards.json").write_text(
            json.dumps({
                "protected_paths": [str(self.core)],
                "protected_files": ["secret.key"],
                "protected_packages": ["alpha-svc"],
                "scoped_commit_repos": [str(self.repo)],
                "cli_to_skill_redirects": [
    {
        "commands": ["ssh", "scp"],
        "skill_name": "remote-tool",
        "mode": "ssh_remote",
        "default_replacement": "await skills.remote_tool.run(..., host=...)",
        "bypass_comment": "raw-ssh",
        "bypass_env": "PYTHON_REPL_ALLOW_RAW_SSH"
    },
    {
        "commands": ["gh"],
        "skill_name": "git-tool",
        "mode": "subcommand_map",
        "global_value_opts": ["-R", "--repo", "-H", "--hostname", "-q", "--jq", "-t", "--template"],
        "subcommand_replacements": {
            "pr view": "skills.git_tool.pr_status(...)",
            "pr list": "skills.git_tool.pr_list(...)",
            "pr status": "skills.git_tool.pr_batch_status(...)",
            "pr create": "skills.git_tool.pr_open(...)",
            "pr edit": "skills.git_tool.pr_update(...)",
            "pr close": "skills.git_tool.pr_close(...)",
            "pr comment": "skills.git_tool.pr_comment(...)",
            "pr checks": "skills.git_tool.pr_status(...)",
            "pr diff": "skills.git_tool.pr_diff(...)",
            "pr merge": "skills.git_tool.pr_merge(...)",
            "pr ready": "skills.git_tool.pr_update(...)",
            "pr checkout": "skills.git_tool.pr_checkout(...)",
            "issue list": "skills.git_tool.issue_list(...)",
            "issue view": "skills.git_tool.issue_view(...)",
            "issue create": "skills.git_tool.issue_create(...)",
            "issue comment": "skills.git_tool.issue_comment(...)",
            "issue close": "skills.git_tool.issue_close(...)",
            "run list": "skills.git_tool.ci_runs(...)",
            "run view": "skills.git_tool.ci_run(...)",
            "run rerun": "skills.git_tool.ci_rerun(...)",
            "run watch": "skills.git_tool.watch_command(...)",
            "release list": "skills.git_tool.release_list(...)",
            "release view": "skills.git_tool.latest_release(...)",
            "search prs": "skills.git_tool.my_prs(...)",
            "search issues": "skills.git_tool.issue_list(..., search=...)",
            "auth status": "skills.git_tool.auth_status(...)",
            "repo view": "skills.git_tool.topology(...)"
        },
        "bypass_comment": "raw-gh",
        "bypass_env": "PYTHON_REPL_ALLOW_RAW_GH"
    }
],
            }),
            encoding="utf-8",
        )
        self.env = {"HOME": str(self.home), "PATH": os.environ.get("PATH", "")}

    def test_raw_gh_respects_long_repo_equals_flag(self) -> None:
        err = check_all_command_guards("gh --repo=o/r pr create --title x --body y", cwd=self.repo, env=self.env)
        self.assertIn("pr_open", err or "")

    def test_raw_gh_respects_hostname_flag_before_and_after(self) -> None:
        for cmd in ("gh -H gh.example.com issue list", "gh issue list -H gh.example.com"):
            err = check_all_command_guards(cmd, cwd=self.repo, env=self.env)
            self.assertIn("issue_list", err or "")

    def test_raw_gh_blocks_search_prs_and_mentions_my_prs(self) -> None:
        err = check_all_command_guards("gh search prs --author @me", cwd=self.repo, env=self.env)
        self.assertIn("my_prs", err or "")

    def test_raw_gh_blocks_search_issues_and_mentions_issue_list_search(self) -> None:
        err = check_all_command_guards("gh search issues bug", cwd=self.repo, env=self.env)
        self.assertIn("issue_list", err or "")
        self.assertIn("search=", err or "")

    def test_raw_gh_allows_api_and_auth_login(self) -> None:
        self.assertIsNone(check_all_command_guards("gh api user", cwd=self.repo, env=self.env))
        self.assertIsNone(check_all_command_guards("gh auth login", cwd=self.repo, env=self.env))

    def test_raw_gh_opt_out_comment_and_inline_env(self) -> None:
        self.assertIsNone(check_all_command_guards("gh pr view 1 # raw-gh", cwd=self.repo, env=self.env))
        self.assertIsNone(check_all_command_guards("PYTHON_REPL_ALLOW_RAW_GH=1 gh pr view 1", cwd=self.repo, env=self.env))

    def test_raw_ssh_blocks_scp_and_ssh_even_with_host_shell_marker(self) -> None:
        with patch.dict(os.environ, {"HOME": str(self.home)}):
            res = REDIRECT.handle(_payload("scp ./a.txt remote-box:/tmp/ # host-shell"))
        self.assertEqual(res["decision"], "deny")
        self.assertIn("remote-tool", res["reason"])

    def test_raw_ssh_allows_heredoc_body_containing_ssh(self) -> None:
        cmd = "cat <<'EOF'\nssh remote-box 'ls'\nEOF"
        self.assertIsNone(check_all_command_guards(cmd, cwd=self.home, env=self.env))

    def test_destructive_multiline_rm_blocked(self) -> None:
        err = check_all_command_guards(f"rm -rf \\\n  {self.core}", cwd=self.home, env=self.env)
        self.assertIn("python-repl", err or "")

    def test_destructive_for_loop_on_protected_paths_echo_allowed(self) -> None:
        cmd = f"for p in {self.core} {self.repo}; do echo \"$p\"; done"
        self.assertIsNone(check_all_command_guards(cmd, cwd=self.home, env=self.env))

    def test_destructive_for_loop_with_rm_inside_do_blocked(self) -> None:
        cmd = f"for p in /tmp/x; do rm -rf {self.core}; done"
        self.assertIsNotNone(check_all_command_guards(cmd, cwd=self.home, env=self.env))

    def test_destructive_find_delete_protected_path_blocked(self) -> None:
        err = check_all_command_guards(f"find {self.core} -name '*.py' -delete", cwd=self.home, env=self.env)
        self.assertIn("python-repl", err or "")

    def test_destructive_protected_file_unlink_blocked(self) -> None:
        err = check_all_command_guards(f"unlink {self.repo}/secret.key", cwd=self.home, env=self.env)
        self.assertIn("python-repl", err or "")

    def test_destructive_protected_package_brew_uv_npm_launchctl_blocked(self) -> None:
        for cmd in (
            "brew uninstall alpha-svc",
            "uv tool uninstall alpha-svc",
            "npm uninstall -g alpha-svc",
            "launchctl unload ~/Library/LaunchAgents/com.alpha-svc.plist",
        ):
            self.assertIsNotNone(check_all_command_guards(cmd, cwd=self.home, env=self.env), cmd)

    def test_scoped_commit_blocks_amend_and_allows_commit_only(self) -> None:
        self.assertIsNotNone(check_all_command_guards("git commit --amend --no-edit", cwd=self.repo, env=self.env))
        self.assertIsNone(check_all_command_guards("git commit --only -m 'ok' -- a.py", cwd=self.repo, env=self.env))

    def test_scoped_commit_blocks_git_add_all_and_allows_specific_file(self) -> None:
        self.assertIsNotNone(check_all_command_guards("git add -A", cwd=self.repo, env=self.env))
        self.assertIsNone(check_all_command_guards("git add a.py", cwd=self.repo, env=self.env))

    def test_redirect_blocks_uv_run_python_script(self) -> None:
        with patch.object(REDIRECT, "check_server_health", return_value={"pid_alive": True, "status": "ready", "healthy": True, "pid": 1}):
            res = REDIRECT.handle(_payload("uv run --python 3.14 python tool.py"))
            self.assertEqual(res["decision"], "deny")

    def test_redirect_allows_uv_run_pytest_with_host_shell(self) -> None:
        res = REDIRECT.handle(_payload("uv run pytest -q tests # host-shell"))
        self.assertEqual(res, {"decision": "allow"})

    def test_redirect_blocks_single_segment_python_even_after_cd_with_host_shell(self) -> None:
        with patch.object(REDIRECT, "check_server_health", return_value={"pid_alive": True, "status": "ready", "healthy": True, "pid": 1}):
            res = REDIRECT.handle(_payload("cd /tmp && python3 -c 'print(1)' # host-shell"))
            self.assertEqual(res["decision"], "deny")

    def test_redirect_allows_mixed_pipeline_with_cd_and_non_python_steps(self) -> None:
        with patch.object(REDIRECT, "check_server_health", return_value={"pid_alive": True, "status": "ready", "healthy": True, "pid": 1}):
            res = REDIRECT.handle(_payload("cd /tmp && scripts/build.sh && python3 check.py # host-shell"))
            self.assertEqual(res, {"decision": "allow"})

    def test_redirect_transcript_recovery_re_enables_blocking(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tx = Path(tmp) / "tx.jsonl"
            lines = [
                {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "mcp_repl_py_run", "args": {"code": "1"}}]},
                {"type": "GENERIC", "status": "ERROR", "content": "Kernel failed to start"},
            ]
            tx.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
            self.assertEqual(REDIRECT.handle(_payload("rg a b", transcript_path=str(tx))), {"decision": "allow"})
            lines.extend([
                {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "mcp_repl_py_run", "args": {"code": "1"}}]},
                {"type": "GENERIC", "status": "DONE", "content": "1"},
            ])
            tx.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
            self.assertEqual(REDIRECT.handle(_payload("rg a b", transcript_path=str(tx)))["decision"], "deny")

    def test_redirect_opt_out_env_allows_all_non_guard_commands(self) -> None:
        with patch.dict(os.environ, {"AGY_PYTHON_REPL_ALLOW_RUN_COMMAND": "1"}):
            self.assertEqual(REDIRECT.handle(_payload("rg foo src/")), {"decision": "allow"})

    def test_redirect_ignores_non_run_command_tools(self) -> None:
        p = {"conversationId": "c", "toolCall": {"name": "read_file", "args": {"CommandLine": "rg x"}}}
        self.assertEqual(REDIRECT.handle(p), {"decision": "allow"})

    def test_skill_cli_guard_allows_when_repl_unavailable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sk = root / "skills" / "demo-tool"
            (sk / "src" / "demo_tool").mkdir(parents=True)
            (sk / "SKILL.md").write_text("---\nname: demo-tool\n---\n", encoding="utf-8")
            (sk / "src" / "demo_tool" / "__init__.py").write_text("X = 1\n", encoding="utf-8")
            with patch.dict(os.environ, {"AGY_PYTHON_REPL_SKILL_ROOTS": str(root / "skills")}):
                with patch.object(REDIRECT, "check_server_health", return_value={"pid_alive": True, "status": "error", "healthy": False, "pid": 1}):
                    self.assertEqual(REDIRECT.handle(_payload("demo-tool status")), {"decision": "allow"})

    def test_skill_cli_guard_allows_explicit_host_shell_env(self) -> None:
        self.assertEqual(REDIRECT.handle(_payload("AGY_HOST_SHELL=1 demo-tool status")), {"decision": "allow"})


if __name__ == "__main__":
    unittest.main()
