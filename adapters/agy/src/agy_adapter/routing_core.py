"""Shared SQLite/workspace session-routing primitives for AGY plugins."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sqlite3
import tempfile
import time
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator


class SessionRoutingError(RuntimeError):
    """A scoped tool could not establish its conversation before execution."""


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def require_conversation_id(value: object, *, label: str) -> str:
    if not isinstance(value, str) or value.strip() in ("", "default"):
        raise SessionRoutingError(f"{label} needs an active conversation ID before it can run this tool.")
    return value


def data_dir_from_env(plugin_name: str, env_names: tuple[str, ...]) -> Path:
    """Resolve the persistent plugin data directory from environment variables."""
    for env_name in env_names:
        raw = os.environ.get(env_name, "").strip()
        if raw:
            return Path(raw).expanduser()
    return Path.home() / ".gemini" / "antigravity" / "plugin_data" / plugin_name


def resolve_workspace(payload: dict[str, Any]) -> str | None:
    """Extract the conversation's default workspace directory from a hook payload."""
    paths = payload.get("workspacePaths")
    if isinstance(paths, list) and paths and isinstance(paths[0], str) and paths[0]:
        return paths[0]
    cwd = payload.get("cwd")
    if isinstance(cwd, str) and cwd:
        return cwd
    return None


def extract_scoped_call(
    payload: dict[str, Any],
    *,
    server_names: tuple[str, ...],
    scoped_tools: tuple[str, ...],
    label: str,
) -> tuple[str, dict[str, Any], bool, str] | None:
    call = payload.get("toolCall")
    if not isinstance(call, dict):
        return None
    name = call.get("name")
    args = call.get("args", {})
    deferred = name == "call_mcp_tool"
    if deferred and isinstance(args, dict):
        server, tool = args.get("ServerName"), args.get("ToolName")
        args = args.get("Arguments", {})
    else:
        targets = {f"mcp_{s}_{tool}": (s, tool) for s in server_names for tool in scoped_tools}
        server, tool = targets.get(name, (None, None)) if isinstance(name, str) else (None, None)
    if server not in server_names or tool not in scoped_tools:
        return None
    if not isinstance(args, dict):
        raise SessionRoutingError(f"{label} needs an object containing the tool arguments.")
    step = payload.get("stepIdx")
    call_id = call.get("id")
    if not isinstance(call_id, str) or not call_id:
        call_id = f"step:{step}" if type(step) is int and step >= 0 else ""
    return tool, args, deferred, call_id


def routing_root(data_dir: Path) -> Path:
    return data_dir / "session-routing"


def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, separators=(",", ":"), ensure_ascii=False)
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    finally:
        Path(tmp_name).unlink(missing_ok=True)


def record_workspace(data_dir: Path, conv_id: str, work_dir: str | None) -> None:
    """Persist the conversation's workspace directory for server-side lookup."""
    if not conv_id or not work_dir:
        return
    path = routing_root(data_dir) / "workspaces" / f"{sha256_hex(conv_id)}.json"
    try:
        if path.is_file():
            existing = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(existing, dict) and (existing.get("conversation_id"), existing.get("cwd")) == (conv_id, work_dir):
                return
    except (OSError, ValueError):
        pass
    atomic_write_json(
        path,
        {"conversation_id": conv_id, "cwd": work_dir, "updated_at": time.time()},
    )


def lookup_workspace(data_dir: Path, conv_id: str, *, label: str) -> str | None:
    """Return the saved workspace directory for a conversation, if recorded."""
    if not conv_id:
        return None
    path = routing_root(data_dir) / "workspaces" / f"{sha256_hex(conv_id)}.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except ValueError as exc:
        raise SessionRoutingError(f"{label} could not read this conversation's workspace.") from exc
    if not isinstance(data, dict) or data.get("conversation_id") != conv_id or not isinstance(data.get("cwd"), str):
        raise SessionRoutingError(f"{label} found an invalid workspace for this conversation.")
    return data["cwd"] or None


@contextmanager
def open_routes_db(
    data_dir: Path,
    *,
    label: str,
    include_kernel_col: bool = False,
) -> Iterator[sqlite3.Connection]:
    root = routing_root(data_dir)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    kernel_col = "kernel TEXT NOT NULL, " if include_kernel_col else ""
    try:
        with closing(sqlite3.connect(root / "conversation.sqlite3", timeout=4)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA busy_timeout = 4000")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version < 2:
                if version < 1:
                    try:
                        db.execute("PRAGMA journal_mode=WAL")
                    except sqlite3.OperationalError:
                        pass
                db.execute("PRAGMA synchronous=NORMAL")
                db.execute("BEGIN IMMEDIATE")
                version = db.execute("PRAGMA user_version").fetchone()[0]
                if version < 1:
                    db.execute(
                        f"""CREATE TABLE IF NOT EXISTS calls (
                        token TEXT PRIMARY KEY, signature TEXT NOT NULL, conversation TEXT NOT NULL,
                        call_id TEXT NOT NULL, {kernel_col}requested_cwd TEXT, work_dir TEXT,
                        plain INTEGER NOT NULL, ambiguous_id INTEGER NOT NULL,
                        claimed INTEGER NOT NULL DEFAULT 0, worker_pid INTEGER)"""
                    )
                    db.execute("CREATE INDEX IF NOT EXISTS call_signature ON calls(signature)")
                    db.execute("CREATE UNIQUE INDEX IF NOT EXISTS plain_call ON calls(signature) WHERE plain = 1")
                    db.execute("CREATE INDEX IF NOT EXISTS conversation_calls ON calls(conversation, call_id)")
                    db.execute("CREATE TABLE IF NOT EXISTS retired (signature TEXT PRIMARY KEY)")
                    db.execute("PRAGMA user_version = 2")
                elif version < 2:
                    cols = {row[1] for row in db.execute("PRAGMA table_info(calls)").fetchall()}
                    if include_kernel_col and "kernel" not in cols:
                        db.execute("ALTER TABLE calls ADD COLUMN kernel TEXT NOT NULL DEFAULT ''")
                    if "worker_pid" not in cols:
                        db.execute("ALTER TABLE calls ADD COLUMN worker_pid INTEGER")
                    db.execute("PRAGMA user_version = 2")
            else:
                db.execute("PRAGMA synchronous=NORMAL")
                db.execute("BEGIN IMMEDIATE")
                if include_kernel_col:
                    cols = {row[1] for row in db.execute("PRAGMA table_info(calls)").fetchall()}
                    if "kernel" not in cols:
                        db.execute("ALTER TABLE calls ADD COLUMN kernel TEXT NOT NULL DEFAULT ''")
            yield db
    except sqlite3.Error as exc:
        raise SessionRoutingError(f"{label} could not access its conversation routes. Retry this call.") from exc


def retire_signature(db: sqlite3.Connection, signature: str) -> None:
    # A late untagged delivery cannot be distinguished from a future untagged call.
    db.execute("INSERT OR IGNORE INTO retired VALUES (?)", (signature,))


def route_token(value: object, *, route_prefix: str, label: str) -> str | None:
    if not isinstance(value, str) or not value.startswith(route_prefix):
        return None
    token = value[len(route_prefix):]
    if not re.fullmatch("[0-9a-f]{32}", token):
        raise SessionRoutingError(f"Invalid {label} call reference. Retry the original tool call.")
    return token


def insert_call_route(
    data_dir: Path,
    *,
    label: str,
    signature: str,
    conversation: str,
    call_id: str,
    requested_cwd: str | None,
    work_dir: str | None,
    allow_plain: bool,
    route_prefix: str,
    carrier_key: str,
    kernel: str | None = None,
) -> dict[str, str]:
    token = secrets.token_hex(16)
    include_kernel = kernel is not None
    with open_routes_db(data_dir, label=label, include_kernel_col=include_kernel) as db:
        identity = (signature, conversation, call_id)
        repeated = (
            db.execute(
                "UPDATE calls SET ambiguous_id = 1 WHERE signature = ? AND conversation = ? AND call_id = ?",
                identity,
            ).rowcount
            > 0
        )
        if repeated and db.execute(
            "DELETE FROM calls WHERE signature = ? AND conversation = ? AND call_id = ? AND plain = 1",
            identity,
        ).rowcount:
            # The old untagged delivery may still arrive after this retry or its completion.
            retire_signature(db, signature)
        busy = db.execute(
            "SELECT 1 FROM calls WHERE signature = ? UNION ALL SELECT 1 FROM retired WHERE signature = ? LIMIT 1",
            (signature, signature),
        ).fetchone()
        plain = bool(call_id and allow_plain and not busy)
        if include_kernel:
            db.execute(
                """INSERT INTO calls
                   (token, signature, conversation, call_id, kernel, requested_cwd, work_dir, plain, ambiguous_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (token, signature, conversation, call_id, kernel, requested_cwd, work_dir, plain, repeated or not call_id),
            )
        else:
            db.execute(
                """INSERT INTO calls
                   (token, signature, conversation, call_id, requested_cwd, work_dir, plain, ambiguous_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (token, signature, conversation, call_id, requested_cwd, work_dir, plain, repeated or not call_id),
            )
    return {} if plain else {carrier_key: route_prefix + token}


def finish_call_route(
    data_dir: Path,
    *,
    label: str,
    token: str | None,
    conversation: str,
    call_id: str,
    signature_fn: Callable[[], str],
    matches_fn: Callable[[sqlite3.Row | None], bool],
    include_kernel_col: bool = False,
) -> None:
    with open_routes_db(data_dir, label=label, include_kernel_col=include_kernel_col) as db:
        if token is not None:
            row = db.execute(
                "SELECT * FROM calls WHERE token = ? AND conversation = ? AND call_id = ? AND plain = 0",
                (token, conversation, call_id),
            ).fetchone()
            if matches_fn(row):
                db.execute("DELETE FROM calls WHERE token = ?", (token,))
            return
        signature = signature_fn()
        matching = (signature, conversation, call_id)
        rows = db.execute(
            "SELECT * FROM calls WHERE signature = ? AND conversation = ? AND call_id = ?",
            matching,
        ).fetchall()
        for row in rows:
            # Some hosts return the original arguments. An ambiguous completion can only retire a spent ticket.
            if row["ambiguous_id"] and not row["claimed"]:
                continue
            if row["plain"] and not row["claimed"]:
                retire_signature(db, signature)
            db.execute("DELETE FROM calls WHERE token = ?", (row["token"],))


def discard_conversation_calls(
    data_dir: Path,
    conversation: str,
    *,
    label: str,
    include_kernel_col: bool = False,
) -> None:
    if not (routing_root(data_dir) / "conversation.sqlite3").is_file():
        return
    with open_routes_db(data_dir, label=label, include_kernel_col=include_kernel_col) as db:
        db.execute(
            """INSERT OR IGNORE INTO retired SELECT signature FROM calls
               WHERE conversation = ? AND plain = 1""",
            (conversation,),
        )
        db.execute("DELETE FROM calls WHERE conversation = ?", (conversation,))


def require_standalone_directory(
    data_dir: Path,
    *,
    env_names: tuple[str, ...],
    managed_names: tuple[str, ...],
    label: str,
    reload_message: str,
    check_routing_guidance: bool = False,
) -> None:
    configured = next(
        (raw for name in env_names if (raw := os.environ.get(name, "").strip())),
        "",
    )
    if not configured or not Path(configured).expanduser().is_absolute():
        raise SessionRoutingError(f"Standalone {label} requires its own absolute data directory.")
    resolved = data_dir.resolve()
    if Path(configured).expanduser().resolve() != resolved:
        raise SessionRoutingError(f"The {label} manager and launcher must use the same data directory.")
    managed = any(
        resolved.is_relative_to((Path.home() / ".gemini" / app / "plugin_data" / name).resolve())
        for app in ("antigravity", "antigravity-cli", "antigravity-ide")
        for name in managed_names
    )
    root = routing_root(data_dir)
    if (
        managed
        or os.environ.get("PLUGIN_ROOT")
        or os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
        or (check_routing_guidance and (data_dir / "routing-guidance").exists())
        or (root.exists() and any(p.name != "locks" for p in root.iterdir()))
    ):
        raise SessionRoutingError(f"Standalone clients need a separate {label} data directory. {reload_message}")


def mark_conversation_service(data_dir: Path) -> None:
    root = routing_root(data_dir)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        (root / "conversation.sqlite3").touch(mode=0o600, exist_ok=False)
    except FileExistsError:
        pass


def claim_call_route(
    data_dir: Path,
    *,
    label: str,
    reload_message: str,
    token: str | None,
    signature_fn: Callable[[], str],
    matches_fn: Callable[[sqlite3.Row | None], bool],
    include_kernel_col: bool = False,
) -> sqlite3.Row:
    with open_routes_db(data_dir, label=label, include_kernel_col=include_kernel_col) as db:
        if token is None:
            sig = signature_fn()
            row = db.execute(
                "SELECT * FROM calls WHERE signature = ? AND plain = 1 AND claimed = 0",
                (sig,),
            ).fetchone()
            if row is None:
                candidate = db.execute(
                    "SELECT * FROM calls WHERE signature = ? AND plain = 1 AND claimed = 1 AND worker_pid IS NOT NULL",
                    (sig,),
                ).fetchone()
                if candidate is not None and not _is_pid_alive(int(candidate["worker_pid"])):
                    row = candidate
        else:
            row = db.execute(
                "SELECT * FROM calls WHERE token = ? AND plain = 0 AND claimed = 0",
                (token,),
            ).fetchone()
            if row is None:
                candidate = db.execute(
                    "SELECT * FROM calls WHERE token = ? AND plain = 0 AND claimed = 1 AND worker_pid IS NOT NULL",
                    (token,),
                ).fetchone()
                if candidate is not None and not _is_pid_alive(int(candidate["worker_pid"])):
                    row = candidate
        if not matches_fn(row):
            raise SessionRoutingError(
                f"No matching {label} conversation route. Retry from this conversation. {reload_message}"
            )
        db.execute(
            "UPDATE calls SET claimed = 1, worker_pid = ? WHERE token = ?",
            (os.getpid(), row["token"]),
        )
        return row
