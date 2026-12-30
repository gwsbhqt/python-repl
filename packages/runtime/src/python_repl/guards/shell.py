"""Config-driven shell command parsing and safety guards."""

from __future__ import annotations

import fnmatch
import os
import re
import shlex
import subprocess
from collections.abc import Callable, Mapping
from pathlib import Path

from .policy import (
    CliRedirectRule,
    GuardPolicy,
    PathTarget,
    _expand_raw_path,
    _home_dir,
    _is_equal_or_ancestor,
    _is_inside_or_equal,
    _matches_any_path,
    _path_matches_target,
    _to_path_target,
    load_guard_policy,
)

WRAPPER_COMMANDS = frozenset({"builtin", "command", "env", "exec", "nice", "nohup", "time", "timeout"})
_PRIVILEGE_WRAPPERS = frozenset({"sudo", "doas"})
_SUDO_VALUE_OPTS = frozenset({
    "-u", "--user",
    "-g", "--group",
    "-C", "--close-from",
    "-D", "--chdir",
    "-R", "--chroot",
    "-p", "--prompt",
    "-T", "--command-timeout",
    "-U", "--other-user",
    "-h", "--host",
    "-r", "--role",
    "-t", "--type",
    "-a", "--auth-type",
    "-c", "--login-class",
})
_SUDO_SHORT_VAL_CHARS = frozenset("ugCDRpTUhrtac")
_DOAS_VALUE_OPTS = frozenset({"-u", "-C"})
_DOAS_SHORT_VAL_CHARS = frozenset("uC")
_SUBSHELL_COMMANDS = frozenset({"sh", "bash", "zsh", "fish", "dash", "ksh", "ash", "mksh"})
_POSIX_SHELL_VALUE_OPTS = frozenset({"-o", "+o", "--rcfile", "--init-file"})
_FISH_VALUE_OPTS = frozenset({"-d", "--debug", "-o", "--debug-output", "-f", "--features", "-p", "--profile", "--profile-startup"})
_MAX_SUBSHELL_DEPTH = 4
SEGMENT_SEPS = frozenset({";", ";;", "&", "&&", "|", "||", "|&", "\n"})
_SHELL_PREFIX_KEYWORDS = frozenset({"!", "{", "(", "if", "then", "elif", "else", "do", "while", "until"})
_NON_COMMAND_LEADERS = frozenset({"for", "case", "select", "done", "fi", "esac", "}", ")", "in", "function"})
_ENV_ASSIGN_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$")
_SSH_ARG_OPTS = frozenset({"-b", "-c", "-D", "-E", "-e", "-F", "-I", "-i", "-J", "-L", "-l", "-m", "-O", "-o", "-p", "-Q", "-R", "-S", "-w"})
_GH_GLOBAL_VAL_OPTS = frozenset({"-R", "--repo", "-H", "--hostname", "-q", "--jq", "-t", "--template"})
_DESTRUCTIVE_OPT_OUT_ENVS = ("PYTHON_REPL_ALLOW_DESTRUCTIVE", "AGY_ALLOW_DESTRUCTIVE")
_UNSAFE_COMMIT_OPT_OUT_ENVS = ("PYTHON_REPL_ALLOW_UNSAFE_COMMIT", "AGY_ALLOW_UNSAFE_COMMIT")
_UNSAFE_SUBST_OPT_OUT_ENVS = ("PYTHON_REPL_ALLOW_UNSAFE_SUBSTITUTION", "AGY_ALLOW_UNSAFE_SUBSTITUTION")
_GH_WRITE_ACTIONS = {"pr": frozenset({"comment", "create", "edit", "review"}), "issue": frozenset({"comment", "create", "edit"})}
_GH_API_WRITE_FLAGS = frozenset({"-f", "--field", "-F", "--raw-field", "--input"})
_CURL_BODY_FLAGS = frozenset({"-d", "--data", "--data-raw", "--data-binary", "--data-urlencode", "-F", "--form", "--json", "-T", "--upload-file"})

def _preprocess_shell_for_segments(command_line: str) -> str:
    """Strip unquoted/double-quoted backslash-newline continuations and heredoc bodies."""
    out: list[str] = []
    i = 0
    n = len(command_line)
    in_sq = False
    in_dq = False
    heredocs: list[tuple[str, bool, bool]] = []

    while i < n:
        ch = command_line[i]
        if in_sq:
            out.append(ch)
            if ch == "'":
                in_sq = False
            i += 1
            continue
        if in_dq:
            if ch == "\\" and i + 1 < n:
                if command_line[i + 1] == "\n":
                    i += 2
                    continue
                if command_line[i + 1] == "\r" and i + 2 < n and command_line[i + 2] == "\n":
                    i += 3
                    continue
                out.append(command_line[i : i + 2])
                i += 2
                continue
            out.append(ch)
            if ch == '"':
                in_dq = False
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            if command_line[i + 1] == "\n":
                i += 2
                continue
            if command_line[i + 1] == "\r" and i + 2 < n and command_line[i + 2] == "\n":
                i += 3
                continue
            out.append(command_line[i : i + 2])
            i += 2
            continue
        if ch == "#" and (i == 0 or command_line[i - 1] in " \t\r\n;|&({"):
            line_end = command_line.find("\n", i)
            if line_end == -1:
                break
            i = line_end
            continue
        if ch == "'":
            in_sq = True
            out.append(ch)
            i += 1
            continue
        if ch == '"':
            in_dq = True
            out.append(ch)
            i += 1
            continue
        hd = _parse_heredoc_marker(command_line, i)
        if hd is not None:
            heredocs.append(hd[:3])
            out.append(command_line[i : hd[3]])
            i = hd[3]
            continue
        if ch == "\n" and heredocs:
            out.append("\n")
            i += 1
            for delim, _, hd_strip in heredocs:
                while i < n:
                    line_end = command_line.find("\n", i)
                    line = command_line[i:] if line_end == -1 else command_line[i:line_end]
                    candidate = line.rstrip("\r")
                    if (candidate.lstrip("\t") if hd_strip else candidate) == delim:
                        i = n if line_end == -1 else line_end + 1
                        break
                    i = n if line_end == -1 else line_end + 1
            heredocs.clear()
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def split_shell_segments(command_line: str) -> list[list[str]]:
    """Split a shell command line into non-empty token segments on shell operators."""
    cleaned = _preprocess_shell_for_segments(command_line)
    try:
        lexer = shlex.shlex(cleaned, posix=True, punctuation_chars=";&|")
        lexer.whitespace = " \t\r"
        lexer.whitespace_split = False
        tokens = list(lexer)
    except ValueError:
        raw_parts = re.split(r"(?:&&|\|\||[;|\n])", cleaned)
        return [part.split() for part in raw_parts if part.strip()]

    segments: list[list[str]] = []
    current: list[str] = []
    for tok in tokens:
        if tok in SEGMENT_SEPS or (tok and set(tok) <= set(";&|\n")):
            if current:
                segments.append(current)
                current = []
        else:
            current.append(tok)
    if current:
        segments.append(current)
    return segments


def _short_opt_consumes_next(opt: str, val_chars: frozenset[str]) -> bool:
    if not opt.startswith("-") or opt.startswith("--") or len(opt) < 2:
        return False
    body = opt[1:]
    for idx, ch in enumerate(body):
        if ch in val_chars:
            # Attached values (e.g. -uroot) do not consume the following argv token.
            return idx == len(body) - 1
    return False


def _skip_wrapper_and_opts(base: str, tokens: list[str], idx: int) -> int:
    n = len(tokens)
    i = idx + 1
    while i < n and tokens[i].startswith("-"):
        opt = tokens[i]
        i += 1
        if opt == "--":
            break
        if base == "env" and opt in ("-u", "-C", "-S", "--unset", "--chdir") and i < n:
            i += 1
        elif base == "timeout" and opt in ("-k", "-s", "--kill-after", "--signal") and i < n:
            i += 1
        elif base == "nice" and opt == "-n" and i < n:
            i += 1
        elif base == "sudo" and (opt in _SUDO_VALUE_OPTS or _short_opt_consumes_next(opt, _SUDO_SHORT_VAL_CHARS)) and i < n:
            i += 1
        elif base == "doas" and (opt in _DOAS_VALUE_OPTS or _short_opt_consumes_next(opt, _DOAS_SHORT_VAL_CHARS)) and i < n:
            i += 1
    if base == "timeout" and i < n and re.fullmatch(r"\d+(?:\.\d+)?[smhd]?", tokens[i]):
        i += 1
    return i


def unwrap_segment(tokens: list[str], *, strip_privilege: bool = True) -> tuple[str, list[str]]:
    """Return (command_basename, remaining_args) after stripping keywords, env vars, and wrappers."""
    wrappers = WRAPPER_COMMANDS | _PRIVILEGE_WRAPPERS if strip_privilege else WRAPPER_COMMANDS
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if tok in _NON_COMMAND_LEADERS:
            return "", []
        if tok in _SHELL_PREFIX_KEYWORDS or _ENV_ASSIGN_RE.match(tok):
            i += 1
            continue
        base = Path(tok).name
        if base in wrappers:
            i = _skip_wrapper_and_opts(base, tokens, i)
            continue
        return base, tokens[i + 1 :]
    return "", []


def extract_subshell_scripts(cmd: str, args: list[str]) -> list[str]:
    """Extract inline command strings passed via -c / --command to nested shells."""
    if cmd not in _SUBSHELL_COMMANDS or not args:
        return []
    scripts: list[str] = []
    i = 0
    n = len(args)
    if cmd == "fish":
        while i < n:
            tok = args[i]
            if tok == "--":
                break
            if tok in ("-c", "--command", "-C", "--init-command"):
                if i + 1 < n:
                    scripts.append(args[i + 1])
                    i += 2
                    continue
                break
            if tok.startswith("--command="):
                scripts.append(tok.split("=", 1)[1])
                i += 1
                continue
            if tok.startswith("--init-command="):
                scripts.append(tok.split("=", 1)[1])
                i += 1
                continue
            if tok in _FISH_VALUE_OPTS:
                i += 2
                continue
            if tok.startswith("-") and not tok.startswith("--") and len(tok) > 1:
                flags = tok[1:]
                if "c" in flags or "C" in flags:
                    if i + 1 < n:
                        scripts.append(args[i + 1])
                        i += 2
                        continue
                    break
                i += 1
                continue
            break
        return [s for s in scripts if s and s.strip()]

    saw_c = False
    while i < n:
        tok = args[i]
        if tok == "--":
            i += 1
            break
        if tok in _POSIX_SHELL_VALUE_OPTS:
            i += 2
            continue
        if tok.startswith("--"):
            i += 1
            continue
        if (tok.startswith("-") or tok.startswith("+")) and len(tok) > 1:
            flags = tok[1:]
            if tok.startswith("-") and "c" in flags:
                saw_c = True
            if flags.endswith("o"):
                i += 2
                continue
            i += 1
            continue
        break
    if saw_c and i < n and args[i].strip():
        scripts.append(args[i])
    return scripts


def iter_shell_segments_recursive(command_line: str, *, _depth: int = 0) -> list[list[str]]:
    """Return shell segments including recursively expanded inline subshell scripts."""
    out: list[list[str]] = []
    for seg in split_shell_segments(command_line):
        out.append(seg)
        if _depth < _MAX_SUBSHELL_DEPTH:
            cmd, args = unwrap_segment(seg)
            if cmd in _SUBSHELL_COMMANDS:
                for inner in extract_subshell_scripts(cmd, args):
                    out.extend(iter_shell_segments_recursive(inner, _depth=_depth + 1))
    return out


def segment_env_assignments(tokens: list[str]) -> tuple[dict[str, str], bool]:
    """Extract leading/wrapper/export VAR=VALUE assignments from a parsed shell segment.

    Returns (assignments, persists_in_shell), where persists_in_shell is True for pure
    assignment segments (`FOO=1; cmd`) and `export FOO=1` declarations.
    """
    out: dict[str, str] = {}
    i = 0
    n = len(tokens)
    saw_wrapper = False
    wrappers = WRAPPER_COMMANDS | _PRIVILEGE_WRAPPERS
    while i < n:
        tok = tokens[i]
        if tok in _NON_COMMAND_LEADERS:
            return {}, False
        if tok in _SHELL_PREFIX_KEYWORDS:
            i += 1
            continue
        m = _ENV_ASSIGN_RE.match(tok)
        if m:
            out[m.group(1)] = m.group(2)
            i += 1
            continue
        base = Path(tok).name
        if base == "export" and not saw_wrapper:
            i += 1
            while i < n and tokens[i].startswith("-"):
                opt = tokens[i]
                i += 1
                if opt == "--":
                    break
            while i < n:
                em = _ENV_ASSIGN_RE.match(tokens[i])
                if em:
                    out[em.group(1)] = em.group(2)
                i += 1
            return out, bool(out)
        if base in wrappers:
            saw_wrapper = True
            i = _skip_wrapper_and_opts(base, tokens, i)
            continue
        return out, False
    return out, (bool(out) and not saw_wrapper)


def _inline_env_overrides(tokens: list[str]) -> dict[str, str]:
    assignments, _ = segment_env_assignments(tokens)
    return assignments


def has_unquoted_comment_marker(command_line: str, marker: str) -> bool:
    """Return True if `# <marker>` appears in an unquoted shell comment outside heredocs."""
    if not marker or "#" not in command_line:
        return False
    comments = _extract_unquoted_comments(command_line)
    if not comments:
        return False
    return bool(re.search(rf"(?:^|\s)#\s*{re.escape(marker)}\b", comments))


def has_lexical_env_assignment(
    command_line: str,
    predicate: Callable[[str, str], bool],
) -> bool:
    """Return True if any shell segment performs a lexical env assignment matching predicate(key, value)."""
    for seg in split_shell_segments(command_line):
        assignments, _ = segment_env_assignments(seg)
        for key, value in assignments.items():
            if predicate(key, value):
                return True
    return False


def _advance_cwd(cur_dir: Path, cmd: str, args: list[str], home: Path) -> Path:
    if cmd not in ("cd", "pushd"):
        return cur_dir
    dest: str | None = None
    for a in args:
        if a == "--":
            continue
        if a == "-":
            return cur_dir
        if not a.startswith("-"):
            dest = a
            break
    target = home if dest is None else Path(_expand_raw_path(dest, cur_dir, home))
    return Path(os.path.normpath(str(target)))


def _is_raw_remote_ssh_segment(cmd: str, args: list[str]) -> bool:
    if cmd == "scp":
        return True
    if cmd != "ssh":
        return False
    has_dash_t = False
    positionals = 0
    i = 0
    n = len(args)
    while i < n:
        arg = args[i]
        if arg == "--":
            positionals += n - i - 1
            break
        if arg in ("-V", "-h", "--help", "-G", "-Q") or arg.startswith("-O") or arg == "-O":
            return False
        if arg == "-T":
            has_dash_t = True
            i += 1
            continue
        if arg in _SSH_ARG_OPTS:
            i += 2
            continue
        if arg.startswith("-"):
            i += 1
            continue
        if arg == "@" and i + 1 < n:
            i += 2
            continue
        positionals += 1
        i += 1
    if has_dash_t and positionals <= 1:
        return False
    return True




def _rule_bypass_envs(rule: CliRedirectRule) -> tuple[str, ...]:
    if rule.bypass_envs:
        return rule.bypass_envs
    return (rule.bypass_env,) if rule.bypass_env else ()


def _format_guard_message(template: str, **values: str) -> str:
    try:
        return template.format(**values)
    except (KeyError, IndexError, ValueError):
        out = template
        for key, value in values.items():
            out = out.replace("{" + key + "}", value)
        return out


def _env_flag_enabled(
    var_names: tuple[str, ...],
    env: Mapping[str, str],
    shell_env: Mapping[str, str] | None = None,
    seg_env: Mapping[str, str] | None = None,
) -> bool:
    for var in var_names:
        if env.get(var) == "1":
            return True
        if shell_env and shell_env.get(var) == "1":
            return True
        if seg_env and seg_env.get(var) == "1":
            return True
    return False


def _bypass_matched(
    rule: CliRedirectRule,
    command_line: str,
    env: Mapping[str, str],
    raw_seg: list[str] | None = None,
    shell_env: Mapping[str, str] | None = None,
) -> bool:
    bypass_envs = _rule_bypass_envs(rule)
    if bypass_envs:
        seg_env = _inline_env_overrides(raw_seg) if raw_seg is not None else None
        if _env_flag_enabled(bypass_envs, env, shell_env, seg_env):
            return True
    if rule.bypass_comment and has_unquoted_comment_marker(command_line, rule.bypass_comment):
        return True
    return False


def _extract_subcommand_match(
    args: list[str],
    global_value_opts: frozenset[str],
    replacements: dict[tuple[str, ...], str],
) -> tuple[str, ...] | None:
    if not replacements:
        return None
    pos: list[str] = []
    i = 0
    n = len(args)
    while i < n:
        tok = args[i]
        if tok == "--":
            pos.extend(args[i + 1 :])
            break
        if tok in ("--help", "--version"):
            return None
        if tok in global_value_opts and i + 1 < n:
            i += 2
            continue
        if not tok.startswith("-"):
            pos.append(tok)
        i += 1
    max_len = min(len(pos), max(len(k) for k in replacements))
    for k in range(max_len, 0, -1):
        candidate = tuple(pos[:k])
        if candidate in replacements:
            return candidate
    return None


def check_cli_redirects(
    command_line: str,
    parsed_segments: list[tuple[str, list[str], list[str]]],
    *,
    policy: GuardPolicy,
    env: Mapping[str, str],
) -> str | None:
    """Enforce config-driven CLI-to-skill redirects from policy.cli_to_skill_redirects."""
    for rule in policy.cli_to_skill_redirects:
        if _bypass_matched(rule, command_line, env):
            continue
        sub_map = dict(rule.subcommand_replacements)
        shell_env: dict[str, str] = {}
        for cmd, args, raw_seg in parsed_segments:
            seg_env, persists = segment_env_assignments(raw_seg)
            if persists:
                shell_env.update(seg_env)
            if not cmd or cmd not in rule.commands:
                continue
            if _bypass_matched(rule, command_line, env, raw_seg, shell_env):
                continue
            if rule.mode == "ssh_remote":
                if not _is_raw_remote_ssh_segment(cmd, args):
                    continue
                if rule.message:
                    return _format_guard_message(rule.message, cmd=cmd, replacement=rule.default_replacement, skill_name=rule.skill_name)
                repl = rule.default_replacement or f"skills.{rule.skill_name.replace('-', '_')}"
                envs = _rule_bypass_envs(rule)
                hint = f" Add # {rule.bypass_comment} or set {envs[0]}=1 to bypass." if rule.bypass_comment or envs else ""
                return f"Blocked by python-repl guard: raw {cmd} is blocked. Read {rule.skill_name} and use {repl} instead.{hint}"
            if rule.mode == "subcommand_map":
                hit = _extract_subcommand_match(args, rule.global_value_opts, sub_map)
                if hit is None:
                    continue
                group = hit[0]
                action = " ".join(hit[1:])
                subcommand = " ".join(hit)
                replacement = sub_map[hit]
                if rule.message:
                    return _format_guard_message(
                        rule.message,
                        cmd=cmd,
                        group=group,
                        action=action,
                        subcommand=subcommand,
                        replacement=replacement,
                        skill_name=rule.skill_name,
                    )
                envs = _rule_bypass_envs(rule)
                hint = f" Add # {rule.bypass_comment} or set {envs[0]}=1 to bypass." if rule.bypass_comment or envs else ""
                return f"Blocked by python-repl guard: raw '{cmd} {subcommand}' is blocked. Read {rule.skill_name} and use {replacement} instead.{hint}"
            if rule.message:
                return _format_guard_message(rule.message, cmd=cmd, replacement=rule.default_replacement, skill_name=rule.skill_name)
            repl = rule.default_replacement or f"skills.{rule.skill_name.replace('-', '_')}"
            return f"Blocked by python-repl guard: raw '{cmd}' is blocked. Read {rule.skill_name} and use {repl} instead."
    return None

def _matches_protected_file(candidate: PathTarget, policy: GuardPolicy) -> bool:
    if candidate.lexical.name in policy.protected_file_names:
        return True
    return _matches_any_path(candidate, policy.protected_file_targets)


def _wildcard_hits_protected(raw: str, cwd: Path, home: Path, policy: GuardPolicy, *, recursive: bool) -> bool:
    if not any(ch in raw for ch in "*?["):
        return False
    expanded = _expand_raw_path(raw, cwd, home)
    parent_str, _, pat = expanded.rpartition("/")
    parent_target = _to_path_target(parent_str or "/", cwd, home)
    if parent_target is None or not pat:
        return False
    for prot in policy.protected_paths:
        if recursive and _path_matches_target(parent_target, prot) and pat in ("*", "**"):
            return True
        for base in (prot.lexical, prot.resolved):
            for p_base in (parent_target.lexical, parent_target.resolved):
                if p_base in base.parents:
                    rel_first = base.relative_to(p_base).parts[0]
                    if fnmatch.fnmatchcase(rel_first, pat):
                        return True
    for fname in policy.protected_file_names:
        if fnmatch.fnmatchcase(fname, pat) and (
            _matches_any_path(parent_target, policy.protected_paths)
            or any(_is_equal_or_ancestor(prot, parent_target) for prot in policy.protected_paths)
            or any(_is_equal_or_ancestor(parent_target, prot) for prot in policy.protected_paths)
        ):
            return True
    return False


def _extract_non_flag_args(args: list[str], value_opts: frozenset[str] = frozenset()) -> tuple[list[str], list[str]]:
    flags: list[str] = []
    positionals: list[str] = []
    after_dd = False
    i = 0
    while i < len(args):
        arg = args[i]
        if not after_dd and arg == "--":
            after_dd = True
            i += 1
            continue
        if not after_dd and arg.startswith("-") and len(arg) > 1:
            flags.append(arg)
            if arg in value_opts and i + 1 < len(args):
                i += 2
                continue
            i += 1
            continue
        positionals.append(arg)
        i += 1
    return flags, positionals


def _has_short_or_long_flag(flags: list[str], short_chars: str, long_names: tuple[str, ...]) -> bool:
    for f in flags:
        if f in long_names:
            return True
        if f.startswith("-") and not f.startswith("--") and any(c in f[1:] for c in short_chars):
            return True
    return False


def _matches_protected_package(raw_pkg: str, protected_pkgs: frozenset[str]) -> str | None:
    if not protected_pkgs:
        return None
    cleaned = raw_pkg.strip().lower()
    if not cleaned:
        return None
    stem = cleaned.rsplit("/", 1)[-1]
    if stem.endswith(".plist"):
        stem = stem[:-6]
    if cleaned in protected_pkgs or stem in protected_pkgs:
        return raw_pkg
    for pkg in protected_pkgs:
        if re.search(rf"(?:^|[._-]){re.escape(pkg)}(?:$|[._-])", stem):
            return pkg
    return None


def _check_package_teardown(cmd: str, args: list[str], cwd: Path, home: Path, policy: GuardPolicy) -> str | None:
    if not policy.protected_packages:
        return None
    _flags, pos = _extract_non_flag_args(args)
    if not pos:
        return None
    sub = pos[0]
    targets: list[str] = []
    if cmd == "brew" and sub in ("uninstall", "remove", "rm", "zap"):
        targets = pos[1:]
    elif cmd == "brew" and len(pos) >= 3 and sub == "services" and pos[1] in ("stop", "cleanup"):
        targets = pos[2:]
    elif cmd in ("pip", "pip3") and sub == "uninstall":
        targets = pos[1:]
    elif cmd == "uv" and len(pos) >= 3 and pos[:2] in (["tool", "uninstall"], ["pip", "uninstall"]):
        targets = pos[2:]
    elif cmd in ("npm", "pnpm") and sub in ("uninstall", "remove", "rm", "un"):
        targets = pos[1:]
    elif cmd == "launchctl" and sub in ("unload", "bootout", "remove"):
        targets = pos[1:]
    elif cmd == "docker" and sub in ("rm", "rmi", "stop"):
        targets = pos[1:]
    elif cmd == "docker" and len(pos) >= 2 and sub == "compose" and pos[1] in ("down", "rm", "stop"):
        cwd_target = PathTarget(cwd, cwd.resolve(strict=False))
        if _is_inside_or_equal(cwd_target, policy.protected_paths):
            return f"Blocked by python-repl guard: '{cmd} compose {pos[1]}' inside protected path '{cwd}'."
    for raw in targets:
        hit = _matches_protected_package(raw, policy.protected_packages)
        if hit:
            return (
                f"Blocked by python-repl guard: '{cmd} {sub}' targets protected service/package '{hit}'. "
                "Add # allow-destructive (or PYTHON_REPL_ALLOW_DESTRUCTIVE=1) only with explicit user approval."
            )
    return None


def _check_path_destruction(cmd: str, args: list[str], cwd: Path, home: Path, policy: GuardPolicy) -> str | None:
    if not policy.protected_paths and not policy.protected_file_names and not policy.protected_file_targets:
        return None
    mv_dest: str | None = None
    if cmd == "rm":
        flags, pos = _extract_non_flag_args(args)
        recursive = _has_short_or_long_flag(flags, "rR", ("--recursive",))
        candidates = pos
    elif cmd in ("rmdir", "unlink", "trash", "shred"):
        _flags, candidates = _extract_non_flag_args(args)
        recursive = cmd == "rmdir"
    elif cmd == "mv":
        flags, pos = _extract_non_flag_args(args, frozenset({"-t", "--target-directory"}))
        has_t = any(f == "-t" or f.startswith("--target-directory") for f in flags)
        candidates = pos if has_t else pos[:-1]
        if has_t:
            for idx, tok in enumerate(args):
                if tok == "--":
                    break
                if tok in ("-t", "--target-directory") and idx + 1 < len(args):
                    mv_dest = args[idx + 1]
                    break
                if tok.startswith("--target-directory="):
                    mv_dest = tok.split("=", 1)[1]
                    break
        elif len(pos) >= 2:
            mv_dest = pos[-1]
        recursive = True
    elif cmd == "find":
        has_delete = "-delete" in args or (("-exec" in args or "-execdir" in args) and any(a in ("rm", "rmdir", "unlink") or Path(a).name in ("rm", "rmdir", "unlink") for a in args))
        if not has_delete:
            return None
        candidates = []
        for a in args:
            if a.startswith("-") or a in ("(", "!"):
                break
            candidates.append(a)
        recursive = True
    else:
        return None

    for raw in candidates:
        if _wildcard_hits_protected(raw, cwd, home, policy, recursive=recursive):
            return (
                f"Blocked by python-repl guard: '{cmd}' wildcard '{raw}' hits protected paths/files. "
                "Delete specific non-protected files, or add # allow-destructive only if intended."
            )
        target = _to_path_target(raw, cwd, home)
        if target is None:
            continue
        if _matches_protected_file(target, policy):
            return (
                f"Blocked by python-repl guard: '{cmd}' targets protected file '{raw}'. "
                "Add # allow-destructive (or PYTHON_REPL_ALLOW_DESTRUCTIVE=1) only with explicit user approval."
            )
        for prot in policy.protected_paths:
            if _path_matches_target(target, prot):
                return (
                    f"Blocked by python-repl guard: '{cmd}' targets protected directory '{raw}'. "
                    "Single non-protected files inside it can still be deleted individually, "
                    "or add # allow-destructive only with explicit user approval."
                )
            if recursive and _is_equal_or_ancestor(target, prot):
                return (
                    f"Blocked by python-repl guard: recursive '{cmd}' on '{raw}' would wipe protected directory '{prot.lexical}'. "
                    "Add # allow-destructive only with explicit user approval."
                )
    if mv_dest:
        dest_target = _to_path_target(mv_dest, cwd, home)
        if dest_target is not None:
            if _matches_protected_file(dest_target, policy):
                return (
                    f"Blocked by python-repl guard: 'mv' destination '{mv_dest}' overwrites protected file. "
                    "Add # allow-destructive (or PYTHON_REPL_ALLOW_DESTRUCTIVE=1) only with explicit user approval."
                )
            if mv_dest.endswith("/") or dest_target.resolved.is_dir():
                for src in candidates:
                    src_name = Path(src.rstrip("/")).name
                    if src_name:
                        placed = _to_path_target(str(dest_target.lexical / src_name), cwd, home)
                        if placed is not None and _matches_protected_file(placed, policy):
                            return (
                                f"Blocked by python-repl guard: 'mv' into '{mv_dest}' overwrites protected file '{src_name}'. "
                                "Add # allow-destructive (or PYTHON_REPL_ALLOW_DESTRUCTIVE=1) only with explicit user approval."
                            )
    return None


def check_destructive_command(
    command_line: str,
    parsed_segments: list[tuple[str, list[str], list[str]]],
    *,
    cwd: Path,
    policy: GuardPolicy,
    env: Mapping[str, str],
) -> str | None:
    """Block whole-dir deletion, protected-file deletion, and core package/service uninstall."""
    if _env_flag_enabled(_DESTRUCTIVE_OPT_OUT_ENVS, env) or has_unquoted_comment_marker(command_line, "allow-destructive"):
        return None
    if not (policy.protected_paths or policy.protected_file_names or policy.protected_file_targets or policy.protected_packages):
        return None
    home = _home_dir(env)
    cur_dir = cwd
    shell_env: dict[str, str] = {}
    for cmd, args, raw_seg in parsed_segments:
        seg_env, persists = segment_env_assignments(raw_seg)
        if persists:
            shell_env.update(seg_env)
        if not cmd:
            continue
        if _env_flag_enabled(_DESTRUCTIVE_OPT_OUT_ENVS, env, shell_env, seg_env):
            cur_dir = _advance_cwd(cur_dir, cmd, args, home)
            continue
        if cmd in ("cd", "pushd"):
            cur_dir = _advance_cwd(cur_dir, cmd, args, home)
            continue
        err = _check_path_destruction(cmd, args, cur_dir, home, policy)
        if err:
            return err
        err = _check_package_teardown(cmd, args, cur_dir, home, policy)
        if err:
            return err
    return None


def _parse_git_invocation(args: list[str], cur_dir: Path, home: Path) -> tuple[Path, str, list[str]]:
    i = 0
    n = len(args)
    repo_dir = cur_dir
    global_val_opts = frozenset({"-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--exec-path", "--config-env"})
    while i < n:
        tok = args[i]
        if tok == "-C" and i + 1 < n:
            repo_dir = Path(os.path.normpath(_expand_raw_path(args[i + 1], repo_dir, home)))
            i += 2
            continue
        if tok.startswith("-C") and len(tok) > 2:
            repo_dir = Path(os.path.normpath(_expand_raw_path(tok[2:], repo_dir, home)))
            i += 1
            continue
        if tok in global_val_opts and i + 1 < n:
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        return repo_dir, tok, args[i + 1 :]
    return repo_dir, "", []


def _parse_git_commit_args(commit_args: list[str]) -> tuple[bool, bool, bool, list[str]]:
    """Return (has_all_flag, has_pathspecs, is_state_continue, pathspecs)."""
    has_all = False
    has_pathspecs = False
    is_state_continue = False
    pathspecs: list[str] = []
    # Note: -S (--gpg-sign) and -u (--untracked-files) only accept attached optional args, never the next argv token.
    val_opts = frozenset({"-m", "-F", "-C", "-c", "-t", "--message", "--file", "--reuse-message", "--reedit-message", "--template", "--author", "--date", "--cleanup", "--fixup", "--squash", "--pathspec-from-file", "--trailer"})
    value_cluster_chars = set("mFCct")
    i = 0
    n = len(commit_args)
    while i < n:
        tok = commit_args[i]
        if tok == "--":
            if i + 1 < n:
                has_pathspecs = True
                pathspecs.extend(commit_args[i + 1 :])
            break
        if tok in ("--continue", "--abort", "--skip", "--quit"):
            is_state_continue = True
        if tok == "--all":
            has_all = True
            i += 1
            continue
        if tok.startswith("--pathspec-from-file="):
            has_pathspecs = True
            i += 1
            continue
        if tok in ("-o", "--only"):
            i += 1
            continue
        if tok.startswith("--"):
            if tok in val_opts and i + 1 < n:
                if tok == "--pathspec-from-file":
                    has_pathspecs = True
                i += 2
            else:
                i += 1
            continue
        if tok.startswith("-") and len(tok) > 1:
            body = tok[1:]
            needs_next = False
            for idx, ch in enumerate(body):
                if ch == "a":
                    has_all = True
                elif ch in value_cluster_chars:
                    if idx == len(body) - 1:
                        needs_next = True
                    break
            i += 2 if (needs_next and i + 1 < n) else 1
            continue
        has_pathspecs = True
        pathspecs.append(tok)
        i += 1
    return has_all, has_pathspecs, is_state_continue, pathspecs


def _is_gitlink_path(repo_dir: Path, target: PathTarget, repo_target: PathTarget) -> bool:
    if target.resolved == repo_target.resolved:
        return False
    try:
        rel = os.path.relpath(str(target.resolved), str(repo_target.resolved))
    except ValueError:
        return False
    if rel in (".", "..") or rel.startswith(f"..{os.sep}"):
        return False
    try:
        res = subprocess.run(
            ["git", "-C", str(repo_dir), "ls-files", "--stage", "--", rel],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if res.returncode != 0:
        return False
    lines = [line.strip() for line in res.stdout.splitlines() if line.strip()]
    return bool(lines) and all(line.startswith("160000 ") for line in lines)


def check_unsafe_git_commit(
    command_line: str,
    parsed_segments: list[tuple[str, list[str], list[str]]],
    *,
    cwd: Path,
    policy: GuardPolicy,
    env: Mapping[str, str],
) -> str | None:
    """Block 'git commit -a/--all' everywhere and unscoped commits/adds in shared repos."""
    if _env_flag_enabled(_UNSAFE_COMMIT_OPT_OUT_ENVS, env) or has_unquoted_comment_marker(command_line, "unsafe-commit"):
        return None
    if not any(cmd == "git" for cmd, _args, _raw in parsed_segments):
        return None
    home = _home_dir(env)
    cur_dir = cwd
    shell_env: dict[str, str] = {}
    for cmd, args, raw_seg in parsed_segments:
        seg_env, persists = segment_env_assignments(raw_seg)
        if persists:
            shell_env.update(seg_env)
        if not cmd:
            continue
        if cmd in ("cd", "pushd"):
            cur_dir = _advance_cwd(cur_dir, cmd, args, home)
            continue
        if cmd != "git" or _env_flag_enabled(_UNSAFE_COMMIT_OPT_OUT_ENVS, env, shell_env, seg_env):
            continue
        repo_dir, subcmd, subargs = _parse_git_invocation(args, cur_dir, home)
        repo_target = PathTarget(repo_dir, repo_dir.resolve(strict=False))
        in_scoped = (env.get("PYTHON_REPL_SCOPED_COMMIT_ONLY") == "1" or env.get("AGY_SCOPED_COMMIT_ONLY") == "1") or _is_inside_or_equal(repo_target, policy.scoped_commit_repos)
        if subcmd == "commit":
            has_all, has_pathspecs, is_state_continue, pathspecs = _parse_git_commit_args(subargs)
            if has_all:
                return (
                    "Blocked by python-repl guard: 'git commit -a/--all' sweeps unrelated workspace changes. "
                    "Use 'git commit --only -m \"...\" -- <your-files...>' instead "
                    "(or add # unsafe-commit only if intentional)."
                )
            if in_scoped and not is_state_continue and not has_pathspecs:
                return (
                    "Blocked by python-repl guard: bare 'git commit' in a shared multi-session repo can sweep another session's staged files. "
                    "Check 'git diff --cached --name-only' and commit explicitly with "
                    "'git commit --only -m \"...\" -- <your-files...>' (or # unsafe-commit after verifying the index)."
                )
            if in_scoped and not is_state_continue and pathspecs:
                for p in pathspecs:
                    if p in (".", "./", "/", ":", ":/"):
                        return (
                            f"Blocked by python-repl guard: 'git commit ... {p}' in a shared repo sweeps concurrent changes. "
                            "Pass explicit file paths instead (or add # unsafe-commit if intentional)."
                        )
                    t = _to_path_target(p, repo_dir, home)
                    if (
                        t is not None
                        and _matches_any_path(t, policy.scoped_commit_repos)
                        and not _is_gitlink_path(repo_dir, t, repo_target)
                    ):
                        return (
                            f"Blocked by python-repl guard: 'git commit ... {p}' targets the whole shared repo root. "
                            "Pass explicit file paths instead."
                        )
        elif subcmd == "add" and in_scoped:
            flags, pos = _extract_non_flag_args(subargs)
            if _has_short_or_long_flag(flags, "Au", ("--all", "--update")):
                return (
                    "Blocked by python-repl guard: 'git add -A/--all/-u' in a shared repo sweeps concurrent changes. "
                    "Stage explicit file paths instead (or add # unsafe-commit if intentional)."
                )
            for p in pos:
                if p in (".", "./", "/", ":/"):
                    return (
                        f"Blocked by python-repl guard: 'git add {p}' in a shared repo sweeps concurrent changes. "
                        "Stage explicit file paths instead (or add # unsafe-commit if intentional)."
                    )
                t = _to_path_target(p, repo_dir, home)
                if (
                    t is not None
                    and _matches_any_path(t, policy.scoped_commit_repos)
                    and not _is_gitlink_path(repo_dir, t, repo_target)
                ):
                    return (
                        f"Blocked by python-repl guard: 'git add {p}' targets the whole shared repo root. "
                        "Stage explicit file paths instead."
                    )
    return None


def _is_external_write_segment(
    cmd: str,
    args: list[str],
    external_write_commands: frozenset[str] = frozenset({"gh", "curl"}),
) -> bool:
    if cmd not in external_write_commands:
        return False
    if cmd == "gh":
        pos: list[str] = []
        i = 0
        has_api_write = False
        while i < len(args):
            tok = args[i]
            if tok in _GH_GLOBAL_VAL_OPTS and i + 1 < len(args):
                i += 2
                continue
            if tok in _GH_API_WRITE_FLAGS or any(tok.startswith(f + "=") for f in _GH_API_WRITE_FLAGS):
                has_api_write = True
            elif tok in ("-X", "--method") and i + 1 < len(args) and args[i + 1].upper() in ("POST", "PATCH", "PUT", "DELETE"):
                has_api_write = True
            elif not tok.startswith("-"):
                pos.append(tok)
            i += 1
        if not pos:
            return False
        if pos[0] == "api":
            return has_api_write
        return len(pos) >= 2 and pos[1] in _GH_WRITE_ACTIONS.get(pos[0], ())
    if cmd == "curl":
        return any(tok in _CURL_BODY_FLAGS or any(tok.startswith(f + "=") for f in _CURL_BODY_FLAGS) for tok in args)
    return True


def _parse_heredoc_marker(text: str, pos: int) -> tuple[str, bool, bool, int] | None:
    if pos + 1 >= len(text) or text[pos : pos + 2] != "<<" or (pos + 2 < len(text) and text[pos + 2] == "<"):
        return None
    j = pos + 2
    strip_tabs = j < len(text) and text[j] == "-"
    if strip_tabs:
        j += 1
    while j < len(text) and text[j] in " \t":
        j += 1
    if j < len(text) and text[j] in ("'", '"'):
        end_q = text.find(text[j], j + 1)
        if end_q != -1:
            return text[j + 1 : end_q], True, strip_tabs, end_q + 1
    k = j
    while k < len(text) and (text[k].isalnum() or text[k] in "_-"):
        k += 1
    return (text[j:k], False, strip_tabs, k) if k > j else None


def _scan_shell_chunks(command_line: str) -> list[tuple[str, bool]]:
    """Split shell command line into (raw_chunk, has_unsafe_command_substitution) preserving heredoc scope."""
    results: list[tuple[str, bool]] = []
    start = 0
    i = 0
    n = len(command_line)
    in_sq = False
    in_dq = False
    has_subst = False
    heredocs: list[tuple[str, bool, bool]] = []

    def _flush(end_pos: int) -> None:
        nonlocal start, has_subst
        chunk = command_line[start:end_pos]
        if chunk.strip():
            results.append((chunk, has_subst))
        has_subst = False

    while i < n:
        ch = command_line[i]
        if in_sq:
            if ch == "'":
                in_sq = False
            i += 1
            continue
        if in_dq:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_dq = False
            elif ch == "`" or (ch == "$" and i + 1 < n and command_line[i + 1] == "("):
                has_subst = True
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "#" and (i == 0 or command_line[i - 1] in " \t\r\n;|&({"):
            line_end = command_line.find("\n", i)
            if line_end == -1:
                break
            i = line_end
            continue
        if ch == "'":
            in_sq = True
            i += 1
            continue
        if ch == '"':
            in_dq = True
            i += 1
            continue
        hd = _parse_heredoc_marker(command_line, i)
        if hd is not None:
            heredocs.append(hd[:3])
            i = hd[3]
            continue
        if ch == "\n":
            if heredocs:
                i += 1
                for delim, is_quoted_hd, hd_strip in heredocs:
                    while i < n:
                        line_end = command_line.find("\n", i)
                        line = command_line[i:] if line_end == -1 else command_line[i:line_end]
                        if (line.lstrip("\t") if hd_strip else line) == delim:
                            i = n if line_end == -1 else line_end + 1
                            break
                        if not is_quoted_hd:
                            k = 0
                            while k < len(line):
                                if line[k] == "\\" and k + 1 < len(line):
                                    k += 2
                                    continue
                                if line[k] == "`" or (line[k] == "$" and k + 1 < len(line) and line[k + 1] == "("):
                                    has_subst = True
                                    break
                                k += 1
                        i = n if line_end == -1 else line_end + 1
                heredocs.clear()
                _flush(i)
                start = i
                continue
            _flush(i)
            i += 1
            start = i
            continue
        if ch in ";|&" and not heredocs:
            _flush(i)
            i += 2 if (ch in "|&" and i + 1 < n and command_line[i + 1] == ch) else 1
            start = i
            continue
        if ch == "`" or (ch == "$" and i + 1 < n and command_line[i + 1] == "("):
            has_subst = True
        i += 1
    _flush(n)
    return results


def check_external_cli_substitution(
    command_line: str,
    parsed_segments: list[tuple[str, list[str], list[str]]],
    env: Mapping[str, str],
    *,
    policy: GuardPolicy | None = None,
) -> str | None:
    """Block unquoted/double-quoted command substitution in configured external write commands."""
    write_cmds = policy.external_write_commands if policy is not None else frozenset({"gh", "curl"})
    if not write_cmds:
        return None
    if not any(cmd in write_cmds for cmd, _args, _raw in parsed_segments):
        return None
    if _env_flag_enabled(_UNSAFE_SUBST_OPT_OUT_ENVS, env) or has_unquoted_comment_marker(command_line, "allow-unsafe-substitution"):
        return None
    if not any(_is_external_write_segment(cmd, args, write_cmds) for cmd, args, _raw in parsed_segments):
        return None
    shell_env: dict[str, str] = {}
    for chunk, has_subst in _scan_shell_chunks(command_line):
        for seg in split_shell_segments(chunk):
            seg_env, persists = segment_env_assignments(seg)
            if persists:
                shell_env.update(seg_env)
            if not has_subst:
                continue
            if _env_flag_enabled(_UNSAFE_SUBST_OPT_OUT_ENVS, env, shell_env, seg_env):
                continue
            cmd, args = unwrap_segment(seg)
            if cmd and _is_external_write_segment(cmd, args, write_cmds):
                return (
                    "Blocked by python-repl guard: double-quoted or unquoted command substitution (`...` or $(...)) in external "
                    "write command can evaluate and leak local environment secrets. Use '--body-file -' / '--input -' "
                    "with a single-quoted heredoc (<<'EOF') or single quotes instead "
                    "(add # allow-unsafe-substitution only if intentional)."
                )
    return None




def _extract_unquoted_comments(command_line: str) -> str:
    """Collect shell # comments that appear outside single/double quotes and heredoc bodies."""
    parts: list[str] = []
    i = 0
    n = len(command_line)
    in_sq = False
    in_dq = False
    heredocs: list[tuple[str, bool, bool]] = []
    while i < n:
        ch = command_line[i]
        if in_sq:
            if ch == "'":
                in_sq = False
            i += 1
            continue
        if in_dq:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_dq = False
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "'":
            in_sq = True
            i += 1
            continue
        if ch == '"':
            in_dq = True
            i += 1
            continue
        if ch == "#" and (i == 0 or command_line[i - 1] in " \t\r\n;|&({"):
            end = command_line.find("\n", i)
            if end == -1:
                parts.append(command_line[i:])
                break
            parts.append(command_line[i:end])
            i = end
            continue
        hd = _parse_heredoc_marker(command_line, i)
        if hd is not None:
            heredocs.append(hd[:3])
            i = hd[3]
            continue
        if ch == "\n" and heredocs:
            i += 1
            for delim, _, hd_strip in heredocs:
                while i < n:
                    line_end = command_line.find("\n", i)
                    line = command_line[i:] if line_end == -1 else command_line[i:line_end]
                    candidate = line.rstrip("\r")
                    if (candidate.lstrip("\t") if hd_strip else candidate) == delim:
                        i = n if line_end == -1 else line_end + 1
                        break
                    i = n if line_end == -1 else line_end + 1
            heredocs.clear()
            continue
        i += 1
    return "\n".join(parts)


def check_all_command_guards(
    command_line: str,
    *,
    cwd: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    parsed_segments: list[tuple[str, list[str], list[str]]] | None = None,
    _depth: int = 0,
    _outer_bypass: str = "",
) -> str | None:
    """Run all hard safety guards (config-driven CLI redirects, external substitution, destructive actions, unsafe git commits)."""
    if not isinstance(command_line, str) or not command_line.strip():
        return None
    active_env = os.environ if env is None else env
    work_dir = Path(cwd) if cwd is not None else Path.cwd()
    if parsed_segments is None:
        raw_segs = split_shell_segments(command_line)
        parsed_segments = []
        for seg in raw_segs:
            cmd, args = unwrap_segment(seg)
            if cmd or segment_env_assignments(seg)[1]:
                parsed_segments.append((cmd, args, seg))
    if not parsed_segments:
        return None
    policy = load_guard_policy(active_env)
    effective_cmd = f"{command_line}\n{_outer_bypass}" if _outer_bypass else command_line
    err = check_cli_redirects(effective_cmd, parsed_segments, policy=policy, env=active_env)
    if err:
        return err
    err = check_external_cli_substitution(effective_cmd, parsed_segments, active_env, policy=policy)
    if err:
        return err
    err = check_destructive_command(effective_cmd, parsed_segments, cwd=work_dir, policy=policy, env=active_env)
    if err:
        return err
    err = check_unsafe_git_commit(effective_cmd, parsed_segments, cwd=work_dir, policy=policy, env=active_env)
    if err:
        return err
    if _depth >= _MAX_SUBSHELL_DEPTH:
        return None
    home = _home_dir(active_env)
    cur_dir = work_dir
    outer_comments = _extract_unquoted_comments(effective_cmd)
    shell_env: dict[str, str] = {}
    for cmd, args, raw_seg in parsed_segments:
        inline_env, persists = segment_env_assignments(raw_seg)
        if persists:
            shell_env.update(inline_env)
        if not cmd:
            continue
        cur_dir = _advance_cwd(cur_dir, cmd, args, home)
        if cmd not in _SUBSHELL_COMMANDS:
            continue
        inner_scripts = extract_subshell_scripts(cmd, args)
        if not inner_scripts:
            continue
        merged_overrides = {**shell_env, **inline_env}
        sub_env = {**active_env, **merged_overrides} if merged_overrides else active_env
        for inner in inner_scripts:
            sub_err = check_all_command_guards(
                inner,
                cwd=cur_dir,
                env=sub_env,
                _depth=_depth + 1,
                _outer_bypass=outer_comments,
            )
            if sub_err:
                return sub_err
    return None
