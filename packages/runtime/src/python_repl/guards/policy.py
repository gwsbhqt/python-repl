"""Policy loading and path normalization for config-driven command guards."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

_POLICY_CACHE: dict[tuple[Path, str], tuple[tuple[int, int, int], "GuardPolicy"]] = {}


@dataclass(frozen=True)
class PathTarget:
    """Both lexical abspath and symlink-resolved path for reliable matching."""

    lexical: Path
    resolved: Path


@dataclass(frozen=True)
class CliRedirectRule:
    """Config-driven CLI-to-skill redirect rule."""

    commands: tuple[str, ...]
    skill_name: str
    mode: str = "command"
    subcommand_replacements: tuple[tuple[tuple[str, str], str], ...] = ()
    global_value_opts: frozenset[str] = frozenset()
    default_replacement: str = ""
    bypass_comment: str = ""
    bypass_env: str = ""
    bypass_envs: tuple[str, ...] = ()
    message: str = ""


@dataclass(frozen=True)
class GuardPolicy:
    """Resolved runtime guard configuration loaded from guards.json."""

    protected_paths: tuple[PathTarget, ...] = ()
    protected_file_names: frozenset[str] = frozenset()
    protected_file_targets: tuple[PathTarget, ...] = ()
    protected_packages: frozenset[str] = frozenset()
    scoped_commit_repos: tuple[PathTarget, ...] = ()
    cli_to_skill_redirects: tuple[CliRedirectRule, ...] = ()
    external_write_commands: frozenset[str] = frozenset({"gh", "curl"})


def _home_dir(env: Mapping[str, str]) -> Path:
    raw = env.get("HOME")
    return Path(raw) if raw else Path.home()


def _expand_raw_path(raw: str, cwd: Path, home: Path) -> str:
    text = raw.strip()
    if text == "~":
        return str(home)
    if text.startswith("~/"):
        return str(home / text[2:])
    if "$HOME" in text or "${HOME}" in text:
        text = text.replace("${HOME}", str(home)).replace("$HOME", str(home))
    if os.path.isabs(text):
        return text
    return str(cwd / text)


def _to_path_target(raw: str, cwd: Path, home: Path) -> PathTarget | None:
    if not raw or not raw.strip():
        return None
    expanded = _expand_raw_path(raw, cwd, home)
    lexical = Path(os.path.normpath(expanded))
    try:
        resolved = lexical.resolve(strict=False)
    except OSError:
        resolved = lexical
    return PathTarget(lexical=lexical, resolved=resolved)


def _path_matches_target(candidate: PathTarget, prot: PathTarget) -> bool:
    return (
        candidate.lexical == prot.lexical
        or candidate.resolved == prot.resolved
        or candidate.lexical == prot.resolved
        or candidate.resolved == prot.lexical
    )


def _is_equal_or_ancestor(candidate: PathTarget, prot: PathTarget) -> bool:
    if _path_matches_target(candidate, prot):
        return True
    return (
        candidate.lexical in prot.lexical.parents
        or candidate.resolved in prot.resolved.parents
        or candidate.lexical in prot.resolved.parents
        or candidate.resolved in prot.lexical.parents
    )


def _matches_any_path(candidate: PathTarget, targets: tuple[PathTarget, ...]) -> bool:
    return any(_path_matches_target(candidate, t) for t in targets)


def _is_inside_or_equal(candidate: PathTarget, roots: tuple[PathTarget, ...]) -> bool:
    for root in roots:
        if _path_matches_target(candidate, root):
            return True
        if (
            root.lexical in candidate.lexical.parents
            or root.resolved in candidate.resolved.parents
            or root.resolved in candidate.lexical.parents
            or root.lexical in candidate.resolved.parents
        ):
            return True
    return False


def _policy_path(env: Mapping[str, str]) -> Path:
    for var in ("PYTHON_REPL_GUARD_POLICY", "AGY_GUARD_POLICY_PATH"):
        explicit = env.get(var)
        if explicit and explicit.strip():
            return Path(os.path.expanduser(explicit.strip()))
    home = _home_dir(env)
    primary = home / ".config" / "python-repl" / "guards.json"
    if primary.exists():
        return primary
    legacy = home / ".config" / "agy-guard" / "policy.json"
    if legacy.exists():
        return legacy
    return primary


def _parse_redirect_rules(raw_rules: object) -> tuple[CliRedirectRule, ...]:
    if not isinstance(raw_rules, list):
        return ()
    out: list[CliRedirectRule] = []
    for item in raw_rules:
        if not isinstance(item, dict):
            continue
        raw_cmds = item.get("commands")
        if isinstance(raw_cmds, str):
            commands = (raw_cmds.strip(),) if raw_cmds.strip() else ()
        elif isinstance(raw_cmds, list):
            commands = tuple(c.strip() for c in raw_cmds if isinstance(c, str) and c.strip())
        else:
            commands = ()
        skill_name = str(item.get("skill_name") or "").strip()
        if not commands or not skill_name:
            continue
        mode = str(item.get("mode") or "command").strip() or "command"
        sub_pairs: list[tuple[tuple[str, str], str]] = []
        raw_subs = item.get("subcommand_replacements")
        if isinstance(raw_subs, dict):
            for key, repl in raw_subs.items():
                if not isinstance(key, str) or not isinstance(repl, str):
                    continue
                parts = key.strip().split()
                if len(parts) == 2:
                    sub_pairs.append(((parts[0], parts[1]), repl))
        global_opts = frozenset(
            o.strip() for o in item.get("global_value_opts", []) if isinstance(o, str) and o.strip()
        )
        raw_bypass_env = item.get("bypass_env")
        if isinstance(raw_bypass_env, str):
            bypass_envs = (raw_bypass_env.strip(),) if raw_bypass_env.strip() else ()
        elif isinstance(raw_bypass_env, list):
            bypass_envs = tuple(v.strip() for v in raw_bypass_env if isinstance(v, str) and v.strip())
        else:
            bypass_envs = ()
        out.append(
            CliRedirectRule(
                commands=commands,
                skill_name=skill_name,
                mode=mode,
                subcommand_replacements=tuple(sub_pairs),
                global_value_opts=global_opts,
                default_replacement=str(item.get("default_replacement") or ""),
                bypass_comment=str(item.get("bypass_comment") or ""),
                bypass_env=bypass_envs[0] if bypass_envs else "",
                bypass_envs=bypass_envs,
                message=str(item.get("message") or ""),
            )
        )
    return tuple(out)


def _build_policy(data: dict, home: Path) -> GuardPolicy:
    prot_paths = tuple(
        t
        for item in data.get("protected_paths", [])
        if isinstance(item, str) and (t := _to_path_target(item, home, home)) is not None
    )
    file_names: set[str] = set()
    file_targets: list[PathTarget] = []
    for item in data.get("protected_files", []):
        if not isinstance(item, str) or not item.strip():
            continue
        cleaned = item.strip()
        if "/" in cleaned or cleaned.startswith("~") or "$HOME" in cleaned:
            target = _to_path_target(cleaned, home, home)
            if target is not None:
                file_targets.append(target)
        else:
            file_names.add(cleaned)
    prot_pkgs = frozenset(
        item.strip().lower() for item in data.get("protected_packages", []) if isinstance(item, str) and item.strip()
    )
    scoped_repos = tuple(
        t
        for item in data.get("scoped_commit_repos", [])
        if isinstance(item, str) and (t := _to_path_target(item, home, home)) is not None
    )
    redirects = _parse_redirect_rules(data.get("cli_to_skill_redirects"))
    ext_cmds = data.get("external_write_commands")
    external_write_commands = (
        frozenset(c.strip() for c in ext_cmds if isinstance(c, str) and c.strip())
        if isinstance(ext_cmds, list)
        else frozenset({"gh", "curl"})
    )
    return GuardPolicy(
        protected_paths=prot_paths,
        protected_file_names=frozenset(file_names),
        protected_file_targets=tuple(file_targets),
        protected_packages=prot_pkgs,
        scoped_commit_repos=scoped_repos,
        cli_to_skill_redirects=redirects,
        external_write_commands=external_write_commands,
    )


def load_guard_policy(env: Mapping[str, str] | None = None) -> GuardPolicy:
    """Load and mtime-cache guard policy from ~/.config/python-repl/guards.json."""
    active_env = os.environ if env is None else env
    path = _policy_path(active_env)
    home = _home_dir(active_env)
    cache_key = (path, str(home))
    try:
        st = path.stat()
    except OSError:
        _POLICY_CACHE.pop(cache_key, None)
        return GuardPolicy()
    stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
    cached = _POLICY_CACHE.get(cache_key)
    if cached is not None and cached[0] == stamp:
        return cached[1]
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"python-repl guard warning: malformed guard policy at {path}: {exc}", file=sys.stderr)
        return cached[1] if cached is not None else GuardPolicy()
    if not isinstance(raw, dict):
        print(
            f"python-repl guard warning: guard policy at {path} must be a JSON object, got {type(raw).__name__}",
            file=sys.stderr,
        )
        return cached[1] if cached is not None else GuardPolicy()
    policy = _build_policy(raw, home)
    _POLICY_CACHE[cache_key] = (stamp, policy)
    return policy
