"""Join official grades and the optional published DSH format review by turn."""

import json
from collections import Counter
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from bench_io import digest, load_json, same_json
from records import hash_stream, local_path


FORMAT_REVIEW = "dsh-format-review.json"
LABELS = {
    "official_pass": "整份答卷正式通过",
    "content_pass": "取出答案后通过",
    "content_fail": "取出答案后仍未通过",
    "missing_snapshot": "缺当时的文件，无法复判",
    "invalid_object": "代码块里也读不出有效的 JSON 对象",
}


def _review_index(manifest_path, manifest):
    path = manifest_path.with_name(FORMAT_REVIEW)
    declared = manifest.get("independent_reviews")
    if not isinstance(declared, list) or FORMAT_REVIEW not in declared or not path.is_file():
        return {}
    try:
        report = load_json(path)
    except (OSError, ValueError):
        return {}
    if not isinstance(report, dict) or report.get("schema_version") != 1:
        return {}
    if report.get("host", "dsh") != "dsh":
        return {}

    reviewed_packs = report.get("source_checks", {}).get("pack_sha256", {})
    index = {}
    for row in report.get("turns", []):
        campaign = row.get("campaign")
        pack = reviewed_packs.get(campaign)
        if not pack or pack != manifest.get("packs", {}).get(campaign, {}).get("sha256"):
            continue
        if row.get("host", "dsh") != "dsh" or type(row.get("turn")) is not int:
            continue
        key = (row.get("mode"), campaign, pack, row["turn"])
        # This review schema has one source per mode, campaign and turn.
        index[key] = None if key in index else row
    return index


def _review_outcome(row):
    extraction = row.get("extraction")
    outcome = row.get("diagnostic")
    if row.get("json_fence_count") != 1:
        return None
    if outcome == "not_graded_no_unique_object":
        if extraction in ("invalid_json", "top_level_not_object") and "judge" not in row:
            return "invalid_object", "单读代码块也得不到题目要求的 JSON 对象。这份答案没有进入内容复判。"
        return None
    if extraction != "unique_json_object" or not isinstance(row.get("extracted_object"), dict):
        return None

    scope = row.get("grade_scope")
    if scope == "workspace_required":
        if outcome == "unverifiable_no_contemporaneous_snapshot" and "judge" not in row:
            return "missing_snapshot", "代码块里的答案可以读取。这道题还要检查当时交出的文件，归档里缺少能重判这一回合的副本。"
        snapshot = row.get("reconstruction", {})
        if not snapshot.get("workspace_snapshot") or not snapshot.get("snapshot_sha256"):
            return None
    elif scope != "answer_only":
        return None

    judge = row.get("judge", {})
    receipt = judge.get("receipt", {})
    failures = receipt.get("failures")
    if outcome == "passed" and receipt.get("passed") is True:
        if judge.get("exit_code") == 0 and failures == []:
            if scope == "workspace_required":
                return "content_pass", "取出代码块里的答案，再检查当时保存的文件，两项都通过了原评分程序的验收。"
            return "content_pass", "取出代码块里的答案后，原评分程序判为通过。"
    if outcome == "failed" and receipt.get("passed") is False and judge.get("exit_code") == 1:
        if not isinstance(failures, list) or not failures:
            return None
        if "snapshot.json 缺失、格式错误或内容未通过核验" in failures:
            return "content_fail", "复判用了当时保存的文件。先前封存的月账快照没有通过原评分程序的检查。"
        if "答卷字段或值" in failures:
            return "content_fail", "去掉答案外的说明后，原评分程序仍判答案的字段或数值有误。"
        return "content_fail", "取出代码块里的答案，按原评分程序重新检查，这份交付仍未通过。"
    return None


def _matches_official_failure(row, run, turn):
    final = turn.get("final_sha256")
    member = turn.get("grade_member")
    return (
        turn.get("passed") is False
        and turn.get("format_passed") is False
        and row.get("official_passed") is False
        and bool(final and member)
        and row.get("original_final_sha256") == final
        and row.get("official_grade_receipt") == f"{run['mode']}-{run['campaign']}/{member}"
    )


def _log_answer_key(manifest_path, packet):
    """Read the sealed log exercise answers only when the packet bytes still match."""
    if not packet.get("path") or not packet.get("sha256"):
        return {}
    try:
        with local_path(manifest_path.parent, packet["path"]).open("rb") as stream:
            if hash_stream(stream)["sha256"] != packet["sha256"]:
                return {}
            stream.seek(0)
            with ZipFile(stream) as archive:
                return json.loads(archive.read("裁判/A/标准答案.json"))["turns"]
    except (OSError, BadZipFile, KeyError, ValueError):
        return {}


def _matches_public_example(manifest_path, run, turn, row):
    """Check the archived reply for the extra text that these two examples describe."""
    try:
        member = turn["reply_member"]
        if row["final_original"] != f"{run['mode']}-{run['campaign']}/{member}":
            return False
        with ZipFile(local_path(manifest_path.parent, run["archive"]["path"])) as archive:
            reply = archive.read(member)
        if digest(reply) != row["public_final_sha256"]:
            return False
        (fence,) = row["fence_line_ranges"]
        start, end = fence["start_line"], fence["end_line"]
        lines = reply.splitlines(keepends=True)
        if not 1 <= start < end <= len(lines):
            return False
        outside = b"".join(lines[:start - 1] + lines[end:]).strip()
        candidate = b"".join(lines[start:end - 1])
        return bool(outside) and digest(candidate) == row["candidate_sha256"] and same_json(
            json.loads(candidate), row["extracted_object"]
        )
    except (OSError, BadZipFile, KeyError, ValueError, TypeError):
        return False


def _log_example(row, category, key):
    if row["campaign"] != "A" or row.get("grade_scope") != "answer_only":
        return None
    case = row["mode"], row["turn"], category
    if case not in (("standard", 1, "content_pass"), ("repl", 2, "content_fail")):
        return None
    actual = row["extracted_object"]
    expected = key.get(f"{row['turn']:02}")
    if not isinstance(expected, dict) or actual.keys() != expected.keys():
        return None
    if not all(type(v) is int for obj in (actual, expected) for v in obj.values()):
        return None
    if row["turn"] == 1 and actual.keys() == {"raw_rows", "events", "errors"} and actual == expected:
        return (
            f"原答在代码块外加了说明。答案列出 {actual['raw_rows']:,} 行日志、去重后 {actual['events']:,} 个事件，"
            f"其中 {actual['errors']:,} 个是服务端错误。去掉答案外的文字，三个数全部通过复判。"
        )
    if row["turn"] == 2 and actual.keys() == {"retried_requests", "final_failed_requests"}:
        if (
            actual["retried_requests"] == expected["retried_requests"]
            and actual["final_failed_requests"] != expected["final_failed_requests"]
        ):
            return (
                f"最后一次仍失败的请求，模型答了 {actual['final_failed_requests']:,} 个，封存题包的答案是 "
                f"{expected['final_failed_requests']:,} 个。至少尝试两次的请求数 {actual['retried_requests']:,} 个答对了。"
                "去掉额外文字再判，答案仍未通过。"
            )
    return None


def build_diagnosis(manifest_path, raw_manifest):
    """Return runs[run_id][str(turn)] and counts for evidenced categories only."""
    manifest_path = Path(manifest_path)
    counts = dict.fromkeys(LABELS, 0)
    if str(raw_manifest.get("status", "")).startswith("observ"):
        return {"runs": {}, "counts": counts}
    evidence = _review_index(manifest_path, raw_manifest)
    packet = raw_manifest.get("packs", {}).get("A", {})
    log_key = _log_answer_key(manifest_path, packet) if evidence else {}
    runs = [
        run for run in raw_manifest.get("runs", [])
        if run.get("official") is not False and not str(run.get("status", "")).startswith("observ")
    ]
    ids = Counter(run.get("id") for run in runs)
    groups = Counter((run["host"], run["mode"], run["campaign"]) for run in runs)
    diagnoses = {}
    for run in runs:
        run_id = run.get("id")
        if not run_id or ids[run_id] != 1:
            continue
        host, mode, campaign = run["host"], run["mode"], run["campaign"]
        pack = run.get("pack_sha256", raw_manifest.get("packs", {}).get(campaign, {}).get("sha256"))
        for turn in run.get("turns", []):
            number = turn["turn"]
            if type(number) is not int:
                continue
            example = None
            if turn.get("passed") is True and turn.get("format_passed") is True:
                category = "official_pass"
                detail = "原评分记录显示，整份答复符合格式，也通过了当时的判分。"
                source = manifest_path.name
            else:
                if host != "dsh" or groups[host, mode, campaign] != 1:
                    continue
                row = evidence.get((mode, campaign, pack, number))
                if not row or not _matches_official_failure(row, run, turn):
                    continue
                result = _review_outcome(row)
                if result is None:
                    continue
                category, detail = result
                example = _log_example(row, category, log_key)
                source = FORMAT_REVIEW
            diagnosis = {
                "category": category, "label": LABELS[category], "detail": detail, "source": source,
            }
            if example and _matches_public_example(manifest_path, run, turn, row):
                diagnosis.update(detail=example, example=True)
            diagnoses.setdefault(run_id, {})[str(number)] = diagnosis
            counts[category] += 1
    return {"runs": diagnoses, "counts": counts}
