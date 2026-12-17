"""CLI entrypoint for python-repl (`mcp`, `proxy`, `doctor`, `install`)."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from python_repl.guards.policy import _policy_path, load_guard_policy
from python_repl.manager_models import _default_data_dir, _default_vendor_dir
from python_repl.protocol.health import check_server_health


def _repo_root() -> Path | None:
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "adapters").is_dir() and (parent / "packages").is_dir():
            return parent
    return None


def _cmd_mcp() -> int:
    from python_repl.protocol.mcp_server import main as mcp_main

    mcp_main()
    return 0


def _cmd_proxy(extra: list[str]) -> int:
    from python_repl.protocol.proxy import main as proxy_main

    sys.argv = ["python-repl-proxy", *extra]
    proxy_main()
    return 0


def _discover_uv() -> str | None:
    found = shutil.which("uv")
    if found:
        return found
    for candidate in (
        Path.home() / ".local" / "bin" / "uv",
        Path("/opt/homebrew/bin/uv"),
        Path("/usr/local/bin/uv"),
    ):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def _cmd_doctor() -> int:
    data_dir = _default_data_dir()
    info: dict[str, object] = {
        "python": sys.version.split()[0],
        "uv": _discover_uv(),
        "data_dir": str(data_dir),
        "guard_policy_path": str(_policy_path(os.environ)),
        "guard_policy_exists": _policy_path(os.environ).is_file(),
    }
    try:
        info["vendor_dir"] = str(_default_vendor_dir())
    except FileNotFoundError as exc:
        info["vendor_error"] = str(exc)
    policy = load_guard_policy()
    info["guard_rules"] = {
        "protected_paths": len(policy.protected_paths),
        "cli_to_skill_redirects": len(policy.cli_to_skill_redirects),
        "scoped_commit_repos": len(policy.scoped_commit_repos),
    }
    info["server_health"] = check_server_health(data_dir)
    agy_data_dir = Path.home() / ".gemini" / "antigravity" / "plugin_data" / "repl"
    if agy_data_dir.is_dir() and agy_data_dir.resolve() != data_dir.resolve():
        info["agy_data_dir"] = str(agy_data_dir)
        info["agy_server_health"] = check_server_health(agy_data_dir)
    print(json.dumps(info, indent=2))
    return 0 if "vendor_error" not in info else 1


def _cmd_install(target: str, dest: str | None) -> int:
    repo = _repo_root()
    if repo is None:
        print("python-repl install requires a source checkout containing adapters/.", file=sys.stderr)
        return 1
    adapter_dir = repo / "adapters" / target
    if not adapter_dir.is_dir():
        print(f"Adapter not found: {adapter_dir}", file=sys.stderr)
        return 1
    if target == "pi":
        target_dir = Path(dest).expanduser() if dest else (Path.home() / ".pi" / "agent" / "extensions" / "python-repl")
        if target_dir.exists() or target_dir.is_symlink():
            print(f"Target already exists: {target_dir}", file=sys.stderr)
            return 1
        target_dir.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(adapter_dir, target_dir, ignore=shutil.ignore_patterns("node_modules"))
        if shutil.which("npm"):
            subprocess.run(["npm", "install", "--omit=dev"], cwd=target_dir, check=True)
        print(f"Installed Pi extension to {target_dir}")
        return 0
    if target == "agy":
        if dest:
            subprocess.run(["sh", str(adapter_dir / "scripts" / "bundle.sh"), dest], check=True)
            print(f"Bundled AGY plugin to {dest}")
        else:
            print(f"Link or install AGY plugin from: {adapter_dir}")
        return 0
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python-repl", description="Persistent Python REPL workbench and MCP server.")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("mcp", help="Run standalone stdio MCP server.")
    proxy_p = sub.add_parser("proxy", help="Run hot-reloading stdio MCP proxy.")
    sub.add_parser("doctor", help="Inspect kernel, vendor, guard policy, and server health.")
    inst_p = sub.add_parser("install", help="Install or locate a host adapter.")
    inst_p.add_argument("target", choices=["agy", "pi"])
    inst_p.add_argument("--dest", default=None, help="Optional destination directory.")

    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv and raw_argv[0] == "proxy":
        worker_args = raw_argv[1:]
        if worker_args and worker_args[0] == "--":
            worker_args = worker_args[1:]
        if worker_args in (["-h"], ["--help"]):
            proxy_p.parse_args(worker_args)
            return 0
        return _cmd_proxy(worker_args)

    args = parser.parse_args(raw_argv)
    if args.command == "mcp":
        return _cmd_mcp()
    if args.command == "doctor":
        return _cmd_doctor()
    if args.command == "install":
        return _cmd_install(args.target, args.dest)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
