"""Offline dashboard contract for historical observations and future version slots."""

import copy
import json
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from dashboard import load_data


HERE = Path(__file__).resolve().parent
V1, V2, V3, V4 = (letter * 40 for letter in "abcd")
CAMPAIGNS = "ABC"


def run(batch, host, campaign, commit=None):
    mode = "repl" if commit else "standard"
    return {
        "id": f"{batch}-{host}-{mode}-{campaign}",
        "host": host,
        "mode": mode,
        "campaign": campaign,
        "model": f"model-{host}",
        "plugin_commit": commit,
        "status": "completed",
        "turns": [
            {
                "turn": number,
                "passed": True,
                "format_passed": True,
                "model_steps": 1,
                "tool_actions": 2,
                "tool_errors": 0,
                "elapsed_s": 0.125,
                "input_tokens": 100,
                "output_tokens": 0,
                "cache_read_tokens": 10,
            }
            for number in range(1, 17)
        ],
    }


def suite(batch, host, commit=None):
    return [run(batch, host, c, commit) for c in CAMPAIGNS]


def batch(name, commit, runs):
    return {
        "round": name,
        "seed": 0,
        "tested_plugin_commit": commit,
        "host_version": {"dsh": "1", "agy": "2"},
        "inference_settings": {"dsh": {"reasoning": "low"}, "agy": {"reasoning": "high"}},
        "packs": {
            c: {"sha256": c.lower() * 64, "judge_sources": {"judge.py": str(n) * 64}}
            for n, c in enumerate(CAMPAIGNS, start=1)
        },
        "runs": runs,
    }


def series(report, host, scope):
    return [s for s in report["comparisons"] if s["host"] == host and s["scope"] == scope]


class DashboardTest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name) / "results"
        self.root.mkdir()
        self.output = self.root / "overview.html"

    def publish(self, data):
        path = self.root / data["round"] / "records.json"
        path.parent.mkdir()
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def load(self):
        return load_data(self.root, self.output, "")

    def test_multi_batch_history_shares_baseline_and_preserves_retests_and_gaps(self):
        first = []
        for host in ("dsh", "agy"):
            first.extend(suite("round-1", host))
            first.extend(suite("round-1", host, V1))
        copied = copy.deepcopy(first)
        second = [run("round-2", "dsh", c, V2) for c in "AC"]
        third = suite("round-10", "dsh", V3) + suite("round-10", "agy", V3)
        retest = suite("round-11", "dsh", V3)
        # Create out of order. A copied REPL entry must not reintroduce V1 in round 2.
        paths = {
            n: self.publish(batch(f"round-{n}", commit, data))
            for n, commit, data in [(11, V3, retest), (2, V2, copied + second), (1, V1, first),
                                    (12, V4, []), (10, V3, third + copied)]
        }
        self.publish(batch("draft", V4, first))
        report = self.load()
        self.assertEqual(report, load_data([paths[n] for n in sorted(paths)], self.output, ""))
        self.assertEqual(report["batches"], [f"round-{n}" for n in sorted(paths)])
        self.assertEqual(len(report["runs"]), len(first + second + third + retest))
        self.assertEqual(len(report["comparisons"]), 8)
        for host, scores in [("dsh", [48, None, 48, 48, None]), ("agy", [48, None, 48, None, None])]:
            cohort, = series(report, host, "all")
            points = cohort["points"]
            self.assertEqual([p["batch"] for p in points], report["batches"])
            self.assertEqual([p["commit"] for p in points], [V1, V2, V3, V3, V4])
            self.assertEqual([p["values"]["passed"] for p in points], scores)
            self.assertEqual(cohort["baseline"]["batch"], "round-1")
            self.assertEqual(cohort["baseline"]["run_ids"], [f"round-1-{host}-standard-{c}" for c in CAMPAIGNS])
            self.assertTrue(all(set(p["values"]) == set(report["metrics"]) for p in points))
            self.assertEqual(points[-1]["status"], "missing")
            self.assertEqual(points[-1]["run_ids"], [])
        dsh, = series(report, "dsh", "all")
        self.assertEqual(dsh["points"][1]["status"], "incomplete")
        self.assertEqual(dsh["points"][1]["run_ids"], [r["id"] for r in second])
        self.assertNotEqual(dsh["points"][2]["run_ids"], dsh["points"][3]["run_ids"])
        a, = series(report, "dsh", "A")
        b, = series(report, "dsh", "B")
        self.assertEqual(a["points"][1]["values"]["passed"], 16)
        self.assertIsNone(b["points"][1]["values"]["passed"])

    def test_each_incompatible_condition_starts_a_separate_series(self):
        first = batch("round-1", V1, suite("first", "dsh") + suite("first", "dsh", V1))
        self.publish(first)
        changes = (
            ("model", "another-model"), ("seed", 9), ("pack", "d" * 64),
            ("judge", {"judge.py": "f" * 64}), ("host_version", {"dsh": "3"}),
            ("inference_settings", {"dsh": {"reasoning": "high"}}), ("host_conditions", {"dsh": {"parallel": 2}}),
        )
        for n, (field, value) in enumerate(changes, start=2):
            candidate = run(f"round-{n}", "dsh", "A", V2)
            current = batch(f"round-{n}", V2, [candidate, copy.deepcopy(first["runs"][0])])
            if field == "model":
                candidate[field] = value
            elif field in ("pack", "judge"):
                key = "sha256" if field == "pack" else "judge_sources"
                current["packs"]["A"][key] = value
            else:
                current[field] = value
            self.publish(current)
        report = self.load()
        groups = series(report, "dsh", "A")
        self.assertEqual(len(groups), 1 + len(changes))
        self.assertEqual(len({s["series_id"] for s in groups}), len(groups))
        self.assertEqual(len({s["label"] for s in groups}), len(groups))
        self.assertEqual(sum(r["mode"] == "standard" for r in report["runs"]), 3)
        self.assertIsNotNone(groups[0]["baseline"])
        for n, s in enumerate(groups):
            with self.subTest(n=n):
                self.assertEqual([i for i, p in enumerate(s["points"]) if p["values"]["passed"] is not None], [n])
                if n:
                    self.assertIsNone(s["baseline"])

    def test_reviewed_host_keeps_its_scores_apart_from_identical_future_conditions(self):
        for index, commit in enumerate((V1, V2), start=1):
            name = f"round-{index}"
            rows = [r for host in ("dsh", "agy") for version in (None, commit) for r in suite(name, host, version)]
            manifest = self.publish(batch(name, commit, rows))
            if index == 1:
                review_path = manifest.with_name("reference-review.json")
        original = self.load()
        reason = "宿主提示与答卷格式冲突。"
        review_path.write_text(json.dumps({"hosts": {
            "dsh": {"reference_eligible": False, "reason": reason, "source": "README.md"},
            "agy": {"reference_eligible": True, "reason": reason},
        }}), encoding="utf-8")
        report = self.load()
        review = {"reason": reason, "source": "round-1/README.md"}
        for scope in ("all", *CAMPAIGNS):
            count = 48 if scope == "all" else 16
            old, new = series(report, "dsh", scope)
            self.assertEqual(old["reference_review"], review)
            self.assertNotIn("reference_review", new)
            self.assertEqual(old["conditions"], new["conditions"])
            self.assertNotEqual(old["series_id"], new["series_id"])
            self.assertEqual([old["baseline"]["batch"], new["baseline"]["batch"]], ["round-1", "round-2"])
            self.assertEqual([p["values"]["passed"] for p in old["points"]], [count, None])
            self.assertEqual([p["values"]["passed"] for p in new["points"]], [None, count])
            self.assertEqual(series(report, "agy", scope), series(original, "agy", scope))
        dsh = [r for r in report["runs"] if r["host"] == "dsh" and r["campaign"] == "A"]
        self.assertEqual([r.get("reference_review") for r in dsh], [review, review, None, None])
        self.assertEqual(len({r["group"] for r in dsh}), 2)
        self.assertEqual(dsh[0]["group"], dsh[1]["group"])
        self.assertEqual(dsh[2]["group"], dsh[3]["group"])

    def test_unrecorded_settings_compare_within_one_batch_only(self):
        for n, commit in enumerate((V1, V2), start=1):
            name = f"round-{n}"
            runs = [run(name, host, "A", commit) for host in ("dsh", "agy")]
            if n == 1:
                runs.extend(run(name, host, "A") for host in ("dsh", "agy"))
            current = batch(name, commit, runs)
            current["host_version"] = {"agy": "2"}
            current["host_conditions"] = {"dsh": {}}
            current["inference_settings"] = {"agy": {"model": "model-agy", "sampling_parameters": None}}
            self.publish(current)
        report = self.load()
        first, second = series(report, "dsh", "A")
        self.assertEqual(first["conditions"], "")
        self.assertEqual(first["baseline"]["values"]["passed"], 16)
        self.assertIsNone(second["baseline"])
        self.assertNotEqual(first["series_id"], second["series_id"])
        single = load_data(self.root / "round-2" / "records.json", self.output, "")
        only, = series(single, "dsh", "A")
        self.assertEqual(only["series_id"], second["series_id"])
        self.assertEqual([p["values"]["passed"] for p in first["points"]], [16, None])
        self.assertEqual([p["values"]["passed"] for p in second["points"]], [None, 16])
        dsh_groups = {r["group"] for r in report["runs"] if r["host"] == "dsh"}
        self.assertEqual(len(dsh_groups), 2)
        agy, = series(report, "agy", "A")
        self.assertEqual([p["values"]["passed"] for p in agy["points"]], [16, 16])

    def test_whole_suite_cannot_mix_commits_runs_or_runtime_conditions(self):
        self.publish(batch("round-1", V1, suite("round-1", "dsh", V1)))
        second = suite("round-2", "dsh", V2)
        second[1]["plugin_commit"] = V1
        self.publish(batch("round-2", V2, second))
        third = suite("round-3", "dsh", V3)
        third[2]["host_version"] = "other"
        self.publish(batch("round-3", V3, third))
        report = self.load()
        old, changed = series(report, "dsh", "all")
        self.assertEqual([p["commit"] for p in old["points"]], [V1, V2, V1, V3])
        self.assertEqual([p["values"]["passed"] for p in old["points"]], [48, None, None, None])
        self.assertTrue(all(p["values"]["passed"] is None for p in changed["points"]))
        self.assertEqual(changed["points"][-1]["run_ids"], [third[2]["id"]])
        self.assertEqual(series(report, "dsh", "B")[0]["points"][2]["values"]["passed"], 16)

    def test_only_official_complete_runs_with_a_full_version_can_score(self):
        self.publish(batch("round-1", V1, suite("first", "dsh", V1)))
        current = suite("second", "dsh", V2)
        current[0]["turns"][1].update(passed=None, judge_passed=True)
        current[1]["status"] = "interrupted"
        current[2]["status"] = "observed_unversioned"
        incomplete = batch("round-2", V2, current)
        incomplete["observations"] = suite("observation", "dsh", V2)
        incomplete["attempts"] = suite("attempt", "dsh", V2)
        self.publish(incomplete)
        wrong_pack = run("third", "dsh", "A", V3)
        wrong_pack["pack_sha256"] = "e" * 64
        short = run("third", "dsh", "B", V3[:8])
        self.publish(batch("round-3", V3, [wrong_pack, short]))
        report = self.load()
        self.assertEqual(len(report["runs"]), 8)
        for c in CAMPAIGNS:
            row = series(report, "dsh", c)[0]["points"][1]
            self.assertTrue(all(v is None for v in row["values"].values()))
            self.assertEqual(row["status"], "missing" if c == "C" else "incomplete")
        all_points = series(report, "dsh", "all")[0]["points"]
        self.assertEqual([p["commit"] for p in all_points], [V1, V2, V3])
        self.assertEqual(all_points[-1]["run_ids"], [])
        ungraded, interrupted, observed = report["runs"][3:6]
        self.assertEqual(ungraded["known"]["passed"], 15)
        self.assertFalse(interrupted["complete"])
        self.assertFalse(observed["official"])
        self.assertFalse(observed["matchable"])
        self.assertIsNone(observed["turns"][0]["diagnosis"])
        self.assertTrue(all(v is None for v in ungraded["totals"].values()))

    def test_same_turn_recovery_first_handoff_and_weighted_host_percentages(self):
        dsh = suite("first", "dsh", V1)
        agy = suite("first", "agy", V1)
        dsh[0]["turns"][0]["tool_errors"] = 2
        dsh[0]["turns"][1].update(tool_errors=1, passed=False, judge_passed=True)
        dsh[1]["turns"][9].update(passed=False, format_passed=False)
        for t in dsh[1]["turns"]:
            t.update(input_tokens=1000, cache_read_tokens=900)
        for t in agy[0]["turns"]:
            t.update(input_tokens=20, cache_read_tokens=80)
            del t["tool_errors"]
            t["tool_error_steps"] = []
        agy[0]["turns"][0]["tool_error_steps"] = [11, 13]
        agy[0]["turns"][1]["inner_nonzero_or_traceback_steps"] = [18]
        self.publish(batch("round-1", V1, dsh + agy))
        report = self.load()
        values = series(report, "dsh", "all")[0]["points"][0]["values"]
        self.assertEqual(values["completed_turns"], 48)
        self.assertEqual(values["format_failures"], 1)
        self.assertEqual(values["post_handoff_passed"], 2)
        self.assertEqual(values["tool_errors"], 3)
        self.assertEqual(values["tool_error_turns"], 2)
        self.assertEqual(values["recovered_tool_error_turns"], 1)
        self.assertAlmostEqual(values["tool_error_turn_rate"], 2 / 48 * 100)
        self.assertAlmostEqual(values["pass_rate"], 46 / 48 * 100)
        self.assertAlmostEqual(values["cache_read_share"], 920 / 1200 * 100)
        self.assertEqual(values["output_tokens"], 0)
        self.assertEqual(values["elapsed_s"], 6)
        agy_values = series(report, "agy", "A")[0]["points"][0]["values"]
        self.assertEqual(agy_values["cache_read_share"], 80)
        self.assertEqual(agy_values["tool_errors"], 2)
        self.assertEqual(agy_values["tool_error_turns"], 1)
        self.assertEqual(agy_values["recovered_tool_error_turns"], 1)
        turns = report["runs"][0]["turns"]
        self.assertEqual([t["post_handoff_passed"] for t in turns if t["turn"] != 10], [None] * 15)
        self.assertEqual(turns[0]["tool_error_turn_rate"], 100)
        self.assertEqual(turns[2]["tool_error_turn_rate"], 0)
        self.assertEqual(turns[1]["pass_rate"], 0)

    def test_repl_tool_use_requires_exact_host_name_and_matching_counts(self):
        dsh = run("first", "dsh", "A", V1)
        agy = run("first", "agy", "A", V1)
        agy_tool = "mcp_agy-python-repl_conversation_run_code"
        cases = [
            ({"run_code": 1, "read": 1}, 2, 1), ([agy_tool], 1, 0),
            (["other_run_code"], 1, 0), ({"run_code": 0, "read": 2}, 2, 0),
            ({}, 1, None), (None, 1, None), (None, 0, 0), (["run_code", "run_code"], 2, 1),
            ("run_code", 1, None), ({"run_code": True}, 1, None), (["", "run_code"], 2, None),
            ({"run_code": 2}, 1, None), ({"read": 1}, None, None), ([], 0, 0),
            ({"run_code": -1, "read": 2}, 1, None), ([{"tool": "run_code"}], 1, None),
        ]
        for t, (names, actions, _) in zip(dsh["turns"], cases):
            t.update(tool_names=names, tool_actions=actions)
        for t in agy["turns"]:
            t.update(tool_names={"run_code": 1}, tool_actions=1)
        agy["turns"][1].update(tool_names=[agy_tool, agy_tool], tool_actions=2)
        self.publish(batch("round-1", V1, [dsh, agy]))
        report = self.load()
        self.assertEqual([t["repl_used_turns"] for t in report["runs"][0]["turns"]], [row[2] for row in cases])
        self.assertIsNone(series(report, "dsh", "A")[0]["points"][0]["values"]["repl_used_turns"])
        self.assertEqual(series(report, "agy", "A")[0]["points"][0]["values"]["repl_used_turns"], 1)

    def test_missing_telemetry_and_zero_denominators_stay_unknown(self):
        records = suite("first", "dsh", V1)
        t = records[0]["turns"][3]
        for key in ("model_steps", "tool_errors", "format_passed"):
            del t[key]
        for t in records[1]["turns"]:
            t.update(cache_read_tokens=0, input_tokens=0)
        for t in records[2]["turns"]:
            t["cache_read_tokens"] = 0
        self.publish(batch("round-1", V1, records))
        report = self.load()
        a, b, c = (r["totals"] for r in report["runs"])
        for key in ("format_failures", "tool_error_turns", "recovered_tool_error_turns", "tool_error_turn_rate",
                    "input_tokens", "output_tokens", "cache_read_tokens", "cache_read_share"):
            self.assertIsNone(a[key], key)
        self.assertEqual(a["passed"], 16)
        self.assertEqual(b["input_tokens"], 0)
        self.assertIsNone(b["cache_read_share"])
        self.assertEqual(c["cache_read_share"], 0)
        self.assertEqual(c["tool_error_turns"], 0)
        self.assertIsNone(c["cache_write_tokens"])
        totals = series(report, "dsh", "all")[0]["points"][0]["values"]
        self.assertEqual(totals["passed"], 48)
        self.assertIsNone(totals["input_tokens"])
        self.assertIsNone(totals["cache_read_share"])

    def test_diagnosis_hrefs_use_batch_prefix_and_reject_private_paths(self):
        formal = run("first", "agy", "A", V1)
        path = self.publish(batch("round-1", V1, [formal]))
        records = {str(i): {"category": "official_pass", "label": "通过", "detail": "已判分", "source": source}
                   for i, source in enumerate(["review report.json", "../hidden.json", "/hidden.json"], start=1)}
        records["1"]["example"] = True
        with patch("dashboard.build_diagnosis", return_value={"runs": {formal["id"]: records}}) as build:
            report = load_data(self.root, self.output, "https://example.com/results/")
        build.assert_called_once()
        self.assertEqual(build.call_args.args[0], path.resolve())
        turns = report["runs"][0]["turns"]
        self.assertEqual(turns[0]["diagnosis"]["source"], "https://example.com/results/round-1/review%20report.json")
        self.assertIs(turns[0]["diagnosis"]["example"], True)
        self.assertNotIn("source", turns[1]["diagnosis"])
        self.assertNotIn("source", turns[2]["diagnosis"])
        self.assertIsNone(turns[3]["diagnosis"])
        with self.assertRaisesRegex(ValueError, "输出不能覆盖"):
            load_data(self.root, path, "")

    def test_published_round_and_offline_cli(self):
        manifest = HERE / "results" / "round-001" / "records.json"
        report = load_data([manifest], self.output, "")
        self.assertEqual(len(report["runs"]), 12)
        for host, expected in [("dsh", [(2, 258, 0, 0), (0, 261, 5, 0)]),
                               ("agy", [(48, 273, 6, 6), (48, 139, 1, 1)])]:
            cohort, = series(report, host, "all")
            if host == "dsh":
                self.assertIn("96/96", cohort["reference_review"]["reason"])
                self.assertEqual(cohort["reference_review"]["source"], "round-001/README.md")
            else:
                self.assertNotIn("reference_review", cohort)
            sources = [cohort["baseline"], cohort["points"][0]]
            self.assertEqual([s["values"]["repl_used_turns"] for s in sources], [0, 48])
            for sample, counts in zip(sources, expected):
                totals = sample["values"]
                self.assertEqual(tuple(totals[k] for k in ("passed", "tool_actions", "tool_error_turns",
                                                           "recovered_tool_error_turns")), counts)
                self.assertEqual(totals["completed_turns"], 48)
                self.assertEqual(len(sample["run_ids"]), 3)
            row = next(r for r in report["runs"] if r["host"] == host and r["mode"] == "repl")
            self.assertTrue(row["turns"][0]["diagnosis"]["source"].startswith("round-001/"))
        self.publish(batch("round-1", V1, suite("first", "dsh", V1)))
        subprocess.run([sys.executable, str(HERE / "dashboard.py"), str(self.root), "--output", str(self.output)],
                       check=True, capture_output=True, text=True)
        rendered = self.output.read_text(encoding="utf-8")
        self.assertNotIn("__DATA__", rendered)
        self.assertNotIn("__OVERVIEW_JS__", rendered)
        self.assertIn('"comparisons":[{', rendered)
        self.assertIn('"cache_read_share":["缓存读占总输入","%"]', rendered)


if __name__ == "__main__":
    unittest.main()
