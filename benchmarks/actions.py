"""Count model-issued tool actions in one reviewed records.py ZIP, without exporting arguments.

A repeated call has the same name and the same full JSON argument object as an earlier
call in the same business turn. Object key order and serialization whitespace do not
matter; array order, string whitespace, values and types do. Each occurrence after
its first counts once. A turn with any unavailable or redacted arguments has a null
repeat count, including a redacted field with only a private original hash. Coverage
is complete_argument_calls / tool_actions (null for an empty or unobserved turn).
Format compliance is the ledger's separate format_passed metric.
"""

import argparse
import hashlib
import json
import re
import sys
import zipfile
from collections import Counter, defaultdict
from decimal import Decimal
from pathlib import Path

from records import INVENTORY, hash_stream


def _unique(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise ValueError("归档 JSON 含重复字段")
        out[k] = v
    return out


def _json(data):
    return json.loads(
        data, object_pairs_hook=_unique, parse_float=Decimal, parse_constant=_bad_number
    )


def _bad_number(value):
    raise ValueError("JSON 含非标准数字")


class _Archive:
    def __init__(self, archive):
        self.zip = archive
        self.index = _json(archive.read(INVENTORY))
        names = archive.namelist()
        if (
            not isinstance(self.index, dict)
            or len(set(names)) != len(names)
            or set(names) != set(self.index) | {INVENTORY}
        ):
            raise ValueError("会话封存清单与成员不一致")

    def read(self, name):
        if name not in self.index:
            return None
        with self.zip.open(name) as stream:
            if hash_stream(stream) != self.index[name]:
                raise ValueError("所用会话证据与封存指纹不符")
        return self.zip.read(name)

    def json(self, name):
        data = self.read(name)
        return None if data is None else _json(data)


def _signature(value):
    if isinstance(value, dict):
        return (
            "object",
            tuple(sorted((key, _signature(item)) for key, item in value.items())),
        )
    if isinstance(value, list):
        return ("array", tuple(_signature(item) for item in value))
    return type(value).__name__, value


def _args(value, *, serialized=False):
    if serialized:
        if not isinstance(value, str):
            return None
        try:
            value = _json(value)
        except ValueError:
            return None
    if not isinstance(value, dict):
        return None
    return _signature(value)


def _counts(summary):
    if isinstance(summary, dict) and all(
        isinstance(k, str) and type(v) is int and v >= 0 for k, v in summary.items()
    ):
        return Counter(summary)
    return None


def _turn(n, calls, original, *, returns=None, errors=None):
    if calls is None:
        total = known = repeats = ratio = match = None
    else:
        total = len(calls)
        known = sum(bool(name) and signature is not None for name, signature in calls)
        repeats = total - len(set(calls)) if total == known else None
        ratio = known / total if total else None
        match = (
            Counter(name for name, _ in calls) == original
            if original is not None
            else None
        )
    return {
        "turn": n,
        "tool_actions": total,
        "exact_repeat_tool_calls": repeats,
        "complete_argument_calls": known,
        "argument_coverage": ratio,
        "native_count_matches": match,
        "observed_tool_results": returns,
        "observed_error_results": errors,
    }


def _wire_arguments(archive, member):
    # Only choice zero is accepted by the DSH controller. Never inspect request histories or result echoes.
    parts = defaultdict(lambda: {"id": [], "name": [], "arguments": []})
    completed = False
    finished = False
    for line in archive.read(member).splitlines():
        if not line.startswith(b"data:"):
            continue
        payload = line[5:].strip()
        if payload == b"[DONE]":
            completed = True
            continue
        for choice in _json(payload).get("choices", []):
            if choice.get("index", 0) != 0:
                continue
            if choice.get("finish_reason") == "tool_calls":
                finished = True
            for fragment in choice.get("delta", {}).get("tool_calls", []):
                buf = parts[fragment["index"]]
                fn = fragment.get("function") or {}
                for key, field in [
                    ("id", fragment.get("id")),
                    ("name", fn.get("name")),
                    ("arguments", fn.get("arguments")),
                ]:
                    if field is not None:
                        buf[key].append(field)
    if not (completed and finished):
        return []
    calls = []
    for part in parts.values():
        call_id, name = "".join(part["id"]), "".join(part["name"])
        if call_id and name and part["arguments"]:
            calls.append(
                (call_id, name, _args("".join(part["arguments"]), serialized=True))
            )
    return calls


def _unchanged(changes, allowed=()):
    return isinstance(changes, dict) and all(
        type(count) is int and count >= 0 and (not count or key in allowed)
        for key, count in changes.items()
    )


def _dsh(archive):
    run = archive.json("run.json")
    if not isinstance(run, dict) or run.get("host") != "dsh":
        raise ValueError("需要 DSH 正式业务会话包")
    records = {row["turn"]: row for row in run["turns"]}
    manifests = archive.json("archive-manifest.json") or {}
    changes = {
        r.get("public"): r.get("replacements") for r in manifests.get("files", [])
    }
    turns = []
    for n in range(1, 17):
        record = records.get(n, {})
        original = _counts(record.get("tool_calls"))
        member = f"{n:02}.events.jsonl"
        data = archive.read(member)
        if data is None or type(record.get("host_turn")) is not int:
            turns.append(_turn(n, None, original))
            continue
        calls, results = {}, {}
        started = ended = False
        event_arguments_intact = _unchanged(
            changes.get(member), {"private_gateway_account_field"}
        )
        for line in data.splitlines():
            if not line.strip():
                continue
            event = _json(line).get("params", {}).get("event", {})
            d = event.get("data", {})
            if d.get("turn") != record["host_turn"]:
                continue
            kind = event.get("type")
            started |= kind == "turn/start"
            ended |= kind == "turn/end"
            if event.get("surfaceOp") != "append":
                continue
            msg = d.get("message", {})
            if kind == "tool/result":
                cid, error = msg.get("toolCallId"), msg.get("isError")
                if isinstance(cid, str) and type(error) is bool:
                    results[cid] = error
            if (
                kind != "assistant/message"
                or msg.get("role") != "assistant"
                or msg.get("source", {}).get("kind") != "model"
            ):
                continue
            for block in msg.get("content", []):
                if block.get("type") == "tool-call":
                    cid, name = block.get("id"), block.get("name")
                    if (
                        not isinstance(cid, str)
                        or not cid
                        or not isinstance(name, str)
                        or not name
                        or cid in calls
                    ):
                        raise ValueError("DSH 模型调用缺少唯一身份或名称")
                    calls[cid] = (
                        name,
                        _args(block.get("arguments"), serialized=True)
                        if event_arguments_intact
                        else None,
                    )
        if not (started and ended):
            turns.append(_turn(n, None, original))
            continue
        if any(signature is None for _, signature in calls.values()):
            prefix = f"model/turn-{n:02}/"
            for file in archive.index:
                if not (file.startswith(prefix) and file.endswith("/response.body")):
                    continue
                # This named redaction affects outer gateway usage fields. Function.arguments is an escaped JSON string.
                if not _unchanged(changes.get(file), {"private_gateway_account_field"}):
                    continue
                for cid, name, arguments in _wire_arguments(archive, file):
                    if cid in calls and calls[cid][0] == name and arguments is not None:
                        previous = calls[cid][1]
                        if previous is not None and previous != arguments:
                            raise ValueError("同一响应调用的完整参数记录冲突")
                        calls[cid] = (name, arguments)
        outcomes = [results[cid] for cid in calls if cid in results]
        turns.append(
            _turn(
                n,
                list(calls.values()),
                original,
                returns=len(outcomes),
                errors=sum(outcomes),
            )
        )
    return turns


def _overlaps(location, path):
    return location == path or any(
        location.startswith(path + sep) or path.startswith(location + sep)
        for sep in (".", "[")
    )


def _agy_steps(lines):
    steps = {}
    for line in lines:
        if line.strip():
            row = _json(line)
            index = row["step_index"]
            if type(index) is not int or index in steps:
                raise ValueError("AGY 轨迹步骤缺少唯一序号")
            steps[index] = row
    return steps


def _agy_calls(steps, start, end, locations):
    calls = []
    for i in range(start, end + 1):
        row = steps[i]
        if row.get("source") != "MODEL" or row.get("type") != "PLANNER_RESPONSE":
            continue
        raw_calls = row.get("tool_calls", [])
        if not isinstance(raw_calls, list):
            return None
        for j, call in enumerate(raw_calls):
            path = f"transcript_full.jsonl:{i}.tool_calls[{j}]"
            name = call.get("name")
            if not isinstance(name, str) or not name:
                raise ValueError("AGY 模型调用缺少名称")
            changed = locations is None or any(
                loc == "transcript_full.jsonl"
                or _overlaps(loc, path + ".args")
                or _overlaps(loc, path + ".name")
                for loc in locations
            )
            value = call.get("args")
            signature = (
                None if changed else _args(value, serialized=isinstance(value, str))
            )
            calls.append((name, signature))
    return calls


def _has_interval(steps, start, end, last):
    return (
        type(start) is int
        and type(end) is int
        and last < start <= end
        and all(i in steps for i in range(start, end + 1))
    )


def _agy(archive):
    src = archive.read("transcript_full.jsonl")
    if src is None:
        raise ValueError("需要 AGY 正式业务会话包")
    steps = _agy_steps(src.splitlines())
    revisions = archive.json("redactions.json")
    locations = (
        None
        if revisions is None
        else {r["location"] for r in revisions if r["replacements"]}
    )
    turns, last = [], -1
    for n in range(1, 17):
        result = archive.json(f"turn-{n:02}/result.json") or {}
        original = _counts(result.get("tool_names"))
        start, end = result.get("receipt_step"), result.get("reply_step")
        if not _has_interval(steps, start, end, last):
            turns.append(_turn(n, None, original))
            continue
        last = end
        calls = _agy_calls(steps, start, end, locations)
        # A GENERIC step can contain arbitrary text with an error lookalike. No linked boolean receipt is exported here.
        turns.append(_turn(n, calls, original))
    return turns


def analyze_archive(host, archive):
    """Return JSON-safe counts/coverage for all sixteen turns in one sealed session ZIP."""
    if host not in ("dsh", "agy"):
        raise ValueError("宿主须为 dsh 或 agy")
    with zipfile.ZipFile(archive) as handle:
        source = _Archive(handle)
        turns = _dsh(source) if host == "dsh" else _agy(source)
    counted = [t for t in turns if t["tool_actions"] is not None]
    total = sum(t["tool_actions"] for t in counted)
    full = sum(t["complete_argument_calls"] for t in counted)
    coverage = {
        "turns_with_actions_count": len(counted),
        "turns_with_exact_repeat_count": sum(
            t["exact_repeat_tool_calls"] is not None for t in turns
        ),
        "observed_tool_actions": total,
        "complete_argument_calls": full,
        "argument_coverage": full / total if total else None,
        "native_count_turns_compared": sum(
            t["native_count_matches"] is not None for t in turns
        ),
        "native_count_turns_matched": sum(
            t["native_count_matches"] is True for t in turns
        ),
    }
    return {"host": host, "turns": turns, "coverage": coverage}


NATIVE_RULES = {
    "evidence": "编号从本机留存的 AGY 原始轨迹派生，生成时校验原件指纹和每轮的宿主收件。公开编号可复算重复次数，核验编号的分配需要同一原本。",
    "ordering": "仅取当轮模型工具调用，按轨迹步骤及同一步内的原始顺序排列。",
    "identity": "每轮从 1 起，工具名和完整 JSON 参数相同的调用复用第一次出现的编号。对象键序和序列化空白不影响比较，数组顺序、字符串内容和参数类型参与比较。",
    "missing": "缺少完整参数的调用记为 null，已知调用仍按出现顺序编号。该轮有任何未知项时，重复次数为 null。",
    "recompute": "完整轮的重复次数等于编号总数减去不同编号数。空轮为 0。",
}


def _native_equivalence(run_id, folder):
    match = re.fullmatch(
        r"round-[0-9]+-agy-(standard|observed-repl|repl)-([ABC])", run_id
    )
    if match is None:
        raise ValueError("需要业务批次清单中的公开 AGY 组名")
    folder = Path(folder)
    if (folder / "redactions.json").exists():
        raise ValueError("原本派生入口需要未脱敏的原始轨迹")
    manifest = _json((folder / "archive-checksums.json").read_bytes())
    entries = {item["file"]: item for item in manifest}
    if len(entries) != len(manifest):
        raise ValueError("原本封存清单存在重复项")

    def verified(name):
        item = entries.get(name)
        raw = (folder / name).read_bytes()
        if (
            not item
            or item.get("bytes") != len(raw)
            or item.get("sha256") != hashlib.sha256(raw).hexdigest()
        ):
            raise ValueError("轨迹或收件与原本封存指纹不符")
        return raw

    scope = _json(verified("scope.json"))
    mode = "standard" if match[1] == "standard" else "repl"
    if (scope.get("host"), scope.get("mode"), scope.get("campaign")) != (
        "agy",
        mode,
        match[2],
    ):
        raise ValueError("公开组名与本机原本身份不一致")
    steps = _agy_steps(verified("transcript_full.jsonl").splitlines())
    turns = []
    last = -1
    for turn in range(1, 17):
        receipt = _json(verified(f"turn-{turn:02}/result.json"))
        start, end = receipt.get("receipt_step"), receipt.get("reply_step")
        if receipt.get("turn") != turn or not _has_interval(steps, start, end, last):
            raise ValueError("原始轨迹缺少当轮的连续步骤或收件")
        last = end
        original = _counts(receipt.get("tool_names"))
        calls = _agy_calls(steps, start, end, ())
        if (
            original is None
            or calls is None
            or Counter(name for name, _ in calls) != original
        ):
            raise ValueError("当轮的顶层调用不能与宿主收件逐工具对齐")
        ordinals, known = [], {}
        for pair in calls:
            ordinal = None
            if pair[1] is not None:
                ordinal = known.setdefault(pair, len(known) + 1)
            ordinals.append(ordinal)
        complete = len(ordinals) - ordinals.count(None)
        turns.append(
            {
                "turn": turn,
                "ordinals": ordinals,
                "tool_actions": len(ordinals),
                "complete_argument_calls": complete,
                "exact_repeat_tool_calls": complete - len(known)
                if complete == len(ordinals)
                else None,
            }
        )
    return {"id": run_id, "turns": turns}


def native_action_equivalence(runs):
    """Derive shareable within-turn ordinals for a mapping of public run IDs to original AGY folders."""
    if not runs:
        raise ValueError("需要至少一组 AGY 原本")
    return {
        "schema": "agy-native-action-equivalence-v1",
        "rules": dict(NATIVE_RULES),
        "runs": [_native_equivalence(run_id, runs[run_id]) for run_id in sorted(runs)],
    }


def main():
    if sys.argv[1:2] == ["native-equivalence"]:
        parser = argparse.ArgumentParser(
            prog="actions.py native-equivalence",
            description="从 AGY 本机原本生成每轮调用的匿名等价编号。",
        )
        parser.add_argument(
            "--source",
            nargs=2,
            action="append",
            required=True,
            metavar=("PUBLIC_RUN_ID", "RAW_DIR"),
        )
        pairs = parser.parse_args(sys.argv[2:]).source
        runs = dict(pairs)
        if len(runs) != len(pairs):
            parser.error("公开组名重复")
        result = native_action_equivalence(runs)
    else:
        parser = argparse.ArgumentParser(
            description=__doc__, epilog="本机原本派生用 native-equivalence --help。"
        )
        parser.add_argument("--host", choices=("dsh", "agy"), required=True)
        parser.add_argument("--archive", type=Path, required=True)
        args = parser.parse_args()
        result = analyze_archive(args.host, args.archive)
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile) as exc:
        sys.exit("无法核验这份会话归档 (" + type(exc).__name__ + ")")
