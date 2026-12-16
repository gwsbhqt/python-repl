"""Build a portable, offline dashboard from chronological public benchmark manifests."""

import argparse
import hashlib
import json
import math
import re
from collections import Counter, defaultdict
from decimal import Decimal
from pathlib import Path, PurePosixPath
from urllib.parse import quote, urlsplit, urlunsplit

from dashboard_diagnosis import build_diagnosis
from records import condition_hash, load_reviewed_records, measurement_conditions

TURNS = 16
HOSTS = {"dsh", "agy"}
REPORTED_METRICS = {
    "passed": ("通过回合", "回合"),
    "format_passed": ("仅提交规定格式的答卷", "回合"),
    "tool_actions": ("工具调用", "次"),
    "exact_repeat_tool_calls": ("同参再次调用 · 可从公开原文复算", "次"),
    "native_exact_repeat_tool_calls": ("同参再次调用 · 按原始参数编号", "次"),
    "elapsed_s": ("耗时", "秒"),
    "model_steps": ("模型步数", "步"),
    "tool_errors": ("工具错误", "次"),
    "input_tokens": ("输入 token", "token"),
    "output_tokens": ("输出 token", "token"),
    "cache_read_tokens": ("缓存读 token", "token"),
    "cache_write_tokens": ("缓存写 token", "token"),
}

METRICS = {
    **REPORTED_METRICS,
    "completed_turns": ("完成并判分的回合", "回合"),
    "pass_rate": ("正式通过率", "%"),
    "repl_used_turns": ("使用持久 Python 工具的回合", "回合"),
    "format_failures": ("答卷格式失败", "回合"),
    "tool_error_turns": ("出现工具错误", "回合"),
    "tool_error_turn_rate": ("出现工具错误的回合占比", "%"),
    "recovered_tool_error_turns": ("出现工具错误且当轮正式通过", "回合"),
    "post_handoff_passed": ("交接后首轮通过（第 10 轮）", "回合"),
    "cache_read_share": ("缓存读占总输入", "%"),
}
RATES = {"pass_rate", "tool_error_turn_rate", "cache_read_share"}
CAMPAIGNS = ("A", "B", "C")
REPL_TOOLS = {
    "dsh": ("run_code",),
    "agy": ("mcp_repl_py_run", "mcp_agy-python-repl_conversation_run_code"),
}


def text(value):
    return str(value) if isinstance(value, (str, int)) and not isinstance(value, bool) else ""


def public_parts(value):
    """Archive names are literal POSIX filenames relative to their manifest."""
    if (
        not isinstance(value, str)
        or not value
        or "\\" in value
        or ":" in value
        or any(ord(c) < 32 for c in value)
    ):
        return ()
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts:
        return ()
    return path.parts


def source_base(value):
    if not value:
        return ""
    url = urlsplit(value)
    if (
        url.scheme not in ("https", "http")
        or not url.hostname
        or url.username is not None
        or url.password is not None
        or url.query
        or url.fragment
        or "\\" in value
    ):
        raise ValueError("归档地址前缀需要一个公开的 HTTP 或 HTTPS 目录地址")
    parts = url.path.strip("/").split("/")
    if url.hostname.lower() == "github.com" and len(parts) >= 4 and parts[2] == "tree":
        parts[2] = "blob"  # GitHub file links use blob, even if the supplied directory uses tree.
    folder = "/".join(parts).strip("/")
    return urlunsplit((url.scheme, url.netloc, f"/{folder}/" if folder else "/", "", ""))


def archive_prefix(manifest, batch, output):
    folder = manifest.parent
    # Use the public results layout even when the generated HTML is staged elsewhere.
    for parent in (folder, *folder.parents):
        if parent.name == "results":
            return folder.relative_to(parent).parts
    if folder == output.parent:
        return ()
    if folder.is_relative_to(output.parent):
        return folder.relative_to(output.parent).parts
    return (folder.name,) if folder.name == batch else ()


def safe_failure(value):
    # Display diagnostics only. Never publish surrounding transcripts, requests or settings.
    value = re.sub(
        r"(?<![\w/])/(?:Users|home|private|var/folders|Volumes)/[^\s，；。]+", "〔本机路径〕", value
    )
    value = re.sub(r"\b[A-Za-z]:\\[^\s，；。]+", "〔本机路径〕", value)
    return re.sub(r"\b[\w.%+-]+@[\w.-]+\.[A-Za-z]{2,}\b", "〔邮箱〕", value)


def reasons(row):
    found = []
    sources = [row] + [row[k] for k in ("grade", "grading", "judge") if isinstance(row.get(k), dict)]
    for source in sources:
        for field in (
            "failures",
            "failure_reasons",
            "failure_reason",
            "failure",
            "error",
            "error_message",
            "reason",
        ):
            value = source.get(field)
            for v in value if isinstance(value, list) else [value]:
                if isinstance(v, dict):
                    v = v.get("message") or v.get("reason") or v.get("code")
                if isinstance(v, str) and v.strip():
                    found.append(safe_failure(v.strip()))
    return list(dict.fromkeys(found))


def tool_labels(value):
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        return [f"{name} × {count}" if count > 1 else name for name, count in Counter(value).items()]
    if isinstance(value, dict):
        return [
            f"{name} × {count}" if type(count) is int and count >= 0 else name
            for name, count in value.items()
        ]
    return [value] if isinstance(value, str) and value else None


def used_repl_tool(host, names, actions):
    targets = REPL_TOOLS.get(host)
    if not targets or actions is None:
        return None
    if names is None:
        return 0 if actions == 0 else None
    if not isinstance(names, (list, dict)) or not all(
        isinstance(name, str) and name and name == name.strip() for name in names
    ):
        return None
    counts = Counter(names) if isinstance(names, list) else names
    if any(type(n) is not int or n < 0 for n in counts.values()) or sum(counts.values()) != actions:
        return None
    return int(any(counts.get(t, 0) > 0 for t in targets))


def percent(numerator, denominator):
    if numerator is None or not denominator or numerator > denominator:
        return None
    return 100 * numerator / denominator


def add_rates(values, host):
    completed = values["completed_turns"]
    values["pass_rate"] = percent(values["passed"], completed)
    values["tool_error_turn_rate"] = percent(values["tool_error_turns"], completed)
    reads, inputs = values["cache_read_tokens"], values["input_tokens"]
    total_input = None
    if host in HOSTS and reads is not None and inputs is not None and values["model_steps"] is not None:
        total_input = inputs if host == "dsh" else inputs + reads
    values["cache_read_share"] = percent(reads, total_input)


def clean_turn(row, host=None):
    passed = row.get("passed") if type(row.get("passed")) is bool else None
    result = {
        "turn": row["turn"],
        "passed": passed,
        "reasons": reasons(row),
        "tools": tool_labels(row.get("tool_names")),
        "diagnosis": None,
    }
    for key in REPORTED_METRICS:
        if key == "passed":
            continue
        v = row.get(key)
        if key == "format_passed" and type(v) is bool:
            v = int(v)
        valid = type(v) is int or (key == "elapsed_s" and type(v) is float and math.isfinite(v))
        result[key] = v if valid and v >= 0 and (key != "format_passed" or v <= 1) else None
    if host == "agy" and "tool_errors" not in row:
        steps = row.get("tool_error_steps")
        if isinstance(steps, list) and all(type(n) is int and n >= 0 for n in steps):
            result["tool_errors"] = len(steps)
    errors, formatted = result["tool_errors"], result["format_passed"]
    result["completed_turns"] = 1 if passed is not None else None
    result["repl_used_turns"] = used_repl_tool(host, row.get("tool_names"), result["tool_actions"])
    result["format_failures"] = 1 - formatted if formatted is not None else None
    result["tool_error_turns"] = int(errors > 0) if errors is not None else None
    result["recovered_tool_error_turns"] = (
        int(errors > 0 and passed) if errors is not None and passed is not None else None
    )
    result["post_handoff_passed"] = int(passed) if row["turn"] == 10 and passed is not None else None
    add_rates(result, host)
    return result


def aggregate(rows, host):
    totals = dict.fromkeys(METRICS)
    for key in METRICS.keys() - RATES:
        values = [row[key] for row in rows]
        if not values or None in values:
            continue
        if key == "elapsed_s":
            totals[key] = float(sum(Decimal(str(v)) for v in values))
        else:
            totals[key] = sum(values)
    if totals["model_steps"] is None:
        for key in REPORTED_METRICS:
            if key.endswith("_tokens"):
                totals[key] = None
    add_rates(totals, host)
    return totals


def whole_metrics(turns, complete, host=None):
    known = {key: sum(t[key] is not None for t in turns) for key in METRICS}
    if not complete or len(turns) != TURNS:
        return dict.fromkeys(METRICS), known
    totals = aggregate(turns, host)
    totals["post_handoff_passed"] = next((t["post_handoff_passed"] for t in turns if t["turn"] == 10), None)
    return totals, known


def round_order(manifest):
    name = manifest.parent.name
    pieces = re.split(r"(\d+)", name)
    return [int(p) if p.isdigit() else p.casefold() for p in pieces], name


def discover_manifests(inputs):
    if isinstance(inputs, (str, Path)):
        inputs = [inputs]
    manifests = []
    for value in inputs:
        path = Path(value)
        if path.is_dir():
            rounds = sorted(path.glob("round-*/records.json"), key=round_order)
            if not rounds:
                raise ValueError(f"未找到公开记录 {path}/round-*/records.json")
            manifests.extend(rounds)
        else:
            manifests.append(path)
    return list(dict.fromkeys(p.resolve() for p in manifests))


def fingerprint(value):
    encoded = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def pack_key(packet):
    if not isinstance(packet, dict):
        return None
    digest = text(packet.get("sha256")).lower()
    if not re.fullmatch(r"[a-f0-9]{64}", digest):
        return None
    # The sealed pack includes the judges; an explicit judge manifest must also agree.
    return digest, fingerprint(packet["judge_sources"]) if "judge_sources" in packet else ""


def full_commit(value):
    commit = text(value).lower()
    return commit if re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", commit) else ""


def public_href(value, prefix, base_url):
    parts = public_parts(value)
    return base_url + "/".join(quote(p, safe="") for p in (*prefix, *parts)) if parts else None


def measurement(rows, scope, host):
    if not rows:
        return {"run_ids": [], "status": "missing", "values": dict.fromkeys(METRICS)}
    expected = list(CAMPAIGNS) if scope == "all" else [scope]
    ordered = sorted(rows, key=lambda r: r["campaign"])
    complete = [r["campaign"] for r in ordered] == expected and all(r["complete"] for r in ordered)
    return {
        "run_ids": [r["id"] for r in ordered],
        "status": "completed" if complete else "incomplete",
        "values": aggregate([r["totals"] for r in ordered], host) if complete else dict.fromkeys(METRICS),
    }


def condition_group(conditions, source_id, review=None):
    if review:
        return ("historical", source_id, conditions)
    # Two batches with no recorded runtime settings do not establish identical conditions.
    return conditions or ("batch", source_id)


def comparisons(runs, batches, slots, contexts):
    groups = defaultdict(list)
    for r in runs:
        if not (r["official"] and r["matchable"] and r["id"]):
            continue
        batch_packs, source_id = contexts[r["batch"]]
        group = condition_group(r["conditions"], source_id, r.get("reference_review"))
        fixed = r["host"], r["model"], r["seed"], group
        suite = tuple(batch_packs.get(c) for c in CAMPAIGNS)
        groups[(*fixed, "all", suite)].append(r)
        groups[(*fixed, r["campaign"], batch_packs[r["campaign"]])].append(r)

    series = []
    for key, rows in groups.items():
        host, model, seed, _, scope, _ = key
        conditions = rows[0]["conditions"]
        standards, versions = defaultdict(list), defaultdict(list)
        for r in rows:
            if r["mode"] == "standard":
                standards[r["batch"]].append(r)
            elif (commit := full_commit(r["commit"])):
                versions[(r["batch"], commit)].append(r)
        baseline = None
        for index, standard in standards.items():
            source = measurement(standard, scope, host)
            if source["status"] == "completed":
                baseline = {"batch": batches[index], **source}
                break
        series_id = fingerprint(key)
        setting = f"条件 {series_id[:8]}" if conditions else f"设置未记录，仅本批 {series_id[:8]}"
        review = rows[0].get("reference_review")
        if review:
            setting = f"历史分 · {setting}"
        series.append({
            **({"reference_review": review} if review else {}),
            "host": host,
            "scope": scope,
            "model": model,
            "seed": seed,
            "conditions": conditions,
            "series_id": series_id,
            "label": f"{model} · 种子 {seed} · {batches[rows[0]['batch']]} · {setting}",
            "baseline": baseline,
            "points": [
                {
                    "batch": batches[index],
                    "commit": commit,
                    **measurement(versions.get((index, commit), []), scope, host),
                }
                for index, commit in slots
            ],
        })
    return series


def load_data(manifests, output, base_url):
    batches, runs, slots, contexts = [], [], [], []
    seen = set()
    output = Path(output).resolve()
    for batch_index, manifest in enumerate(discover_manifests(manifests)):
        if manifest == output:
            raise ValueError("输出不能覆盖作为输入的批次记录")
        data, restricted = load_reviewed_records(manifest)
        label = text(data.get("round")) or f"批次 {batch_index + 1}"
        batches.append(label)
        batch_packs = {c: pack_key(data.get("packs", {}).get(c)) for c in CAMPAIGNS}
        source_id = None
        prefix = archive_prefix(manifest, label, output)
        reference_reviews = {
            host: {
                "reason": safe_failure(review["reason"]),
                "source": public_href(review.get("source"), prefix, base_url),
            }
            for host, review in restricted.items()
        }
        diagnosis = build_diagnosis(manifest, data)["runs"]
        official_batch = not text(data.get("status")).startswith("observ")
        declared = full_commit(data.get("tested_plugin_commit"))
        commits = dict.fromkeys([declared] if declared and official_batch else [])
        for raw in data["runs"]:
            host, mode, campaign = (raw[k] for k in ("host", "mode", "campaign"))
            if host not in HOSTS or mode not in ("repl", "standard") or campaign not in CAMPAIGNS:
                raise ValueError("运行包含未知的宿主、模式或工作流")
            rid = text(raw.get("id"))
            model, commit, status = (text(raw.get(k)) for k in ("model", "plugin_commit", "status"))
            seed = text(raw.get("seed", data.get("seed")))
            packet = batch_packs[campaign]
            digest = packet[0] if packet else ""
            official = official_batch and not status.startswith("observ") and raw.get("official") is not False
            claimed_pack = text(raw.get("pack_sha256", digest)).lower()
            valid = bool(official and model and seed and digest and claimed_pack == digest)
            settings = measurement_conditions(data, raw)
            conditions = condition_hash(data, raw) if any(v not in ("", [], {}) for v in settings.values()) else ""
            reference_review = reference_reviews.get(host)
            if (not conditions or reference_review) and source_id is None:
                source_id = fingerprint(data)
            group = (
                [host, campaign, model, digest, seed, condition_group(conditions, source_id, reference_review), packet[1]]
                if valid else ["unknown", len(runs)]
            )
            archive = raw.get("archive") or {}
            href = public_href(archive.get("path"), prefix, base_url) if isinstance(archive, dict) else None
            if rid:
                # A copied record keeps its original conditions even if its new manifest declares other settings.
                evidence = archive.get("sha256") if isinstance(archive, dict) else None
                identity = (
                    host, mode, campaign, rid, model, commit, official, status, evidence,
                    fingerprint(raw.get("turns", [])),
                )
                if identity in seen:
                    continue
                seen.add(identity)
            if official and mode == "repl" and (version := full_commit(commit)):
                commits[version] = None
            turns = [clean_turn(t, host) for t in raw.get("turns", [])]
            numbers = [t["turn"] for t in turns]
            if any(type(n) is not int or not 1 <= n <= TURNS for n in numbers) or len(set(numbers)) != len(
                numbers
            ):
                raise ValueError("回合编号须唯一且在 1 到 16 之间")
            turns.sort(key=lambda t: t["turn"])
            reviews = diagnosis.get(rid, {}) if official else {}
            for turn in turns:
                review = reviews.get(str(turn["turn"]))
                if review:
                    turn["diagnosis"] = {key: review[key] for key in ("category", "label", "detail")}
                    if review.get("example") is True:
                        turn["diagnosis"]["example"] = True
                    source = public_href(review.get("source"), prefix, base_url)
                    if source:
                        turn["diagnosis"]["source"] = source
            complete = (
                official and status == "completed" and len(turns) == TURNS
                and all(t["passed"] is not None for t in turns)
            )
            totals, known = whole_metrics(turns, complete, host)
            telemetry = data.get("telemetry")
            wording = telemetry.get(host) if isinstance(telemetry, dict) else None
            runs.append(
                {
                    "batch": batch_index,
                    **({"reference_review": reference_review} if reference_review else {}),
                    "host": host,
                    "mode": mode,
                    "campaign": campaign,
                    "id": rid,
                    "model": model,
                    "commit": commit,
                    "status": status,
                    "seed": seed,
                    "pack": digest,
                    "conditions": conditions,
                    "official": official,
                    "policy": safe_failure(wording) if isinstance(wording, str) else "",
                    "matchable": valid,
                    "group": json.dumps(group, separators=(",", ":")),
                    "turns": turns,
                    "complete": complete,
                    "totals": totals,
                    "known": known,
                    "href": href,
                }
            )
        slots.extend((batch_index, commit) for commit in commits)
        contexts.append((batch_packs, source_id))
    book = json.loads(Path(__file__).with_name("tasks.json").read_text(encoding="utf-8"))
    campaigns = {
        key: {"name": v["name"], "titles": {str(t["turn"]): t["title"] for t in v["turns"]}}
        for key, v in book["campaigns"].items()
    }
    return {
        "batches": batches,
        "runs": runs,
        "metrics": METRICS,
        "campaigns": campaigns,
        "comparisons": comparisons(runs, batches, slots, contexts),
    }


def main():
    parser = argparse.ArgumentParser(description="从按时间排列的公开记录生成单文件离线测评看板。")
    parser.add_argument("records", nargs="+", type=Path, help="公开结果目录或从早到晚的批次记录")
    parser.add_argument(
        "--output", type=Path, required=True, help="输出 HTML，默认归档链接相对于公开结果目录"
    )
    parser.add_argument("--source-base", help="公开结果目录的网页地址，可用 GitHub 的 tree 地址")
    args = parser.parse_args()
    try:
        data = load_data(args.records, args.output, source_base(args.source_base))
        payload = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        payload = payload.replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")
        template = Path(__file__).with_name("dashboard-template.html").read_text(encoding="utf-8")
        if "__OVERVIEW_JS__" in template:
            overview = Path(__file__).with_name("dashboard-overview.js").read_text(encoding="utf-8")
            template = template.replace("__OVERVIEW_JS__", overview)
        page = template.replace("__DATA__", payload)
        args.output.write_text(page, encoding="utf-8")
    except (ValueError, KeyError, OSError) as error:
        parser.exit(1, f"生成失败：{error}\n")


if __name__ == "__main__":
    main()
