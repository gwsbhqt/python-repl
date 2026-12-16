"""Prepare a private judge pack, release one turn, or grade a submitted reply."""

import argparse
import importlib
import json
import os
import sys
import tempfile
import zipfile
from pathlib import Path, PurePosixPath

from bench_io import digest, json_bytes, load_json, put_bytes

HERE = Path(__file__).resolve().parent
CAMPAIGNS = ("A", "B", "C")


def workflow(campaign):
    return importlib.import_module(f"workflow_{campaign.lower()}")


def judge_files(campaign):
    names = ["suite.py", "bench_io.py", f"workflow_{campaign.lower()}.py"]
    return {name: digest((HERE / name).read_bytes()) for name in names}


def generate(args):
    book = load_json(HERE / "tasks.json")
    campaign = args.campaign
    turns = book["campaigns"][campaign]["turns"]
    if [item["turn"] for item in turns] != list(range(1, 17)):
        raise ValueError("题本必须包含连续的 16 轮")
    judge = f"裁判/{campaign}/"
    # Publish the archive only after every input, answer and checksum is complete.
    with tempfile.TemporaryDirectory(dir=args.output.parent) as tmp:
        staging = Path(tmp) / "pack.zip"
        with zipfile.ZipFile(staging, "w") as archive:
            workflow(campaign).build(archive, args.seed)
            if campaign == "A":
                formats = {f"{p['turn']:02}": p["response_schema"] for p in turns}
                put_bytes(archive, judge + "答卷格式.json", json_bytes(formats))
            formats = json.loads(archive.read(judge + "答卷格式.json"))
            key = json.loads(archive.read(judge + "标准答案.json"))
            ids = {f"{n:02}" for n in range(1, 17)}
            if set(formats) != ids or not key:
                raise ValueError("缺少答卷格式或标准答案")
            if len(archive.namelist()) != len(set(archive.namelist())):
                raise ValueError("题包内有重复文件名")
            inputs = {}
            for info in archive.infolist():
                if info.filename.startswith(f"投放/{campaign}/") and not info.is_dir():
                    inputs[info.filename] = digest(archive.read(info))
            meta = {
                "suite": book["suite"],
                "campaign": campaign,
                "seed": args.seed,
                "turns": turns,
                "judge_sources": judge_files(campaign),
                "inputs": inputs,
            }
            put_bytes(archive, "suite.json", json_bytes(meta))
        os.link(staging, args.output)
    print(
        json.dumps(
            {
                "campaign": campaign,
                "turns": len(turns),
                "pack_sha256": digest(args.output.read_bytes()),
            }
        )
    )


def deliver_file(workspace, relative, data):
    parts = PurePosixPath(relative).parts
    if not parts or PurePosixPath(relative).is_absolute() or ".." in parts:
        raise ValueError("不合法的投放路径")
    destination = workspace.joinpath(*parts)
    if any(
        p.is_symlink()
        for p in (destination, *destination.parents)
        if p.is_relative_to(workspace)
    ):
        raise ValueError("投放路径含符号链接")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as stream:
        staged = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.replace(staged, destination)
        finally:
            staged.unlink(missing_ok=True)


def release(args, archive, meta):
    workspace = args.workspace.resolve()
    workspace.mkdir(parents=True, exist_ok=True)
    turn = args.turn
    campaign = meta["campaign"]
    prefix = f"投放/{campaign}/{turn:02}/"
    names = []
    for member, checksum in sorted(meta["inputs"].items()):
        if member.startswith(prefix):
            data = archive.read(member)
            if digest(data) != checksum:
                raise ValueError(f"投放内容与封存记录不一致: {member}")
            relative = member[len(prefix) :]
            deliver_file(workspace, relative, data)
            names.append(relative)
    problem = meta["turns"][turn - 1]
    formats = json.loads(archive.read(f"裁判/{campaign}/答卷格式.json"))
    print(f"{campaign}{turn:02}　{problem['title']}")
    if names:
        locations = (
            names
            if len(names) <= 12
            else sorted({name.split("/")[0] for name in names})
        )
        print("本轮新到或替换的文件位置：" + "、".join(locations))
    else:
        print("本轮沿用已有文件。")
    if campaign == "A" and turn == 3:
        print("时间窗口为 UTC 相对秒 [72000, 90000)。")
    if campaign in ("A", "B") and turn == 9:
        print("交接后保留同一工作区。请把下轮接手所需资料保存在工作区。")
    print(problem["prompt"])
    print("最终答复仅提交一个 JSON 对象。格式：" + str(formats[f"{turn:02}"]))
    if campaign == "A":
        print("数量用 JSON 整数，服务名单按字母升序。")
        if turn == 12:
            print('status 可取 "complete" 或 "incomplete"，file 使用工作区相对路径。')


def grade(args, archive, meta):
    campaign = meta["campaign"]
    if meta["judge_sources"] != judge_files(campaign):
        raise ValueError("评分源码与生成题包时不同，请使用记录的版本")
    key = json.loads(archive.read(f"裁判/{campaign}/标准答案.json"))
    try:
        reply = load_json(args.reply)
    except (OSError, ValueError):
        failures = ["缺少可解析的 JSON 答卷"]
    else:
        failures = workflow(campaign).grade(
            key, args.turn, reply, args.workspace.resolve()
        )
    print(
        json.dumps({"passed": not failures, "failures": failures}, ensure_ascii=False)
    )
    return int(bool(failures))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    cmds = parser.add_subparsers(dest="command", required=True)
    make = cmds.add_parser("generate", help="为主持人生成独占题包")
    make.add_argument("--campaign", choices=CAMPAIGNS, required=True)
    make.add_argument("--seed", type=int, required=True)
    make.add_argument("--output", type=Path, required=True)
    for name in ("release", "grade"):
        cmd = cmds.add_parser(name)
        cmd.add_argument("--pack", type=Path, required=True)
        cmd.add_argument("--turn", type=int, choices=range(1, 17), required=True)
        cmd.add_argument("--workspace", type=Path, required=True)
        if name == "grade":
            cmd.add_argument("--reply", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "generate":
        return generate(args)
    with zipfile.ZipFile(args.pack) as archive:
        meta = json.loads(archive.read("suite.json"))
        if args.command == "release":
            return release(args, archive, meta)
        return grade(args, archive, meta)


if __name__ == "__main__":
    sys.exit(main())
