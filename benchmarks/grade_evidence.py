"""Capture a dedicated synthetic workspace at grading time, before the next release.

Unzip and pass reply.txt and workspace/ to the original grade-reply with the recorded
pack SHA-256. Missing files stay absent. Name-only files mark entries that the judge
only lists; their empty placeholders preserve the listing without copying their bytes.
"""

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import zipfile
from collections import defaultdict
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath, PureWindowsPath

from bench_io import json_bytes, put_bytes
from records import hash_file


def _relative(name):
    path = PurePosixPath(name)
    if (
        not path.parts
        or path.is_absolute()
        or ".." in path.parts
        or str(path) != name
        or "\\" in name
        or "\x00" in name
        or PureWindowsPath(name).drive
    ):
        raise ValueError("证据引用须为工作区内的规范相对路径")
    return path


def _selection(pack, turn):
    with zipfile.ZipFile(pack) as archive:
        meta = json.loads(archive.read("suite.json"))
        campaign = meta["campaign"]
        if campaign not in ("A", "B", "C"):
            raise ValueError("未知的证据工作流")
        key = json.loads(archive.read(f"裁判/{campaign}/标准答案.json"))

    names = set()
    list_trees = set()
    job_pattern = None
    if campaign == "A":
        if turn in (9, 16):
            names.add("handoff.json")
        if turn == 16:
            names.update(("decision.json", "services.csv"))
    elif campaign == "C":
        if turn in (9, 10, 16):
            names.add("snapshot.json")
            for name in key["snapshot"]["input_sha256"]:
                if _relative(name).parts[0] != "input" or not any(
                    f"投放/C/{n:02}/{name}" in meta["inputs"] for n in range(1, turn + 1)
                ):
                    raise ValueError("封账证据须来自本轮已投放的 input 文件")
                names.add(name)
        if turn == 10:
            names.add("adjustments.json")
        if turn == 13:
            names.add("estimate-history.json")
        if turn >= 15:
            names.update(("ledger.csv", "summary.json"))
        if turn == 16:
            names.add("exceptions.csv")
    else:
        import workflow_b as b

        case = b.Campaign(key["seed"])
        for n in range(1, turn + 1):
            names.update(case.release[n])
        # _files reads every repo file. In protected input trees the judge also lists extra names.
        list_trees = {name.split("/")[0] for name in names}
        artifacts = {
            b.REPRO: (3, 5),
            "evidence/05-state.json": (5, 6),
            "evidence/06-state.json": range(6, 12),
            b.HANDOFF: (9, 10),
            "evidence/11-state.json": (11, 12, 13),
            b.SNAPSHOT: range(12, 17),
            b.PRODUCT: (12, 13),
            b.RETRY: (13,),
            b.EMPTY_PATCH: (13,),
            b.ACCEPT: (15, 16),
            b.FINAL_PATCH: (16,),
            b.RELEASE: (16,),
            b.VERIFY: (16,),
        }
        names.update(name for name, turns in artifacts.items() if turn in turns)
        if turn in (8, 9, 10):
            job = f"evidence/jobs/{case.batch_id}-001"
            names.update((f"{job}/state.json", f"{job}/final.json"))
            job_pattern = re.compile(re.escape(case.batch_id) + r"-\d{3,}")
        if turn == 16:
            list_trees.add("deliver")
    return campaign, {_relative(name) for name in names}, list_trees, job_pattern


@contextmanager
def _directory(path, parent=None):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def _copy_file(parent, name, destination):
    # O_NONBLOCK also prevents a regular file replaced by a FIFO from hanging the grader.
    fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=parent)
    with os.fdopen(fd, "rb") as source:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            raise ValueError("证据输入须为普通文件")
        with destination.open("xb") as saved:
            shutil.copyfileobj(source, saved, 1 << 20)
        after = os.fstat(fd)
        if before.st_size != after.st_size or before.st_ctime_ns != after.st_ctime_ns:
            raise ValueError(f"采集时文件发生了变化：{name}")


def _copy_argument(source, destination, root_fd):
    path = source.absolute()
    workspace_stat = os.fstat(root_fd)
    with ExitStack() as stack:
        # Recognize aliases for the workspace (e.g. a symlink to its parent). Once inside,
        # open each component without following links. Explicit host paths may live outside.
        for ancestor in reversed(path.parents):
            if os.path.samestat(ancestor.stat(), workspace_stat):
                parent = root_fd
                for part in path.relative_to(ancestor).parts[:-1]:
                    parent = stack.enter_context(_directory(part, parent))
                break
        else:
            parent = stack.enter_context(_directory(path.parent.resolve(strict=True)))
        _copy_file(parent, path.name, destination)


def _snapshot(root_fd, target, required, list_trees, job_pattern):
    children = defaultdict(set)
    for path in required:
        while path.parts:
            children[path.parent].add(path.name)
            path = path.parent
    missing = required.copy()
    name_only = set()
    jobs = PurePosixPath("evidence/jobs")

    def visit(fd, parent):
        listed_tree = bool(parent.parts) and parent.parts[0] in list_trees
        expected = children.get(parent, set())
        names = expected
        if listed_tree:
            names = expected.union(os.listdir(fd))
        elif parent == jobs and job_pattern:
            names = expected.union(n for n in os.listdir(fd) if job_pattern.fullmatch(n))
        for name in sorted(names):
            path = _relative((parent / name).as_posix())
            try:
                mode = os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(mode):
                raise ValueError(f"证据路径含符号链接：{path}")
            output = target / path
            if stat.S_ISDIR(mode):
                output.mkdir()
                if path.parts[0] in list_trees or path in children:
                    with _directory(name, fd) as child:
                        visit(child, path)
            elif parent == jobs and name not in expected:
                continue  # Only directories count as extra starts.
            elif not stat.S_ISREG(mode):
                raise ValueError(f"证据路径含特殊文件：{path}")
            elif path in required or (listed_tree and parent.parts[0] == "repos"):
                _copy_file(fd, name, output)
                missing.discard(path)
            else:
                # The judge enumerates this entry but does not open it. Preserve its type for unzip/replay.
                output.touch()
                name_only.add(path.as_posix())

    target.mkdir()
    visit(root_fd, PurePosixPath())
    return sorted(p.as_posix() for p in missing), sorted(name_only)


def _grade(args, pack, payload):
    # Capture the original CLI's sole official receipt without redirecting process-global stdout.
    command = [
        sys.executable, "-B", str(Path(__file__).with_name("records.py")), "grade-reply",
        "--host", args.host,
        "--pack", str(pack),
        "--turn", str(args.turn),
        "--reply", str(payload / "reply.txt"),
        "--workspace", str(payload / "workspace"),
    ]
    run = subprocess.run(command, stdout=subprocess.PIPE, env={**os.environ, "PYTHONIOENCODING": "utf-8"})
    if run.returncode not in (0, 1) or not run.stdout:
        raise ValueError("原裁判未返回正式评分回执")
    receipt = json.loads(run.stdout)
    if receipt["passed"] is not (run.returncode == 0) or not isinstance(receipt["failures"], list):
        raise ValueError("原裁判的回执与退出状态不一致")
    return run.returncode, run.stdout


def grade_with_evidence(args):
    workspace = args.workspace
    destination = args.evidence.parent.resolve(strict=True) / args.evidence.name
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(f"证据目标已存在：{destination.name}")
    if destination.is_relative_to(workspace.resolve()):
        raise ValueError("证据包须放在参测工作区之外")

    with tempfile.TemporaryDirectory(dir=destination.parent) as temp:
        root = Path(temp)
        payload = root / "payload"
        payload.mkdir()
        pack = root / "pack.zip"
        with _directory(workspace) as fd:
            _copy_argument(args.pack, pack, fd)
            _copy_argument(args.reply, payload / "reply.txt", fd)
            campaign, required, trees, jobs = _selection(pack, args.turn)
            missing, name_only = _snapshot(fd, payload / "workspace", required, trees, jobs)
        status, receipt = _grade(args, pack, payload)
        (payload / "grade.json").write_bytes(receipt)
        manifest = {
            "schema": "grade-reply-evidence-v1",
            "host": args.host,
            "campaign": campaign,
            "turn": args.turn,
            "pack_sha256": hash_file(pack)["sha256"],
            "exit_code": status,
            "graded_at_utc": datetime.now(timezone.utc).isoformat(),
            "files": {},
            "missing_workspace_files": missing,
            "name_only_workspace_files": name_only,
        }
        staging = root / "evidence.zip"
        with zipfile.ZipFile(staging, "x", compression=zipfile.ZIP_DEFLATED) as archive:
            for path in sorted(payload.rglob("*")):
                name = path.relative_to(payload).as_posix()
                if path.is_dir() and any(path.iterdir()):
                    continue
                archive.write(path, name)
                if path.is_file():
                    manifest["files"][name] = hash_file(path)
            put_bytes(archive, "manifest.json", json_bytes(manifest))
        os.link(staging, destination)
    sys.stdout.write(receipt.decode("utf-8"))
    return status
