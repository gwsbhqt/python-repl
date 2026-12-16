"""Archive reviewed session files and verify the public benchmark ledger offline."""

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path, PurePosixPath

from bench_io import json_bytes, load_json, put_bytes

INVENTORY = "_benchmark_inventory.json"
HOSTS = {"dsh", "agy"}
MODES = {"standard", "repl"}
CONDITIONS = (
    "reasoning",
    "reasoning_effort",
    "reasoning_settings",
    "thinking_level",
    "host_version",
    "host_conditions",
    "conditions",
    "inference_settings",
    "sampling_settings",
)


def hash_stream(stream):
    total = 0
    checksum = hashlib.sha256()
    for chunk in iter(lambda: stream.read(1 << 20), b""):
        checksum.update(chunk)
        total += len(chunk)
    return {"bytes": total, "sha256": checksum.hexdigest()}


def hash_file(path):
    with path.open("rb") as stream:
        return hash_stream(stream)


def create_archive(source, destination):
    source = source.resolve(strict=True)
    if not source.is_dir() or destination.resolve().is_relative_to(source):
        raise ValueError("会话源必须是独立目录，输出放在其外")
    members = sorted(source.rglob("*"))
    if any(p.is_symlink() for p in members):
        raise ValueError("请使用本次专用会话的普通文件；目录中含符号链接")
    files = [p for p in members if p.is_file()]
    if not files or (source / INVENTORY).exists():
        raise ValueError("会话为空或使用了保留的清单文件名")
    with tempfile.TemporaryDirectory(dir=destination.parent) as temp:
        staging = Path(temp) / "session.zip"
        inventory = {}
        with zipfile.ZipFile(staging, "w") as archive:
            for file in files:
                name = file.relative_to(source).as_posix()
                info = zipfile.ZipInfo(name, (2020, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_DEFLATED
                with (
                    file.open("rb") as src,
                    archive.open(info, "w", force_zip64=True) as out,
                ):
                    shutil.copyfileobj(src, out, 1 << 20)
                with archive.open(name) as saved:
                    inventory[name] = hash_stream(saved)
                if inventory[name] != hash_file(file):
                    raise ValueError(f"采集还在写入 {name}")
            put_bytes(archive, INVENTORY, json_bytes(inventory))
        os.link(staging, destination)
    return {"sha256": hash_file(destination)["sha256"], "members": len(files)}


def verify_archive(path, expected):
    if hash_file(path)["sha256"] != expected["sha256"]:
        raise ValueError(f"归档指纹不符 {path.name}")
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        inventory = json.loads(archive.read(INVENTORY))
        if (
            not inventory
            or len(names) != len(set(names))
            or set(names) != set(inventory) | {INVENTORY}
        ):
            raise ValueError(f"归档清单与成员不符 {path.name}")
        for name, record in inventory.items():
            relative = PurePosixPath(name)
            if relative.is_absolute() or ".." in relative.parts:
                raise ValueError("归档含非法相对路径")
            with archive.open(name) as stream:
                if hash_stream(stream) != record:
                    raise ValueError(f"成员内容与清单不符 {name}")
        if expected["members"] != len(inventory):
            raise ValueError(f"成员数量不符 {path.name}")
    return len(inventory)


def local_path(folder, name):
    path = (folder / name).resolve(strict=True)
    if not path.is_relative_to(folder.resolve()):
        raise ValueError("记录引用了批次目录外的文件")
    return path


def answer_object(text, host):
    text = text.strip()
    fence = (
        r"```(?:json)?\s*\n(.*?)\n```"
        if host == "dsh"
        else r"```(?:json)?[ \t]*\r?\n(.*?)\r?\n```"
    )
    wrapped = re.fullmatch(fence, text, flags=re.S | re.I)
    if wrapped:
        text = wrapped[1].strip()

    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("答卷含重复字段")
            result[key] = value
        return result

    def bad_constant(value):
        raise ValueError("答卷含非标准 JSON 数字")

    try:
        value = (
            json.loads(text)
            if host == "dsh"
            else json.loads(text, object_pairs_hook=unique, parse_constant=bad_constant)
        )
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def grade_reply(args):
    if getattr(args, "evidence", None) is not None:
        from grade_evidence import grade_with_evidence

        return grade_with_evidence(args)

    from suite import grade

    text = args.reply.read_text(encoding="utf-8")
    value = answer_object(text, args.host)
    with tempfile.TemporaryDirectory() as folder, zipfile.ZipFile(args.pack) as pack:
        submission = Path(folder) / "reply.json"
        if value is not None:
            submission.write_text(
                json.dumps(value, ensure_ascii=False), encoding="utf-8"
            )
        elif args.host == "dsh":
            # The native controller kept a rejected response verbatim, except for null.
            submission.write_text(
                text if text.strip() != "null" else "", encoding="utf-8"
            )
        inputs = argparse.Namespace(
            turn=args.turn, workspace=args.workspace, reply=submission
        )
        return grade(inputs, pack, json.loads(pack.read("suite.json")))


def verify_round(manifest):
    round_data = load_json(manifest)
    native_evidence = round_data.get("native_action_equivalence")
    native_turns = {}
    if native_evidence:
        path = local_path(manifest.parent, native_evidence["path"])
        if hash_file(path)["sha256"] != native_evidence["sha256"]:
            raise ValueError("原始参数等价编号文件指纹不符")
        for run in load_json(path)["runs"]:
            for turn in run["turns"]:
                ordinals = turn["ordinals"]
                known = [n for n in ordinals if n is not None]
                names = list(dict.fromkeys(known))
                count = len(known) - len(names) if len(known) == len(ordinals) else None
                key = run["id"], turn["turn"]
                if (
                    key in native_turns
                    or type(turn["turn"]) is not int
                    or turn["turn"] < 1
                    or any(type(n) is not int for n in known)
                    or names != list(range(1, len(names) + 1))
                    or len(ordinals) != turn["tool_actions"]
                    or len(known) != turn["complete_argument_calls"]
                    or count != turn["exact_repeat_tool_calls"]
                ):
                    raise ValueError(f"原始参数等价编号不符 {key}")
                native_turns[key] = len(ordinals), count
    for campaign, packet in round_data["packs"].items():
        if "path" not in packet:
            continue
        path = local_path(manifest.parent, packet["path"])
        if hash_file(path)["sha256"] != packet["sha256"]:
            raise ValueError(f"题包指纹不符 {campaign}")
        with zipfile.ZipFile(path) as archive:
            sealed = json.loads(archive.read("suite.json"))
            if (
                sealed["campaign"] != campaign
                or sealed["seed"] != round_data["seed"]
                or sealed["judge_sources"] != packet["judge_sources"]
                or len(sealed["turns"]) != packet["turns"]
                or len(sealed["inputs"]) != packet["input_files"]
            ):
                raise ValueError(f"题包元数据不符 {campaign}")
            for name, sha256 in sealed["inputs"].items():
                with archive.open(name) as stream:
                    if hash_stream(stream)["sha256"] != sha256:
                        raise ValueError(f"投放成员指纹不符 {name}")
    turn_limits = {}

    def register_run(record, limit):
        run_id = record.get("id")
        if run_id is not None:
            if run_id in turn_limits:
                raise ValueError(f"重复的运行编号 {run_id}")
            turn_limits[run_id] = limit

    seen = set()
    archived = 0
    turn_count = 0
    for run in round_data["runs"]:
        identity = (run["host"], run["mode"], run["campaign"])
        if (
            identity in seen
            or identity[0] not in HOSTS
            or identity[1] not in MODES
            or identity[2] not in round_data["packs"]
        ):
            raise ValueError(f"重复或未知的运行 {identity}")
        seen.add(identity)
        turns = run["turns"]
        expected = list(range(1, len(turns) + 1))
        if len(turns) > 16 or [t["turn"] for t in turns] != expected:
            raise ValueError(f"逐轮记录不连续 {identity}")
        if any(
            t.get("passed") is not None and type(t["passed"]) is not bool for t in turns
        ):
            raise ValueError(f"评分不是布尔值或缺失 {identity}")
        if run["status"] == "completed" and (
            len(turns) != 16 or any(t.get("passed") is None for t in turns)
        ):
            raise ValueError(f"完成的运行缺少判分 {identity}")
        for turn in turns:
            key = run.get("id"), turn["turn"]
            if (key in native_turns or "native_exact_repeat_tool_calls" in turn) and (
                key not in native_turns
                or "native_exact_repeat_tool_calls" not in turn
                or native_turns[key]
                != (turn["tool_actions"], turn["native_exact_repeat_tool_calls"])
            ):
                raise ValueError(f"记录与原始参数等价编号不符 {key}")
        evidence = run.get("archive")
        if turns and not evidence:
            raise ValueError(f"实际回合缺少原始会话档案 {identity}")
        if evidence:
            archive_path = local_path(manifest.parent, evidence["path"])
            archived += verify_archive(archive_path, evidence)
            with zipfile.ZipFile(archive_path) as archive:
                for turn in turns:
                    member = turn.get("grade_member")
                    if member is None:
                        continue
                    raw_grade = archive.read(member)
                    grade = json.loads(raw_grade)
                    if (
                        grade["passed"] != turn.get("judge_passed", turn["passed"])
                        or grade["failures"]
                        != turn.get("judge_failures", turn["failures"])
                        or (turn["passed"] is True and not grade["passed"])
                        or hashlib.sha256(raw_grade).hexdigest()
                        != turn["public_grade_sha256"]
                    ):
                        raise ValueError(
                            f"成绩与原始判分回执不符 {identity} 第{turn['turn']}轮"
                        )
                    if "reply_member" in turn and "format_passed" in turn:
                        text = archive.read(turn["reply_member"]).decode("utf-8")
                        if (answer_object(text, run["host"]) is not None) != turn[
                            "format_passed"
                        ]:
                            raise ValueError(
                                f"格式与最终答复原文不符 {identity} 第{turn['turn']}轮"
                            )
        register_run(run, len(turns))
        turn_count += len(turns)
    for attempt in round_data.get("attempts", []):
        evidence = attempt.get("archive")
        if attempt.get("reached_model") and not evidence:
            raise ValueError(f"实际调用模型的预检或无效尝试缺少档案 {attempt['id']}")
        if evidence:
            archived += verify_archive(
                local_path(manifest.parent, evidence["path"]), evidence
            )
        register_run(attempt, attempt.get("submitted_turns") if evidence else None)
    for run_id, number in native_turns:
        limit = turn_limits.get(run_id)
        if type(limit) is not int or number > limit:
            raise ValueError(f"原始参数等价编号缺少对应的逐轮记录 {run_id} 第{number}轮")
    return {"runs": len(seen), "turn_records": turn_count, "archived_files": archived}


def load_reviewed_records(manifest):
    data = load_json(manifest)
    review_path = Path(manifest).with_name("reference-review.json")
    if not review_path.is_file():
        return data, {}
    hosts = load_json(review_path)["hosts"]
    return data, {
        host: review for host, review in hosts.items()
        if review.get("reference_eligible") is False
    }


def measurement_conditions(batch, run):
    conditions = {}
    for field in CONDITIONS:
        value = batch.get(field)
        if isinstance(value, dict) and set(value) & HOSTS:
            value = value.get(run["host"])
        value = run.get(field, value)
        if value is not None:
            conditions[field] = value
    return conditions


def condition_hash(batch, run):
    conditions = measurement_conditions(batch, run)
    if not conditions:
        return ""
    return hashlib.sha256(
        json.dumps(conditions, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def comparison_key(batch, run):
    campaign = run["campaign"]
    return (
        campaign,
        run["model"],
        batch["packs"][campaign]["sha256"],
        condition_hash(batch, run),
    )


def incremental_plan(reference, host, commit, current=None, previous=None):
    data, restricted = load_reviewed_records(reference)
    if host in restricted:
        raise ValueError(f"{host.upper()} 本批成绩仅供历史查阅，不能用作固定基准。{restricted[host]['reason']}")
    current_data, current_restrictions = load_reviewed_records(current) if current else ({"runs": []}, {})
    finished = {
        comparison_key(current_data, run)
        for run in current_data["runs"]
        if host not in current_restrictions
        and run["host"] == host
        and run["mode"] == "repl"
        and run.get("plugin_commit") == commit
        and run["status"] == "completed"
    }
    prior_runs = {}
    history = [data]
    if previous:
        previous_data, previous_restrictions = load_reviewed_records(previous)
        if host not in previous_restrictions:
            history.append(previous_data)
    for batch in history:
        for run in batch["runs"]:
            if (
                run["host"] == host
                and run["mode"] == "repl"
                and run["status"] == "completed"
                and run.get("plugin_commit")
                and run["plugin_commit"] != commit
            ):
                key = comparison_key(batch, run)
                prior_runs[key] = {
                    "id": run["id"],
                    "plugin_commit": run["plugin_commit"],
                }
    proposed = []
    for run in data["runs"]:
        if run["host"] != host or run["mode"] != "standard":
            continue
        campaign = run["campaign"]
        fingerprint = data["packs"][campaign]["sha256"]
        key = comparison_key(data, run)
        if key in finished:
            continue
        proposed.append(
            {
                "host": host,
                "mode": "repl",
                "campaign": campaign,
                "plugin_commit": commit,
                "model": run["model"],
                "seed": data["seed"],
                "reference_run": run["id"],
                "reference_status": run["status"],
                "previous_repl": prior_runs.get(key),
                "conditions": measurement_conditions(data, run),
                "pack_sha256": fingerprint,
            }
        )
    return proposed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    capture = commands.add_parser("archive", help="压缩已经核对可公开的整份会话目录")
    capture.add_argument("--source", type=Path, required=True)
    capture.add_argument("--output", type=Path, required=True)
    replay = commands.add_parser(
        "grade-reply", help="从宿主最终答复原文和当轮工作区重放内容评分"
    )
    replay.add_argument("--host", choices=sorted(HOSTS), required=True)
    replay.add_argument("--pack", type=Path, required=True)
    replay.add_argument("--turn", type=int, choices=range(1, 17), required=True)
    replay.add_argument("--reply", type=Path, required=True)
    replay.add_argument("--workspace", type=Path, required=True)
    replay.add_argument(
        "--evidence", type=Path, metavar="FILE.zip",
        help="在工作区外独占保存本轮答卷、原裁判回执及判分所用的文件副本",
    )
    check = commands.add_parser("verify", help="校验逐轮收件和全部归档字节")
    check.add_argument("manifest", type=Path)
    plan = commands.add_parser(
        "plan", help="只列出该 commit 的 REPL 任务，引用一次性标准运行"
    )
    plan.add_argument("--reference", type=Path, required=True)
    plan.add_argument("--host", choices=sorted(HOSTS), required=True)
    plan.add_argument("--commit", required=True)
    plan.add_argument(
        "--current", type=Path, help="该 commit 已有的记录，可略过已完成的工作流"
    )
    plan.add_argument(
        "--previous", type=Path, help="上一个可比提交的运行索引，默认用首轮 REPL"
    )
    args = parser.parse_args()
    if args.command == "grade-reply":
        sys.exit(grade_reply(args))
    if args.command == "verify":
        result = verify_round(args.manifest)
    elif args.command == "plan":
        result = incremental_plan(
            args.reference, args.host, args.commit, args.current, args.previous
        )
    else:
        result = create_archive(args.source, args.output)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, zipfile.BadZipFile) as exc:
        sys.exit(str(exc))
